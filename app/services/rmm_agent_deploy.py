"""Push the RMM agent to devices from MyPortal.

The tray app is the channel: it already runs as LocalSystem/root on every
managed Windows, macOS and Linux device (Linux servers run its service only) and holds the device token the agent enrols
with. A push queues an ``install_rmm_agent`` tray command (see
:mod:`app.repositories.rmm_agent_deploy`); the tray app then

1. asks ``GET /api/rmm/agent/version`` which version to install and tries that
   GitHub release's platform binary and published SHA-256,
2. falls back to ``GET /api/rmm/agent/package`` and
   ``/api/rmm/agent/package/download`` if GitHub fails, checking SHA-256 either way,
3. runs ``myportal-rmm enrol`` with its own token and ``myportal-rmm install``,
4. reports the outcome to ``POST /api/rmm/agent/install-result``.

The agent has its own version: super admins publish one under ``Admin > Tray >
Versions``, optionally to a share of devices first, and tray apps update older
agents to it. Tray apps from before that existed keep the agent at their own
version until they are updated.

Only tray apps from :data:`MIN_TRAY_VERSION` on understand the command. An
older tray app would silently ignore it, so its install stays queued and
MyPortal asks the tray app to update itself to the newest published tray
version first (``Admin > Tray > Versions``); the install goes out once the
updated tray app reports its version.

Technicians push to one device from the Assets page. With a company's
``rmm_agent_auto_deploy`` setting on, every tray device of that company
without an agent gets a push when the setting is switched on and whenever the
device connects, at most once every :data:`AUTO_RETRY_HOURS`.

Agent builds come from the GitHub release the ``Build RMM agent`` workflow
uploads them to (``GITHUB_TRAY_MSI_REPO``) and are kept in
``private_uploads/rmm-agent``, served only to enrolled tray devices.
The ``Update Tray Icon Installer`` scheduled task refreshes these builds and
retains a copy under each downloaded release version for offline fallback.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import shutil
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx

from app.core.config import get_settings
from app.core.logging import log_error, log_info, log_warning
from app.repositories import companies as companies_repo
from app.repositories import rmm as rmm_repo
from app.repositories import rmm_agent_deploy as deploy_repo
from app.repositories import tray as tray_repo
from app.services import tray as tray_service
from app.services import background as background_tasks
from app.services import tray_installer
from app.services.monitored_http import monitored_client

INSTALL_COMMAND = deploy_repo.INSTALL_COMMAND
# Platforms the tray app runs on (Linux includes headless servers).
TRAY_PLATFORMS = ("windows", "darwin", "linux")
PLATFORMS = (
    ("windows", "amd64"),
    ("windows", "arm64"),
    ("darwin", "amd64"),
    ("darwin", "arm64"),
    ("linux", "amd64"),
    ("linux", "arm64"),
)
AUTO_RETRY_HOURS = 24
# Pause between devices reached during a company-wide push, so they do not all
# download the agent build from MyPortal at the same moment.
COMPANY_PUSH_STAGGER_SECONDS = 2.0
# The first tray release whose service handles install_rmm_agent.
MIN_TRAY_VERSION = (0, 8, 4)
UPDATE_COMMAND = "update"
# How long after a tray update is delivered an automatic RMM install waits for it.
TRAY_UPDATE_SETTLE = timedelta(minutes=30)
MAX_ERROR_LENGTH = 2000

_STORAGE_DIR = Path(__file__).resolve().parents[2] / "private_uploads" / "rmm-agent"
_FETCH_LOCK = asyncio.Lock()
_CHUNK_SIZE = 65536


class AgentDeployError(Exception):
    """A push that cannot be made; the message is shown to the technician."""


def file_name(os_name: str, arch: str) -> str:
    return f"myportal-rmm-{os_name}-{arch}" + (".exe" if os_name == "windows" else "")


# Paths are built only from these names, never from what a device sent.
_FILE_NAMES = {(os_name, arch): file_name(os_name, arch) for os_name, arch in PLATFORMS}


def _valid_platform(os_name: str, arch: str) -> bool:
    return (os_name, arch) in _FILE_NAMES


def release_version(value: str) -> str:
    """Validate a release selector before using it in paths or GitHub URLs."""
    value = value.strip().removeprefix("v")
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", value):
        raise ValueError("Invalid RMM release version")
    return value


def release_repo(value: str) -> str:
    """Validate an ``owner/repo`` selector before using it in GitHub URLs."""
    value = value.strip()
    if not re.fullmatch(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+", value):
        raise ValueError("Invalid RMM release repository")
    return value


def _package_dir(version: str | None = None) -> Path:
    return _STORAGE_DIR / release_version(version) if version else _STORAGE_DIR


def _metadata_path(name: str, version: str | None = None) -> Path:
    return _package_dir(version) / f"{name}.json"


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(_CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


def cached_package(os_name: str, arch: str, version: str | None = None) -> dict[str, Any] | None:
    """The cached agent build for a platform: ``path``, ``sha256``, ``version`` and ``size``."""

    name = _FILE_NAMES.get((os_name, arch))
    if name is None:
        return None
    path = _package_dir(version) / name
    try:
        metadata = json.loads(_metadata_path(name, version).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not path.is_file() or not metadata.get("sha256"):
        return None
    if version and str(metadata.get("version") or "").removeprefix("v") != release_version(version):
        return None
    return {
        "file_name": name,
        "path": path,
        "sha256": str(metadata["sha256"]).lower(),
        "version": metadata.get("version"),
        "size": path.stat().st_size,
        "signature": metadata.get("signature"),
    }


def _cached_versions() -> list[str]:
    """Agent releases kept on this server, newest first."""

    try:
        names = [path.name for path in _STORAGE_DIR.iterdir() if re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", path.name)]
    except OSError:
        return []
    return sorted(names, key=lambda name: parse_version(name) or (0, 0, 0), reverse=True)


def newest_signed_version(os_name: str, arch: str | None = None) -> tuple[int, int, int] | None:
    """The newest build on this server that a device would accept (devices refuse unsigned ones)."""

    found = [
        parse_version(package.get("version"))
        for platform_os, platform_arch in PLATFORMS
        if platform_os == os_name and arch in (None, platform_arch)
        for version in (None, *_cached_versions())
        if (package := cached_package(platform_os, platform_arch, version)) and package.get("signature")
    ]
    return max((version for version in found if version is not None), default=None)


def server_agent_builds(limit: int = 5) -> list[dict[str, Any]]:
    """The agent releases on this server for the versions page, newest first."""

    builds = []
    for version in _cached_versions():
        packages = [package for os_name, arch in PLATFORMS if (package := cached_package(os_name, arch, version))]
        if packages:
            builds.append({
                "version": version,
                "platforms": len(packages),
                "signed": all(package.get("signature") for package in packages),
            })
        if len(builds) == limit:
            break
    return builds


async def publish_version(version: str, *, rollout_percent: int, user_id: int | None) -> str:
    """Offer an agent release to devices; it must be on this server and signed."""

    try:
        version = release_version(version)
    except ValueError as exc:
        raise AgentDeployError("Choose an RMM agent version such as 1.2.3.") from exc
    packages = [package for os_name, arch in PLATFORMS if (package := cached_package(os_name, arch, version))]
    if not packages:
        raise AgentDeployError(f"RMM agent {version} is not on this server.")
    if not all(package.get("signature") for package in packages):
        raise AgentDeployError(f"RMM agent {version} is not signed yet, so devices would refuse it.")
    await deploy_repo.publish_agent_version(version, rollout_percent=rollout_percent, user_id=user_id)
    return version


async def offered_versions(device: Mapping[str, Any], os_name: str, arch: str) -> dict[str, str]:
    """What ``GET /api/rmm/agent/version`` tells a device's tray app.

    ``version`` is published for the device, so its tray app updates an older
    agent to it. ``install_version`` is for a new install or a repair: the same
    one or, when none is published for the device, the newest signed build here.
    """

    row = await deploy_repo.published_agent_version()
    if row and int(row["rollout_percent"]) <= tray_service.rollout_bucket(str(device.get("device_uid") or "")):
        row = await deploy_repo.published_agent_version(rollout_above=99)
    published = str(row["version"]) if row else ""
    if published:
        package = await ensure_package(os_name, arch, published)
        if not package or not package.get("signature"):
            published = ""
    if published:
        return {"version": published, "install_version": published}
    newest = newest_signed_version(os_name, arch)
    return {"version": "", "install_version": version_label(newest) if newest else ""}


def has_any_package(os_name: str) -> bool:
    return any(cached_package(os_name, arch) for platform_os, arch in PLATFORMS if platform_os == os_name)


def _release_assets(release: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {str(asset.get("name")): asset for asset in release.get("assets") or [] if asset.get("name")}


async def _find_agent_release(client: httpx.AsyncClient, repo: str, headers: dict[str, str]) -> dict[str, Any] | None:
    """The newest published release carrying agent builds.

    Releases that only update the portal have none, and a release can be
    published before its agent upload, so look back rather than only at the
    latest.
    """

    return await tray_installer.find_release_with_assets(client, repo, headers, _FILE_NAMES.values())


async def _download(client: httpx.AsyncClient, url: str, headers: dict[str, str], dest: Path) -> str:
    download_headers = {**headers, "Accept": "application/octet-stream"}
    tmp = dest.with_name(dest.name + ".tmp")
    digest = hashlib.sha256()
    try:
        async with client.stream("GET", url, headers=download_headers, timeout=120.0) as response:
            response.raise_for_status()
            with tmp.open("wb") as fh:
                async for chunk in response.aiter_bytes(chunk_size=_CHUNK_SIZE):
                    digest.update(chunk)
                    fh.write(chunk)
        return digest.hexdigest()
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


async def _published_sha256(client: httpx.AsyncClient, asset: dict[str, Any] | None, headers: dict[str, str]) -> str | None:
    if not asset or not asset.get("browser_download_url"):
        return None
    response = await client.get(
        asset["browser_download_url"], headers={**headers, "Accept": "application/octet-stream"}, timeout=30.0
    )
    response.raise_for_status()
    text = response.text.strip()
    return text.split()[0].lower() if text else None


_MAX_SIGNATURE_BYTES = 1024


async def _published_signature(client: httpx.AsyncClient, asset: dict[str, Any] | None, headers: dict[str, str]) -> str | None:
    """The release key's signature for a build, uploaded by the Sign release workflow.

    MyPortal only relays it: the tray app verifies it with the release public
    key built into it, so a build without one is never installed.
    """

    if not asset or not asset.get("browser_download_url"):
        return None
    try:
        response = await client.get(
            asset["browser_download_url"], headers={**headers, "Accept": "application/octet-stream"}, timeout=30.0
        )
        response.raise_for_status()
    except httpx.HTTPError as exc:
        log_warning("Could not download an RMM agent signature", asset=asset.get("name"), error=str(exc))
        return None
    text = response.content[: _MAX_SIGNATURE_BYTES + 1].decode("ascii", "replace").strip()
    if not text or len(text) > _MAX_SIGNATURE_BYTES:
        return None
    return text


def _cache_versioned_package(name: str, source: Path, metadata: dict[str, Any]) -> None:
    """Keep scheduled downloads available to trays requesting an exact release."""
    version = release_version(str(metadata["version"]))
    directory = _package_dir(version)
    directory.mkdir(parents=True, exist_ok=True)
    dest = directory / name
    metadata_path = _metadata_path(name, version)
    try:
        current = json.loads(metadata_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        current = {}
    if dest.is_file() and current == metadata:
        return
    tmp = dest.with_name(dest.name + ".tmp")
    try:
        shutil.copyfile(source, tmp)
        tmp.replace(dest)
        metadata_path.write_text(json.dumps(metadata, sort_keys=True), encoding="utf-8")
    finally:
        tmp.unlink(missing_ok=True)


async def fetch_latest_agent(*, repo: str | None = None, github_token: str | None = None, force: bool = False, version: str | None = None) -> dict[str, bool]:
    """Cache agent builds, retaining newest builds by version too for offline fallback."""

    version = release_version(version) if version else None
    settings = get_settings()
    repo = release_repo(repo or settings.github_tray_msi_repo)
    github_token = github_token if github_token is not None else settings.github_token
    results = {file_name(os_name, arch): False for os_name, arch in PLATFORMS}
    async with _FETCH_LOCK:
        _package_dir(version).mkdir(parents=True, exist_ok=True)
        headers = tray_installer._build_headers(github_token)
        async with monitored_client(httpx.AsyncClient, follow_redirects=True) as client:
            if version:
                release = None
                # Tagged tray releases commonly use a leading v, but older
                # releases can use the bare numeric version.
                for tag in (f"v{version}", version):
                    response = await client.get(
                        f"https://api.github.com/repos/{repo}/releases/tags/{tag}", headers=headers, timeout=15.0
                    )
                    if response.status_code == 404:
                        continue
                    response.raise_for_status()
                    candidate = response.json()
                    if not candidate.get("draft") and not candidate.get("prerelease"):
                        if tray_installer._parse_release_version(candidate.get("tag_name")) == version:
                            release = candidate
                            break
            else:
                release = await _find_agent_release(client, repo, headers)
            if release is None:
                log_warning("No release carries the RMM agent yet", repo=repo)
                return results
            assets = _release_assets(release)
            build_version = tray_installer._parse_release_version(release.get("tag_name"))
            for name in results:
                asset = assets.get(name)
                if not asset or not asset.get("browser_download_url"):
                    continue
                marker = {"release_id": release.get("id"), "asset_id": asset.get("id"), "asset_updated_at": asset.get("updated_at")}
                try:
                    cached = json.loads(_metadata_path(name, version).read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    cached = {}
                dest = _package_dir(version) / name
                if not force and dest.is_file() and all(cached.get(key) == value for key, value in marker.items()):
                    # Releases are signed after their builds are uploaded, so
                    # pick up a signature that appeared since the download.
                    if not cached.get("signature"):
                        signature = await _published_signature(client, assets.get(name + ".sig"), headers)
                        if signature:
                            cached = {**cached, "signature": signature}
                            _metadata_path(name, version).write_text(json.dumps(cached, sort_keys=True), encoding="utf-8")
                            results[name] = True
                    if version is None:
                        _cache_versioned_package(name, dest, cached)
                    continue
                try:
                    actual = await _download(client, asset["browser_download_url"], headers, dest)
                    expected = await _published_sha256(client, assets.get(name + ".sha256"), headers)
                    if expected and expected != actual:
                        raise ValueError(f"SHA-256 mismatch for {name}")
                    dest.with_name(dest.name + ".tmp").replace(dest)
                except Exception as exc:  # noqa: BLE001 - one platform failing leaves the rest usable
                    dest.with_name(dest.name + ".tmp").unlink(missing_ok=True)
                    log_error("Failed to download the RMM agent", repo=repo, asset=name, error=str(exc))
                    continue
                metadata = {**marker, "version": build_version, "sha256": actual}
                signature = await _published_signature(client, assets.get(name + ".sig"), headers)
                if signature:
                    metadata["signature"] = signature
                _metadata_path(name, version).write_text(json.dumps(metadata, sort_keys=True), encoding="utf-8")
                if version is None:
                    _cache_versioned_package(name, dest, metadata)
                results[name] = True
    if any(results.values()):
        log_info("RMM agent builds updated", repo=repo, updated=[name for name, done in results.items() if done])
    return results


async def ensure_package(os_name: str, arch: str, version: str | None = None) -> dict[str, Any] | None:
    package = cached_package(os_name, arch, version)
    if package is None and _valid_platform(os_name, arch):
        try:
            await fetch_latest_agent(version=version)
        except Exception as exc:  # noqa: BLE001 - reported as "not available" to the caller
            log_error("Failed to fetch the RMM agent", error=str(exc))
        package = cached_package(os_name, arch, version)
    return package


# --------------------------------------------------------------------------- #
# Pushing
# --------------------------------------------------------------------------- #


def _as_utc(value: Any) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


_VERSION_RE = re.compile(r"^v?(\d+)\.(\d+)(?:\.(\d+))?")


def parse_version(value: Any) -> tuple[int, int, int] | None:
    """``v0.8.4``, ``0.8.4-3-gabc`` or ``0.8`` as a tuple; None when unreadable."""

    match = _VERSION_RE.match(str(value or "").strip())
    if not match:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3) or 0)


def version_label(version: tuple[int, int, int]) -> str:
    return ".".join(str(part) for part in version)


def tray_version_at_least(device: Mapping[str, Any], minimum: tuple[int, int, int]) -> bool:
    """Whether the device's tray app is release ``minimum`` or later.

    A tray app that has not reported a version yet gets the benefit of the
    doubt; development builds (``0.0.0-dev``) and older releases do not.
    """

    reported = str(device.get("agent_version") or "").strip()
    if not reported:
        return True
    version = parse_version(reported)
    return version is not None and version >= minimum


def tray_can_install(device: dict[str, Any]) -> bool:
    """Whether the device's tray app handles install_rmm_agent."""

    return tray_version_at_least(device, MIN_TRAY_VERSION)


async def _published_tray_version(os_name: str) -> tuple[int, int, int] | None:
    row = await tray_repo.get_latest_tray_version(os_name)
    return parse_version(row.get("version")) if row else None


async def _request_tray_update(device: dict[str, Any], *, user_id: int | None) -> bool:
    """Queue (once) and try to deliver the tray's own ``update`` command."""

    queued = await deploy_repo.queued_command(int(device["id"]), UPDATE_COMMAND)
    command_id = int(queued["id"]) if queued else await deploy_repo.create_command(
        int(device["id"]), UPDATE_COMMAND, user_id=user_id, payload_json=json.dumps({"type": UPDATE_COMMAND})
    )
    delivered = await tray_service.send_to_device(
        str(device.get("device_uid") or ""), {"type": UPDATE_COMMAND, "command_id": command_id}
    )
    if delivered:
        await deploy_repo.set_command_status(command_id, "delivered")
    return delivered


async def ready_for_install(device_id: int, payload: Mapping[str, Any] | None = None) -> bool:
    """Whether a queued install may go to this device now (read fresh from the database,
    because the tray app reports its new version after it reconnects).

    An install queued with ``after_tray`` waits for that tray version, so the
    tray app's own update does not interrupt it."""

    device = await deploy_repo.get_tray_device(device_id)
    if not device or not tray_can_install(device):
        return False
    after_tray = parse_version((payload or {}).get("after_tray"))
    return after_tray is None or tray_version_at_least(device, after_tray)


async def _send(device: dict[str, Any], command_id: int, version: str | None = None) -> bool:
    message = {"type": INSTALL_COMMAND, "command_id": command_id}
    if version:
        message["version"] = version
    delivered = await tray_service.send_to_device(str(device.get("device_uid") or ""), message)
    if delivered:
        await deploy_repo.set_command_status(command_id, "delivered")
    return delivered


async def _record_attempt(
    device: dict[str, Any] | None,
    *,
    source: str,
    user_id: int | None,
    outcome: str,
    command_id: int | None = None,
    message: str | None = None,
    asset_id: int | None = None,
    company_id: int | None = None,
) -> None:
    """Add a row to the asset's install history; never fails the push itself."""

    device = device or {}
    try:
        await deploy_repo.record_attempt(
            company_id=device.get("company_id") if device.get("company_id") is not None else company_id,
            asset_id=device.get("asset_id") if device.get("asset_id") is not None else asset_id,
            tray_device_id=device.get("id"),
            command_id=command_id,
            source=source,
            user_id=user_id,
            outcome=outcome,
            message=(message or None) and str(message)[:MAX_ERROR_LENGTH],
        )
    except Exception as exc:  # noqa: BLE001 - the history must not stop an install
        log_error("Failed to record an RMM agent install attempt", device_id=device.get("id"), error=str(exc))


async def push_to_device(
    device: dict[str, Any], *, user_id: int | None, send: bool = True, source: str = "manual", repair: bool = False,
    version: str | None = None, after_tray: str | None = None,
) -> dict[str, Any]:
    """Queue (and try to deliver) an agent install on one tray device.

    Returns ``{"status": ..., "command_id": ...}`` where status is
    ``installed`` (nothing to do), ``sent`` (reached the device now),
    ``queued`` (the device collects it when it next connects) or
    ``updating_tray`` (the tray app is too old: it was asked to update itself
    and gets the install once it reports the new version).

    ``repair=True`` bypasses the server's existing agent record, so a missing
    or broken endpoint agent can be re-pushed. ``version`` installs that
    version instead of the one offered to the device, and ``after_tray`` holds
    the install until the tray app reports that version.

    Every call is kept in the asset's install history (``source`` says who
    started it); one MyPortal refuses is kept with the reason.
    """

    try:
        result = await _push_to_device(
            device, user_id=user_id, send=send and not after_tray, repair=repair, version=version, after_tray=after_tray
        )
    except AgentDeployError as exc:
        await _record_attempt(device, source=source, user_id=user_id, outcome="rejected", message=str(exc))
        raise
    await _record_attempt(
        device,
        source=source,
        user_id=user_id,
        outcome=result["status"],
        command_id=result["command_id"],
        message=_ATTEMPT_MESSAGES.get(result["status"]),
    )
    return result


_ATTEMPT_MESSAGES = {
    "installed": "The RMM agent was already installed.",
    "updating_tray": "The tray app was asked to update itself first; the install follows once it has.",
}


async def _push_to_device(
    device: dict[str, Any], *, user_id: int | None, send: bool, repair: bool = False,
    version: str | None = None, after_tray: str | None = None,
) -> dict[str, Any]:
    if str(device.get("status") or "") != "active":
        raise AgentDeployError("The tray app on this device is not active.")
    os_name = str(device.get("os") or "").lower()
    if os_name not in TRAY_PLATFORMS:
        raise AgentDeployError("The RMM agent can only be pushed to Windows, macOS and Linux devices.")
    if not repair and await deploy_repo.device_has_agent(device):
        return {"status": "installed", "command_id": None}
    if not has_any_package(os_name):
        await ensure_package(os_name, "amd64")
        if not has_any_package(os_name):
            raise AgentDeployError(
                "MyPortal does not have the RMM agent yet: no published release carries the agent builds."
            )

    tray_ready = tray_can_install(device)
    if not tray_ready:
        published = await _published_tray_version(os_name)
        if published is None or published < MIN_TRAY_VERSION:
            raise AgentDeployError(
                f"The tray app on this device ({device.get('agent_version')}) is too old to install the RMM agent. "
                f"Publish tray version {version_label(MIN_TRAY_VERSION)} or later under Admin > Tray > Versions "
                "so devices update, then push again."
            )

    payload = {"type": INSTALL_COMMAND}
    if version:
        payload["version"] = version
    if after_tray:
        payload["after_tray"] = after_tray
    latest = await deploy_repo.latest_install_command(int(device["id"]))
    if latest and latest.get("status") == "queued":
        command_id = int(latest["id"])
        await deploy_repo.set_command_payload(command_id, json.dumps(payload))
    else:
        command_id = await deploy_repo.create_install_command(
            int(device["id"]), user_id=user_id, payload_json=json.dumps(payload)
        )
    if not tray_ready:
        # The install stays queued (the drain holds it back) until the
        # updated tray app reports a version that understands it.
        if send:
            await _request_tray_update(device, user_id=user_id)
        else:
            queued = await deploy_repo.queued_command(int(device["id"]), UPDATE_COMMAND)
            if not queued:
                await deploy_repo.create_command(
                    int(device["id"]), UPDATE_COMMAND, user_id=user_id, payload_json=json.dumps({"type": UPDATE_COMMAND})
                )
        log_info("Queued RMM agent install behind a tray update", device_id=device.get("id"), command_id=command_id)
        return {"status": "updating_tray", "command_id": command_id}
    delivered = await _send(device, command_id, version) if send else False
    log_info(
        "Queued RMM agent install", device_id=device.get("id"), command_id=command_id, delivered=delivered, user_id=user_id
    )
    return {"status": "sent" if delivered else "queued", "command_id": command_id}


async def push_to_asset(asset_id: int, *, company_id: int, user_id: int | None, repair: bool = False) -> dict[str, Any]:
    device = await deploy_repo.get_asset_tray_device(asset_id)
    if not device or device.get("company_id") is None or int(device["company_id"]) != int(company_id):
        message = "This device has no MyPortal tray app, which installs the RMM agent. Install the tray app first."
        await _record_attempt(
            None, source="repair" if repair else "manual", user_id=user_id, outcome="rejected", message=message,
            asset_id=asset_id, company_id=company_id,
        )
        raise AgentDeployError(message)
    return await push_to_device(device, user_id=user_id, repair=repair, source="repair" if repair else "manual")


async def latest_tray_version(os_name: str) -> tuple[int, int, int] | None:
    """The newest release a pushed tray ``update`` installs on this platform.

    That is the newer of the version published under Admin > Tray > Versions
    and the tray release cached on this server (see ``GET /api/tray/version``).
    """

    row = await tray_repo.get_latest_tray_version(os_name)
    if not row and os_name != "linux":
        row = await tray_repo.get_latest_tray_version("all")
    candidates = [parse_version(row.get("version")) if row else None]
    cached = tray_installer.get_cached_latest_release_info()
    if isinstance(cached, dict):
        candidates.append(parse_version(cached.get("version")))
    found = [version for version in candidates if version is not None]
    return max(found) if found else None


async def latest_rmm_version(os_name: str) -> tuple[int, int, int] | None:
    """The newest agent a technician's upgrade installs: published, or signed and on this server."""

    row = await deploy_repo.published_agent_version()
    candidates = [parse_version(row["version"]) if row else None, newest_signed_version(os_name)]
    return max((version for version in candidates if version is not None), default=None)


async def upgrade_asset(asset_id: int, *, company_id: int, user_id: int | None) -> dict[str, Any]:
    """Bring a device's tray app and RMM agent up to their latest versions.

    Returns ``{"status": ..., "command_id": ..., "latest_version": ...,
    "rmm_version": ...}``. ``rmm_version`` is set when the RMM agent is behind.
    Status is ``current`` (nothing to do), ``updating_tray`` (the tray app was
    asked to update itself; an RMM agent that is behind follows once it has),
    ``already_queued`` (a tray update is waiting for the device) or, when only
    the RMM agent lags, ``sent``/``queued`` for its reinstall.
    """

    device = await deploy_repo.get_asset_tray_device(asset_id)
    if not device or device.get("company_id") is None or int(device["company_id"]) != int(company_id):
        raise AgentDeployError("This device has no MyPortal tray app, which upgrades the RMM agent.")
    os_name = str(device.get("os") or "").lower()
    if os_name not in TRAY_PLATFORMS:
        raise AgentDeployError("The RMM agent can only be upgraded on Windows, macOS and Linux devices.")
    latest = await latest_tray_version(os_name)
    if latest is None:
        raise AgentDeployError(
            "MyPortal does not know the latest release yet. Publish a tray version under Admin > Tray > Versions "
            "or let the tray installer download finish, then try again."
        )
    label = version_label(latest)
    agent = await rmm_repo.get_asset_agent(asset_id)
    agent_version = parse_version(agent.get("agent_version")) if agent else None
    latest_rmm = await latest_rmm_version(os_name) if agent else None
    rmm_label = None
    if latest_rmm is not None and (agent_version is None or agent_version < latest_rmm):
        rmm_label = version_label(latest_rmm)

    tray_version = parse_version(device.get("agent_version"))
    if tray_version is None or tray_version < latest:
        command_id, delivered = await tray_service.dispatch_update_command(
            device,
            initiated_by_user_id=user_id,
            extra_payload={"latest_tray_version": label, "current_agent_version": device.get("agent_version")},
        )
        if command_id is None:
            return {"status": "already_queued", "command_id": None, "latest_version": label, "rmm_version": rmm_label}
        log_info("Requested a tray app upgrade", device_id=device.get("id"), delivered=delivered)
        if rmm_label:
            try:
                await push_to_device(
                    device, user_id=user_id, repair=True, source="upgrade", version=rmm_label, after_tray=label
                )
            except AgentDeployError as exc:
                # The tray app is updating already; the reason is in the install history.
                log_warning("RMM agent upgrade not queued", device_id=device.get("id"), reason=str(exc))
                rmm_label = None
        return {
            "status": "updating_tray", "command_id": command_id, "latest_version": label,
            "rmm_version": rmm_label, "delivered": delivered,
        }

    if rmm_label is None:
        return {"status": "current", "command_id": None, "latest_version": label, "rmm_version": None}
    result = await push_to_device(device, user_id=user_id, repair=True, source="upgrade", version=rmm_label)
    return {**result, "latest_version": label, "rmm_version": rmm_label}


async def upgrade_new_device(device: dict[str, Any]) -> int | None:
    """Queue a tray update for a device that enrols on an outdated release.

    The ``update`` command is only queued: the tray service receives it when it
    opens its WebSocket after enrolment, so the install is not interrupted.
    Development builds and devices that have not reported a version are left
    alone. Returns the command id, or ``None`` when nothing was queued.
    """

    os_name = str(device.get("os") or "").lower()
    if os_name not in TRAY_PLATFORMS or str(device.get("status") or "") != "active":
        return None
    reported = str(device.get("agent_version") or "").strip()
    current = parse_version(reported)
    if current is None or "dev" in reported.lower():
        return None
    latest = await latest_tray_version(os_name)
    if latest is None or current >= latest:
        return None
    command_id, _delivered = await tray_service.dispatch_update_command(
        device,
        initiated_by_user_id=None,
        extra_payload={
            "reason": "first_checkin",
            "latest_tray_version": version_label(latest),
            "current_agent_version": reported,
        },
    )
    if command_id is not None:
        log_info(
            "Queued an automatic upgrade for a newly enrolled tray device",
            device_id=device.get("id"),
            current_version=reported,
            latest_version=version_label(latest),
        )
    return command_id


async def _tray_update_pending(device_id: int) -> bool:
    """Whether a tray update is waiting for, or was just handed to, the device."""

    if await deploy_repo.queued_command(device_id, UPDATE_COMMAND):
        return True
    since = datetime.now(timezone.utc).replace(tzinfo=None) - TRAY_UPDATE_SETTLE
    return await tray_repo.get_recent_delivered_command(device_id, UPDATE_COMMAND, since=since) is not None


async def _auto_enabled(company_id: Any) -> bool:
    if company_id is None:
        return False
    company = await companies_repo.get_company_by_id(int(company_id))
    return bool(company and company.get("rmm_agent_auto_deploy"))


async def _recently_tried(device_id: int, now: datetime) -> bool:
    latest = await deploy_repo.latest_install_command(device_id)
    if not latest:
        return False
    if latest.get("status") == "queued":
        return True
    created = _as_utc(latest.get("created_at"))
    return created is not None and now - created < timedelta(hours=AUTO_RETRY_HOURS)


async def auto_deploy_device(device: dict[str, Any], *, now: datetime | None = None) -> bool:
    """Queue an install for a connecting device when its company deploys automatically.

    Only queues: the caller's queued-command drain delivers it. Returns True
    when a command was queued.
    """

    if str(device.get("os") or "").lower() not in TRAY_PLATFORMS or str(device.get("status") or "") != "active":
        return False
    if not await _auto_enabled(device.get("company_id")):
        return False
    if await deploy_repo.device_has_agent(device):
        return False
    if await _tray_update_pending(int(device["id"])):
        # The tray app restarts to update; install once it reconnects on the new release.
        return False
    now = now or datetime.now(timezone.utc)
    if await _recently_tried(int(device["id"]), now):
        return False
    try:
        result = await _push_to_device(device, user_id=None, send=False)
    except AgentDeployError as exc:
        log_warning("Automatic RMM agent install skipped", device_id=device.get("id"), reason=str(exc))
        # The device connects often: keep one row for a reason that repeats.
        latest = await deploy_repo.latest_device_attempt(int(device["id"]))
        created = _as_utc(latest.get("created_at")) if latest else None
        repeated = (
            latest is not None
            and latest.get("outcome") == "rejected"
            and latest.get("message") == str(exc)
            and created is not None
            and now - created < timedelta(hours=AUTO_RETRY_HOURS)
        )
        if not repeated:
            await _record_attempt(device, source="auto", user_id=None, outcome="rejected", message=str(exc))
        return False
    await _record_attempt(
        device, source="auto", user_id=None, outcome=result["status"], command_id=result["command_id"],
        message=_ATTEMPT_MESSAGES.get(result["status"]),
    )
    return True


async def auto_deploy_company(company_id: int, *, user_id: int | None = None) -> dict[str, int]:
    """Push the agent to every device of a company that does not have it.

    Devices that were reached are spaced :data:`COMPANY_PUSH_STAGGER_SECONDS`
    apart, so this can take a while: request handlers run it through
    :func:`start_company_deploy` instead of awaiting it.
    """

    counts = {"sent": 0, "queued": 0, "skipped": 0}
    for device in await deploy_repo.list_company_devices_without_agent(company_id):
        if str(device.get("os") or "").lower() not in TRAY_PLATFORMS:
            counts["skipped"] += 1
            continue
        try:
            result = await push_to_device(device, user_id=user_id, source="company")
        except AgentDeployError as exc:
            log_warning("RMM agent push skipped", device_id=device.get("id"), reason=str(exc))
            counts["skipped"] += 1
            continue
        except Exception as exc:  # noqa: BLE001 - one device failing must not stop the rest
            log_error("RMM agent push failed", device_id=device.get("id"), error=str(exc))
            counts["skipped"] += 1
            continue
        counts[result["status"]] = counts.get(result["status"], 0) + 1
        if result["status"] in ("sent", "updating_tray") and COMPANY_PUSH_STAGGER_SECONDS > 0:
            await asyncio.sleep(COMPANY_PUSH_STAGGER_SECONDS)
    log_info("Pushed the RMM agent to a company", company_id=company_id, **counts)
    return counts


_COMPANY_PUSHES: set[int] = set()


def start_company_deploy(company_id: int, *, user_id: int | None = None) -> bool:
    """Run :func:`auto_deploy_company` in the background.

    Returns False when a push to this company is already running.
    """

    company_id = int(company_id)
    if company_id in _COMPANY_PUSHES:
        return False
    _COMPANY_PUSHES.add(company_id)

    async def _run() -> dict[str, int]:
        try:
            return await auto_deploy_company(company_id, user_id=user_id)
        finally:
            _COMPANY_PUSHES.discard(company_id)

    def _on_error(exc: Exception) -> None:
        log_error("RMM agent company push failed", company_id=company_id, error=str(exc))

    try:
        background_tasks.queue_background_task(
            _run, description=f"rmm-agent-company-push-{company_id}", on_error=_on_error
        )
    except Exception:
        _COMPANY_PUSHES.discard(company_id)
        raise
    log_info("Queued RMM agent push to a company", company_id=company_id, user_id=user_id)
    return True


async def record_result(device: dict[str, Any], command_id: int, *, ok: bool, message: str | None) -> bool:
    """Store what the tray app reported for an install command it was sent."""

    command = await deploy_repo.get_install_command(command_id, int(device["id"]))
    if not command:
        return False
    error = None if ok else ((message or "").strip() or "The tray app could not install the RMM agent.")[:MAX_ERROR_LENGTH]
    await deploy_repo.set_command_status(command_id, "completed" if ok else "error", error=error)
    log_info("RMM agent install reported", device_id=device.get("id"), command_id=command_id, ok=ok)
    return True


# A tray app that was sent the install but has not reported back by then
# probably lost it (restarted, or an older build that ignores the command).
NO_REPORT_HOURS = 2
SOURCE_LABELS = {"manual": "Technician", "company": "Company-wide push", "auto": "Automatic install", "repair": "Technician repair", "upgrade": "Technician upgrade"}


def describe_attempt(attempt: dict[str, Any], *, now: datetime | None = None) -> dict[str, Any]:
    """How an install attempt went: ``state``, a status ``variant`` and ``label``,
    and the ``reason`` behind it, from the attempt and its tray command."""

    outcome = str(attempt.get("outcome") or "")
    command_status = attempt.get("command_status")
    message = attempt.get("message")
    if outcome == "rejected":
        state, variant, label, reason = "rejected", "error", "Not sent", message or "MyPortal could not send the install."
    elif outcome == "installed":
        state, variant, label, reason = "installed", "success", "Already installed", message
    elif command_status == "completed":
        state, variant, label, reason = "completed", "success", "Installed", "The tray app installed the RMM agent."
    elif command_status == "error":
        state, variant, label = "failed", "error", "Failed"
        reason = attempt.get("command_error") or "The tray app reported a failure without a reason."
    elif command_status == "delivered":
        delivered = _as_utc(attempt.get("command_delivered_at")) or _as_utc(attempt.get("created_at"))
        if delivered and (now or datetime.now(timezone.utc)) - delivered > timedelta(hours=NO_REPORT_HOURS):
            state, variant, label = "no_report", "warning", "No report"
            reason = (
                f"The tray app was sent the install but has not reported back within {NO_REPORT_HOURS} hours. "
                "Check that the device is online and its tray app is up to date, then push again."
            )
        else:
            state, variant, label = "installing", "info", "Installing"
            reason = "Sent to the tray app, which is installing the RMM agent."
    elif command_status == "queued":
        if outcome == "updating_tray":
            state, variant, label = "updating_tray", "info", "Waiting for tray update"
            reason = message
        else:
            state, variant, label = "queued", "info", "Waiting for device"
            reason = "Queued until the device's tray app connects."
    else:
        state, variant, label, reason = "unknown", "neutral", "Unknown", message or "The tray command is gone."
    if attempt.get("source") == "repair" and state == "completed":
        label = "Repaired"
        reason = "The tray app reinstalled the RMM agent and verified its connection."
    elif attempt.get("source") == "upgrade" and state == "completed":
        label = "Upgraded"
        reason = "The tray app upgraded the RMM agent and verified its connection."
    return {
        "id": attempt.get("id"),
        "created_at": attempt.get("created_at"),
        "source": attempt.get("source"),
        "source_label": SOURCE_LABELS.get(str(attempt.get("source") or ""), "Technician"),
        "requested_by_email": attempt.get("requested_by_email"),
        "state": state,
        "variant": variant,
        "label": label,
        "reason": reason,
    }


async def asset_install_history(asset_id: int, *, limit: int = 20) -> list[dict[str, Any]]:
    now = datetime.now(timezone.utc)
    return [describe_attempt(row, now=now) for row in await deploy_repo.list_asset_attempts(asset_id, limit=limit)]


async def company_latest_attempts(company_id: int) -> dict[int, dict[str, Any]]:
    """The latest install attempt of each of a company's assets, described."""

    now = datetime.now(timezone.utc)
    rows = await deploy_repo.latest_company_attempts(company_id)
    return {asset_id: describe_attempt(row, now=now) for asset_id, row in rows.items()}


async def asset_deploy_state(asset_id: int, company_id: int) -> dict[str, Any] | None:
    """The asset page's view of the latest push, or None without an active tray device."""

    device = await deploy_repo.get_asset_tray_device(asset_id)
    if not device or device.get("company_id") is None or int(device["company_id"]) != int(company_id):
        return None
    latest = await deploy_repo.latest_install_command(int(device["id"]))
    supported = str(device.get("os") or "").lower() in TRAY_PLATFORMS
    return {
        "supported": supported,
        "tray_version": device.get("agent_version"),
        "tray_outdated": not tray_can_install(device),
        "min_tray_version": version_label(MIN_TRAY_VERSION),
        "status": latest.get("status") if latest else None,
        "error": latest.get("error") if latest else None,
        "requested_at": latest.get("created_at") if latest else None,
    }
