"""Service for fetching the latest MyPortal Tray installers from GitHub Releases.

Scheduled and administrator-triggered actions call
:func:`fetch_latest_tray_installers`, which:

1. Finds the newest release of the configured repository that carries tray
   installers. A release that only updates the portal has none, so devices are
   not offered a new tray version for it.
2. Finds the supported tray installer release assets.
3. Downloads those assets to ``app/static/tray`` so they are immediately served
   by the existing ``/static`` mount.

The download is skipped per asset when:
* No recent release has a matching installer asset.
* The release asset metadata matches the cached metadata stored alongside the
  file, meaning the file is already current.
* Any network or I/O error occurs.  Each failure is logged, the remaining
  assets are still attempted, and :class:`TrayInstallerDownloadError` is raised
  at the end so a scheduled run reports the failure instead of succeeding with
  nothing cached (for example when ``app/static/tray`` is not writable).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import zipfile
from collections.abc import Collection
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from app.services.monitored_http import monitored_client

from app.core.logging import log_error, log_info, log_warning

_GITHUB_API_BASE = "https://api.github.com"
# How far back to look for a release that carries agent builds.
_RELEASES_PER_PAGE = 30
_RELEASE_PAGES = 10
_INSTALLER_NAMES = ("myportal-tray.msi", "myportal-tray.dmg", "myportal-tray.pkg", "myportal-tray-linux.tar.gz")
# The chat app by device OS and processor. The installers leave it out because
# of its size, and the tray service downloads it here when chat is enabled.
CHAT_APP_ASSETS = {
    ("windows", "amd64"): "myportal-tray-chat-windows.zip",
    ("darwin", "amd64"): "myportal-tray-chat-darwin-amd64.zip",
    ("darwin", "arm64"): "myportal-tray-chat-darwin-arm64.zip",
}
_ASSET_NAMES = (*_INSTALLER_NAMES, *CHAT_APP_ASSETS.values())
_CHAT_BUILD_ID_FILE = "build-id.txt"
_CHAT_BUILD_ID = re.compile(r"[0-9a-f]{64}")
_TRAY_STATIC_DIR = Path(__file__).resolve().parent.parent / "static" / "tray"
_DOWNLOAD_LOCK = asyncio.Lock()
_DOWNLOAD_CHUNK_SIZE = 65536


class TrayInstallerDownloadError(RuntimeError):
    """Raised when one or more tray installers could not be downloaded."""


def _sha256_file(path: Path) -> str:
    """Return the hex SHA-256 digest of ``path``."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def cached_installer_sha256(download_url: str) -> str | None:
    """Return the recorded SHA-256 for a cached installer matching ``download_url``.

    Used by the publish endpoint so published versions carry the digest of
    the exact bytes the server downloaded from GitHub Releases.
    """
    url = str(download_url or "").strip()
    if not url:
        return None
    path = urlsplit(url).path
    for asset_name in _ASSET_NAMES:
        try:
            metadata = json.loads(_metadata_path(asset_name).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not metadata.get("sha256"):
            continue
        # Match the GitHub asset URL, or this server's own copy of it.
        if metadata.get("download_url") == url or path == server_installer_path(asset_name):
            return str(metadata["sha256"]).lower()
    return None


def server_installer_path(asset_name: str) -> str:
    """Return the path this server serves a cached installer from."""

    return "/static/tray/" + asset_name


# The Linux tarball carries the service and desktop tray UI for amd64 and
# arm64 with install.sh, which tray self-updates run with --upgrade.
_ASSET_PLATFORMS = {
    "myportal-tray.msi": "windows",
    "myportal-tray.pkg": "darwin",
    "myportal-tray-linux.tar.gz": "linux",
}


def cached_server_installers(portal_url: str) -> list[dict[str, Any]]:
    """Return the cached installers devices can update from, served by this server.

    Each entry carries the release version, the tray platform it installs on,
    and its absolute URL on ``portal_url``. The DMG is left out because the
    tray's self-update installs a pkg.
    """

    info = get_cached_latest_release_info()
    base = str(portal_url or "").rstrip("/")
    installers: list[dict[str, Any]] = []
    for asset in info.get("loaded_assets") or []:
        name = asset.get("name")
        platform = _ASSET_PLATFORMS.get(name)
        if not platform:
            continue
        try:
            metadata = json.loads(_metadata_path(name).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        version = _parse_release_version(metadata.get("release_tag"))
        if not version:
            continue
        installers.append(
            {
                "name": name,
                "platform": platform,
                "version": version,
                "download_url": base + server_installer_path(name),
                "sha256": metadata.get("sha256"),
                "signature": metadata.get("signature"),
            }
        )
    return installers


def cached_installer_signature(sha256: str | None) -> str | None:
    """Return the release signature of the cached installer with ``sha256``.

    The Sign release workflow publishes ``<asset>.sig`` next to each
    installer. Devices verify it with the release public key built into the
    tray app, so this server only relays it: a published version whose
    installer is not a signed release asset gets no signature, and devices
    refuse to install it.
    """

    digest = str(sha256 or "").strip().lower()
    if not digest:
        return None
    for asset_name in _ASSET_NAMES:
        try:
            metadata = json.loads(_metadata_path(asset_name).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if str(metadata.get("sha256") or "").lower() == digest and metadata.get("signature"):
            return str(metadata["signature"])
    return None


def _read_chat_build_id(path: Path) -> str | None:
    """Return the build ID inside the chat app zip.

    It changes only when the chat app itself changes, so devices can keep the
    copy they have when a new tray release did not touch it.
    """

    try:
        with zipfile.ZipFile(path) as archive, archive.open(_CHAT_BUILD_ID_FILE) as fh:
            build_id = fh.read(128).decode("ascii", "replace").strip()
    except (OSError, KeyError, zipfile.BadZipFile) as exc:
        log_warning("Could not read the tray chat app build ID", error=str(exc))
        return None
    return build_id if _CHAT_BUILD_ID.fullmatch(build_id) else None


def cached_chat_app(os_name: str, arch: str) -> dict[str, Any] | None:
    """Return the chat app a device on this platform can install, or ``None``.

    A build without a release signature is not offered: devices would download
    it only to refuse it.
    """

    asset_name = CHAT_APP_ASSETS.get((os_name, arch))
    if asset_name is None:
        return None
    path = _TRAY_STATIC_DIR / asset_name
    try:
        metadata = json.loads(_metadata_path(asset_name).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    version = _parse_release_version(metadata.get("release_tag"))
    required = (version, metadata.get("build_id"), metadata.get("sha256"), metadata.get("signature"))
    if not all(required) or not path.is_file():
        return None
    return {
        "version": version,
        "build_id": metadata["build_id"],
        "sha256": metadata["sha256"],
        "signature": metadata["signature"],
        "download_path": server_installer_path(asset_name),
    }


def _build_headers(github_token: str | None) -> dict[str, str]:
    headers: dict[str, str] = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "MyPortal-TrayInstaller/1.0",
    }
    if github_token:
        headers["Authorization"] = f"Bearer {github_token}"
    return headers


async def find_release_with_assets(
    client: httpx.AsyncClient,
    repo: str,
    headers: dict[str, str],
    names: Collection[str],
) -> dict[str, Any] | None:
    """Return the newest full release carrying any of ``names``, or ``None``.

    Each release only carries what changed in it, so many portal releases can
    sit between two that carry agent builds.
    """

    for page in range(1, _RELEASE_PAGES + 1):
        response = await client.get(
            f"{_GITHUB_API_BASE}/repos/{repo}/releases",
            params={"per_page": _RELEASES_PER_PAGE, "page": page},
            headers=headers,
            timeout=15.0,
        )
        if response.status_code in (403, 404, 429):
            log_warning(
                "GitHub refused the release list", repo=repo, status=response.status_code
            )
            return None
        response.raise_for_status()
        releases = response.json() or []
        for release in releases:
            if release.get("draft") or release.get("prerelease"):
                continue
            if any(asset.get("name") in names for asset in release.get("assets") or []):
                return release
        if len(releases) < _RELEASES_PER_PAGE:
            break
    return None


async def _get_tray_release(
    client: httpx.AsyncClient,
    repo: str,
    headers: dict[str, str],
) -> dict[str, Any] | None:
    try:
        release = await find_release_with_assets(client, repo, headers, _ASSET_NAMES)
    except httpx.HTTPStatusError as exc:
        log_error("GitHub releases API error", repo=repo, error=str(exc))
        return None
    if release is None:
        log_warning("No release carries the tray installers", repo=repo)
    return release


def _find_assets(release: dict[str, Any]) -> dict[str, dict[str, Any]]:
    assets: dict[str, dict[str, Any]] = {}
    for asset in release.get("assets") or []:
        name = asset.get("name")
        if name in _ASSET_NAMES:
            assets[name] = asset
    return assets


def _asset_metadata(release: dict[str, Any], asset: dict[str, Any]) -> dict[str, Any]:
    return {
        "release_id": release.get("id"),
        "release_tag": release.get("tag_name"),
        "asset_id": asset.get("id"),
        "asset_name": asset.get("name"),
        "asset_updated_at": asset.get("updated_at"),
        "asset_size": asset.get("size"),
        "download_url": asset.get("browser_download_url"),
    }


def _metadata_path(asset_name: str) -> Path:
    return _TRAY_STATIC_DIR / f"{asset_name}.json"


def _is_current(asset_name: str, metadata: dict[str, Any]) -> bool:
    dest_path = _TRAY_STATIC_DIR / asset_name
    if not dest_path.is_file():
        return False
    try:
        cached = json.loads(_metadata_path(asset_name).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    return all(
        cached.get(key) == metadata.get(key)
        for key in ("release_id", "asset_id", "asset_updated_at", "asset_size")
    )


def _parse_release_version(tag_name: str | None) -> str | None:
    """Return a display-friendly version from a GitHub release tag."""

    if not tag_name:
        return None
    tag = str(tag_name).strip()
    return tag[1:] if tag.lower().startswith("v") and len(tag) > 1 else tag


def get_cached_latest_release_info() -> dict[str, Any]:
    """Return metadata for the latest tray release currently cached on this server.

    The server downloads installer assets from GitHub Releases and stores the
    corresponding release metadata next to each asset.  This helper reads those
    local metadata files only, so admin pages show the release actually loaded on
    the MyPortal server instead of making an interactive GitHub request.
    """

    loaded_assets: list[dict[str, Any]] = []
    latest: dict[str, Any] | None = None
    for asset_name in _INSTALLER_NAMES:
        metadata_file = _metadata_path(asset_name)
        try:
            metadata = json.loads(metadata_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue

        asset_path = _TRAY_STATIC_DIR / asset_name
        if not asset_path.is_file():
            continue

        asset_info = {
            "name": asset_name,
            "size": metadata.get("asset_size"),
            "updated_at": metadata.get("asset_updated_at"),
            "download_url": metadata.get("download_url"),
        }
        loaded_assets.append(asset_info)

        metadata_updated_at = str(metadata.get("asset_updated_at") or "")
        latest_updated_at = str(latest.get("asset_updated_at") or "") if latest else ""
        if latest is None or metadata_updated_at > latest_updated_at:
            latest = metadata

    if latest is None:
        return {
            "version": None,
            "release_tag": None,
            "loaded_assets": loaded_assets,
        }

    release_tag = latest.get("release_tag")
    return {
        "version": _parse_release_version(release_tag),
        "release_tag": release_tag,
        "release_id": latest.get("release_id"),
        "asset_updated_at": latest.get("asset_updated_at"),
        "loaded_assets": loaded_assets,
    }


async def fetch_latest_tray_installers(
    *,
    repo: str,
    github_token: str | None = None,
    force: bool = False,
) -> dict[str, bool]:
    """Download the latest supported tray installers from GitHub Releases."""

    async with _DOWNLOAD_LOCK:
        return await _fetch(repo=repo, github_token=github_token, force=force)


async def fetch_latest_tray_msi(
    *,
    repo: str,
    github_token: str | None = None,
    force: bool = False,
) -> bool:
    """Backward-compatible wrapper that returns whether the MSI was updated."""

    results = await fetch_latest_tray_installers(
        repo=repo,
        github_token=github_token,
        force=force,
    )
    return results.get("myportal-tray.msi", False)


async def _fetch(
    *,
    repo: str,
    github_token: str | None,
    force: bool,
) -> dict[str, bool]:
    _TRAY_STATIC_DIR.mkdir(parents=True, exist_ok=True)
    headers = _build_headers(github_token)
    results = {asset_name: False for asset_name in _ASSET_NAMES}

    async with monitored_client(httpx.AsyncClient, follow_redirects=True) as client:
        release = await _get_tray_release(client, repo, headers)
        if release is None:
            return results

        tag_name: str = release.get("tag_name", "unknown")
        assets = _find_assets(release)
        missing_assets = [
            asset_name for asset_name in _ASSET_NAMES if asset_name not in assets
        ]
        if missing_assets:
            log_warning(
                "Release does not contain all tray installer assets",
                repo=repo,
                release=tag_name,
                missing=missing_assets,
            )

        failures: list[str] = []
        for asset_name, asset in assets.items():
            try:
                results[asset_name] = await _download_asset(
                    client=client,
                    repo=repo,
                    headers=headers,
                    release=release,
                    asset=asset,
                    asset_name=asset_name,
                    force=force,
                )
            except TrayInstallerDownloadError as exc:
                failures.append(str(exc))
            else:
                await _refresh_signature(
                    client=client,
                    headers=headers,
                    release=release,
                    asset_name=asset_name,
                )

    if failures:
        raise TrayInstallerDownloadError(
            f"Could not cache tray installers from {tag_name} in {_TRAY_STATIC_DIR}: "
            + "; ".join(failures)
        )
    return results


async def _download_asset(
    *,
    client: httpx.AsyncClient,
    repo: str,
    headers: dict[str, str],
    release: dict[str, Any],
    asset: dict[str, Any],
    asset_name: str,
    force: bool,
) -> bool:
    download_url: str = asset.get("browser_download_url", "")
    tag_name: str = release.get("tag_name", "unknown")
    if not download_url:
        log_error(
            "Tray installer asset has no download URL", repo=repo, asset=asset_name
        )
        return False

    metadata = _asset_metadata(release, asset)
    dest_path = _TRAY_STATIC_DIR / asset_name
    if not force and _is_current(asset_name, metadata):
        log_info(
            "Tray installer is already current",
            repo=repo,
            release=tag_name,
            asset=asset_name,
        )
        return False

    download_headers = dict(headers)
    download_headers["Accept"] = "application/octet-stream"

    try:
        async with client.stream(
            "GET", download_url, headers=download_headers, timeout=120.0
        ) as resp:
            resp.raise_for_status()
            tmp_path = dest_path.with_name(f"{asset_name}.tmp")
            try:
                with tmp_path.open("wb") as fh:
                    async for chunk in resp.aiter_bytes(
                        chunk_size=_DOWNLOAD_CHUNK_SIZE
                    ):
                        fh.write(chunk)
                tmp_path.replace(dest_path)
                metadata["etag"] = resp.headers.get("etag")
                metadata["sha256"] = _sha256_file(dest_path)
                if asset_name in CHAT_APP_ASSETS.values():
                    metadata["build_id"] = _read_chat_build_id(dest_path)
                _metadata_path(asset_name).write_text(
                    json.dumps(metadata, sort_keys=True), encoding="utf-8"
                )
            except Exception:
                tmp_path.unlink(missing_ok=True)
                raise
    except httpx.HTTPStatusError as exc:
        log_error(
            "Failed to download tray installer",
            repo=repo,
            release=tag_name,
            asset=asset_name,
            status=exc.response.status_code,
            error=str(exc),
        )
        raise TrayInstallerDownloadError(
            f"{asset_name}: HTTP {exc.response.status_code}"
        ) from exc
    except Exception as exc:
        log_error(
            "Unexpected error downloading tray installer",
            repo=repo,
            asset=asset_name,
            error=str(exc),
        )
        raise TrayInstallerDownloadError(f"{asset_name}: {exc}") from exc

    log_info(
        "Tray installer updated",
        repo=repo,
        release=tag_name,
        asset=asset_name,
        path=str(dest_path),
    )
    return True


_MAX_SIGNATURE_BYTES = 1024


async def _refresh_signature(
    *,
    client: httpx.AsyncClient,
    headers: dict[str, str],
    release: dict[str, Any],
    asset_name: str,
) -> None:
    """Store the release signature for a cached installer in its metadata.

    The signature is uploaded by a separate, approved workflow after the
    installer, so it is fetched whenever the cached metadata lacks it, even
    when the installer itself is already current.
    """

    try:
        metadata = json.loads(_metadata_path(asset_name).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    if metadata.get("release_id") != release.get("id"):
        return
    sig_asset = next(
        (a for a in release.get("assets") or [] if a.get("name") == asset_name + ".sig"),
        None,
    )
    if not sig_asset:
        if not metadata.get("signature"):
            log_warning(
                "Tray installer is not signed yet",
                release=release.get("tag_name"),
                asset=asset_name,
            )
        return
    if metadata.get("signature") and metadata.get("signature_asset_id") == sig_asset.get("id"):
        return
    download_headers = dict(headers)
    download_headers["Accept"] = "application/octet-stream"
    try:
        resp = await client.get(
            sig_asset.get("browser_download_url", ""), headers=download_headers, timeout=30.0
        )
        resp.raise_for_status()
    except httpx.HTTPError as exc:
        log_warning(
            "Could not download tray installer signature", asset=asset_name, error=str(exc)
        )
        return
    signature = resp.content[: _MAX_SIGNATURE_BYTES + 1].decode("ascii", "replace").strip()
    if not signature or len(signature) > _MAX_SIGNATURE_BYTES:
        log_warning("Tray installer signature is malformed", asset=asset_name)
        return
    metadata["signature"] = signature
    metadata["signature_asset_id"] = sig_asset.get("id")
    _metadata_path(asset_name).write_text(json.dumps(metadata, sort_keys=True), encoding="utf-8")
    log_info("Tray installer signature cached", release=release.get("tag_name"), asset=asset_name)
