"""Gitea client used to load RMM scripts from a repository.

Gitea is where scripts are written and reviewed. MyPortal reads them, and only
writes the folder skeleton (``Common/``, ``Companies/<company>/``) with
:func:`create_files`. The repository, branch and optional folder come from the
``gitea`` integration module (``GITEA_*`` settings in ``.env``).

Two more repositories sit beside the scripts under the same owner:
``Public-Files`` (:func:`public_settings`), public downloads, and
``Private-Files`` (:func:`private_files_settings`), the files scripts deploy to
endpoints through MyPortal, with the same ``Common/`` and ``Companies/`` layout.

For MyPortal sign-in, :func:`sign_in_as` makes the bundled Gitea create a
technician's account and :func:`set_collaborator` gives it access to the
repository (see ``app.services.gitea_sign_in``).
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from itertools import islice
from typing import Any, AsyncIterator, Iterable
from urllib.parse import quote

import asyncio
import base64
import hashlib
import json
import re

import httpx

from app.services import modules as modules_service

_TIMEOUT = httpx.Timeout(30.0, connect=10.0)
_TREE_PAGE_SIZE = 1000
_MAX_TREE_PAGES = 50
_DOWNLOAD_CONCURRENCY = 8


class GiteaError(RuntimeError):
    """Raised when Gitea is not configured or a request fails."""


@dataclass(frozen=True)
class GiteaSettings:
    base_url: str
    public_url: str
    api_token: str
    owner: str
    repo: str
    branch: str
    path: str
    verify_ssl: bool


@dataclass(frozen=True)
class GiteaFile:
    path: str
    sha: str
    size: int


async def load_settings() -> GiteaSettings:
    module = await modules_service.get_module("gitea", redact=False)
    if not module or not module.get("enabled"):
        raise GiteaError("The Gitea scripts module is not enabled.")
    settings: dict[str, Any] = module.get("settings") or {}
    base_url = str(settings.get("base_url") or "").strip().rstrip("/")
    repository = str(settings.get("repository") or "").strip().strip("/")
    if not base_url:
        raise GiteaError("Set GITEA_BASE_URL to the address of your Gitea server.")
    if not base_url.lower().startswith(("https://", "http://")):
        raise GiteaError("GITEA_BASE_URL must start with https:// or http://.")
    public_url = str(settings.get("public_url") or "").strip().rstrip("/")
    if public_url and (
        public_url.startswith("//") or not public_url.lower().startswith(("https://", "http://", "/"))
    ):
        raise GiteaError("GITEA_PUBLIC_URL must start with https://, http:// or /.")
    owner, _, repo = repository.partition("/")
    if not owner or not repo or "/" in repo:
        raise GiteaError("Set GITEA_SCRIPTS_REPOSITORY to owner/name, for example msp/rmm-scripts.")
    return GiteaSettings(
        base_url=base_url,
        public_url=public_url or base_url,
        api_token=str(settings.get("api_token") or "").strip(),
        owner=owner,
        repo=repo,
        branch=str(settings.get("branch") or "").strip() or "main",
        path=str(settings.get("path") or "").strip().strip("/"),
        verify_ssl=bool(settings.get("verify_ssl", True)),
    )


def _headers(settings: GiteaSettings) -> dict[str, str]:
    headers = {"Accept": "application/json", "User-Agent": "MyPortal-RMM"}
    if settings.api_token:
        headers["Authorization"] = "token " + settings.api_token
    return headers


def _repo_url(settings: GiteaSettings) -> str:
    return settings.base_url + "/api/v1/repos/" + quote(settings.owner, safe="") + "/" + quote(settings.repo, safe="")


def _client(settings: GiteaSettings) -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=_TIMEOUT, verify=settings.verify_ssl, headers=_headers(settings))


def _raise_for(response: httpx.Response, action: str) -> None:
    if response.status_code == 401 or response.status_code == 403:
        raise GiteaError(f"Gitea refused access while {action}. Check GITEA_API_TOKEN.")
    if response.status_code == 404:
        raise GiteaError(f"Gitea could not find the repository or branch while {action}.")
    if response.status_code >= 400:
        raise GiteaError(f"Gitea returned HTTP {response.status_code} while {action}.")


def _in_folder(path: str, folder: str) -> bool:
    return not folder or path == folder or path.startswith(folder + "/")


async def list_files(settings: GiteaSettings) -> list[GiteaFile]:
    """Return every file in the configured branch and folder."""

    files: list[GiteaFile] = []
    url = _repo_url(settings) + "/git/trees/" + quote(settings.branch, safe="")
    try:
        async with _client(settings) as client:
            for page in range(1, _MAX_TREE_PAGES + 1):
                response = await client.get(
                    url, params={"recursive": "true", "per_page": _TREE_PAGE_SIZE, "page": page}
                )
                _raise_for(response, "listing scripts")
                payload = response.json()
                for entry in payload.get("tree") or []:
                    if entry.get("type") != "blob":
                        continue
                    path = str(entry.get("path") or "")
                    if path and _in_folder(path, settings.path):
                        files.append(GiteaFile(path=path, sha=str(entry.get("sha") or ""), size=int(entry.get("size") or 0)))
                if not payload.get("truncated"):
                    break
    except httpx.HTTPError as exc:
        raise GiteaError(f"Could not reach Gitea: {exc.__class__.__name__}") from exc
    return files


async def fetch_file(settings: GiteaSettings, path: str, *, client: httpx.AsyncClient | None = None) -> bytes:
    """Return the raw content of one file on the configured branch."""

    encoded = "/".join(quote(part, safe="") for part in path.split("/"))
    url = _repo_url(settings) + "/raw/" + encoded
    try:
        if client is not None:
            response = await client.get(url, params={"ref": settings.branch})
        else:
            async with _client(settings) as owned_client:
                response = await owned_client.get(url, params={"ref": settings.branch})
    except httpx.HTTPError as exc:
        raise GiteaError(f"Could not reach Gitea: {exc.__class__.__name__}") from exc
    _raise_for(response, "downloading " + path)
    return response.content


async def file_batches(
    settings: GiteaSettings, paths: Iterable[str],
) -> AsyncIterator[list[tuple[str, bytes]]]:
    """Download bounded batches using one connection pool, in input order.

    Wait for every request in a batch before raising an error so no requests
    outlive the client. File bodies are retained in bounded batches.
    """
    pending = iter(paths)
    batch = list(islice(pending, _DOWNLOAD_CONCURRENCY))
    if not batch:
        return
    async with _client(settings) as client:
        while batch:
            results = await asyncio.gather(
                *(fetch_file(settings, path, client=client) for path in batch),
                return_exceptions=True,
            )
            for result in results:
                if isinstance(result, BaseException):
                    raise result
            yield list(zip(batch, results))
            batch = list(islice(pending, _DOWNLOAD_CONCURRENCY))


async def resolve_commit(settings: GiteaSettings) -> str:
    """Pin the configured branch before downloading associated files."""
    try:
        async with _client(settings) as client:
            response = await client.get(_repo_url(settings) + "/branches/" + quote(settings.branch, safe=""))
    except httpx.HTTPError as exc:
        raise GiteaError(f"Could not reach Gitea: {exc.__class__.__name__}") from exc
    _raise_for(response, "resolving the script file version")
    try:
        sha = response.json()["commit"]["id"]
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise ValueError("Invalid commit")
    except (ValueError, KeyError, TypeError) as exc:
        raise GiteaError("Gitea returned an invalid file commit.") from exc
    return sha


async def fetch_blob(
    settings: GiteaSettings, sha: str, *, max_bytes: int,
    path: str | None = None, ref: str | None = None,
) -> bytes:
    """Fetch an immutable Git blob, preserving the file version queued for a run."""
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise GiteaError("Gitea returned an invalid file version.")
    url = _repo_url(settings) + "/git/blobs/" + sha
    try:
        async with _client(settings) as client:
            async with client.stream("GET", url) as response:
                _raise_for(response, "downloading a script file")
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    data.extend(chunk)
                    if len(data) > max_bytes * 2 + 65536:
                        raise GiteaError("The script file exceeds the download size limit.")
    except httpx.HTTPError as exc:
        raise GiteaError(f"Could not reach Gitea: {exc.__class__.__name__}") from exc
    try:
        payload = json.loads(data)
        if not isinstance(payload, dict):
            raise ValueError("Unexpected blob response")
        # Gitea omits content above API.DEFAULT_MAX_BLOB_SIZE. The raw
        # endpoint has no such threshold; only use it at a pinned commit.
        omitted = payload.get("encoding") is None and payload.get("content") is None
        if omitted and path and ref and re.fullmatch(r"[0-9a-f]{40}", ref):
            encoded = "/".join(quote(part, safe="") for part in path.split("/"))
            try:
                async with _client(settings) as client:
                    async with client.stream("GET", _repo_url(settings) + "/raw/" + encoded, params={"ref": ref}) as response:
                        _raise_for(response, "downloading a script file")
                        data = bytearray()
                        async for chunk in response.aiter_bytes():
                            data.extend(chunk)
                            if len(data) > max_bytes:
                                raise GiteaError("The script file exceeds the download size limit.")
            except httpx.HTTPError as exc:
                raise GiteaError(f"Could not reach Gitea: {exc.__class__.__name__}") from exc
            raw = bytes(data)
        elif omitted:
            raise GiteaError("Gitea omitted the script file content. Queue a new run to download it at a pinned commit.")
        else:
            if payload.get("encoding") != "base64" or not isinstance(payload.get("content"), str):
                raise ValueError("Unexpected blob encoding")
            raw = base64.b64decode("".join(payload["content"].split()), validate=True)
    except (ValueError, KeyError, TypeError) as exc:
        raise GiteaError("Gitea returned an unreadable script file.") from exc
    if len(raw) > max_bytes:
        raise GiteaError("The script file exceeds the download size limit.")
    digest = hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw, usedforsecurity=False).hexdigest()
    if digest != sha:
        raise GiteaError("The script file did not match its Gitea version.")
    return raw


async def create_files(settings: GiteaSettings, files: dict[str, str | bytes], message: str) -> None:
    """Create files on the configured branch in a single commit.

    ``files`` maps repository paths to their content. Needs a token with write
    access to the repository.
    """

    if not files:
        return
    body = {
        "branch": settings.branch,
        "message": message,
        "files": [
            {
                "operation": "create", "path": path,
                "content": base64.b64encode(content if isinstance(content, bytes) else content.encode("utf-8")).decode("ascii"),
            }
            for path, content in files.items()
        ],
    }
    try:
        async with _client(settings) as client:
            response = await client.post(_repo_url(settings) + "/contents", json=body)
    except httpx.HTTPError as exc:
        raise GiteaError(f"Could not reach Gitea: {exc.__class__.__name__}") from exc
    if response.status_code in (401, 403):
        raise GiteaError("Gitea refused to create folders. GITEA_API_TOKEN needs write access to the repository.")
    _raise_for(response, "creating folders")


async def delete_files(settings: GiteaSettings, files: dict[str, str], message: str) -> None:
    """Delete files, given as repository path to blob sha, in a single commit."""

    if not files:
        return
    body = {
        "branch": settings.branch,
        "message": message,
        "files": [{"operation": "delete", "path": path, "sha": sha} for path, sha in files.items()],
    }
    try:
        async with _client(settings) as client:
            response = await client.post(_repo_url(settings) + "/contents", json=body)
    except httpx.HTTPError as exc:
        raise GiteaError(f"Could not reach Gitea: {exc.__class__.__name__}") from exc
    if response.status_code in (401, 403):
        raise GiteaError("Gitea refused to delete files. GITEA_API_TOKEN needs write access to the repository.")
    _raise_for(response, "deleting files")


# Headers the bundled Gitea trusts from its proxy (REVERSE_PROXY_AUTHENTICATION_*).
SIGN_IN_USER_HEADER = "X-WEBAUTH-USER"
SIGN_IN_EMAIL_HEADER = "X-WEBAUTH-EMAIL"
SIGN_IN_NAME_HEADER = "X-WEBAUTH-FULLNAME"


def sign_in_headers(login: str, *, email: str = "", full_name: str = "") -> dict[str, str]:
    headers = {SIGN_IN_USER_HEADER: login}
    if email:
        headers[SIGN_IN_EMAIL_HEADER] = email
    if full_name:
        headers[SIGN_IN_NAME_HEADER] = full_name
    return headers


async def sign_in_as(settings: GiteaSettings, login: str, *, email: str = "", full_name: str = "") -> None:
    """Open a page as ``login`` the way the proxy does, so Gitea creates the
    account on first use. MyPortal reaches Gitea from an address Gitea trusts
    as its proxy; the API token is not sent."""

    headers = {"User-Agent": "MyPortal-RMM", **sign_in_headers(login, email=email, full_name=full_name)}
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT, verify=settings.verify_ssl, headers=headers) as client:
            response = await client.get(settings.base_url + "/user/settings")
    except httpx.HTTPError as exc:
        raise GiteaError(f"Could not reach Gitea: {exc.__class__.__name__}") from exc
    if response.status_code != 200:
        raise GiteaError(
            f"Gitea did not sign in {login} (HTTP {response.status_code}). "
            "MyPortal sign-in needs the bundled Gitea, which trusts MyPortal's sign-in headers."
        )


async def set_collaborator(settings: GiteaSettings, login: str, permission: str) -> None:
    """Give ``login`` read or write access to the script repository."""

    url = _repo_url(settings) + "/collaborators/" + quote(login, safe="")
    try:
        async with _client(settings) as client:
            response = await client.put(url, json={"permission": permission})
    except httpx.HTTPError as exc:
        raise GiteaError(f"Could not reach Gitea: {exc.__class__.__name__}") from exc
    if response.status_code == 422:
        raise GiteaError(f"Gitea has no account named {login}.")
    _raise_for(response, "giving " + login + " access")


async def remove_collaborator(settings: GiteaSettings, login: str) -> None:
    url = _repo_url(settings) + "/collaborators/" + quote(login, safe="")
    try:
        async with _client(settings) as client:
            response = await client.delete(url)
    except httpx.HTTPError as exc:
        raise GiteaError(f"Could not reach Gitea: {exc.__class__.__name__}") from exc
    _raise_for(response, "removing " + login + "'s access")


def repository_url(settings: GiteaSettings) -> str:
    """Link to the script repository in the Gitea web interface."""

    return settings.public_url + "/" + quote(settings.owner, safe="") + "/" + quote(settings.repo, safe="")


def web_url(settings: GiteaSettings, path: str) -> str:
    """Link to a script in the Gitea web editor."""

    encoded = "/".join(quote(part, safe="") for part in path.split("/"))
    return (
        repository_url(settings) + "/src/branch/" + quote(settings.branch, safe="") + "/" + encoded
    )


PUBLIC_FILES_REPOSITORY = "Public-Files"
PRIVATE_FILES_REPOSITORY = "Private-Files"


def _files_repository(settings: GiteaSettings, repo: str) -> GiteaSettings:
    if settings.repo.casefold() in (PUBLIC_FILES_REPOSITORY.casefold(), PRIVATE_FILES_REPOSITORY.casefold()):
        raise GiteaError(f"The scripts repository must be separate from {PUBLIC_FILES_REPOSITORY} and {PRIVATE_FILES_REPOSITORY}.")
    return replace(settings, repo=repo, branch="main", path="")


def public_settings(settings: GiteaSettings) -> GiteaSettings:
    """The separate public download repository owned by the scripts owner."""
    return _files_repository(settings, PUBLIC_FILES_REPOSITORY)


def private_files_settings(settings: GiteaSettings) -> GiteaSettings:
    """The private repository of files scripts deploy, owned by the scripts owner."""
    return _files_repository(settings, PRIVATE_FILES_REPOSITORY)


async def token_login(settings: GiteaSettings) -> str:
    """The Gitea account MyPortal's API token belongs to."""

    try:
        async with _client(settings) as client:
            response = await client.get(settings.base_url + "/api/v1/user")
    except httpx.HTTPError as exc:
        raise GiteaError(f"Could not reach Gitea: {exc.__class__.__name__}") from exc
    _raise_for(response, "reading the API token's account")
    login = str((response.json() or {}).get("login") or "")
    if not login:
        raise GiteaError("Gitea did not say which account the API token belongs to.")
    return login


_GLOB_SPECIAL = re.compile(r"([\\*?\[\]{}!])")


def glob_literal(text: str) -> str:
    """``text`` escaped for a Gitea branch protection file pattern."""

    return _GLOB_SPECIAL.sub(r"\\\1", text)


def _same_names(current: Any, wanted: list[str]) -> bool:
    return sorted(str(name).casefold() for name in current or []) == sorted(name.casefold() for name in wanted)


async def protect_branch(settings: GiteaSettings, writers: Iterable[str], open_patterns: Iterable[str]) -> bool:
    """Let only ``writers`` change the branch, except for files matching
    ``open_patterns``, which anyone with write access may still change.

    Gitea checks every pushed, web-edited or API commit against the rule, so
    a technician's write grant covers only the open files. Returns whether
    the rule was created or changed."""

    names = sorted({name for name in writers if name}, key=str.casefold)
    patterns = ";".join(pattern for pattern in open_patterns if pattern)
    wanted: dict[str, Any] = {
        "enable_push": True,
        "enable_push_whitelist": True,
        "push_whitelist_usernames": names,
        "push_whitelist_deploy_keys": False,
        "enable_merge_whitelist": True,
        "merge_whitelist_usernames": names,
        "unprotected_file_patterns": patterns,
    }
    collection = _repo_url(settings) + "/branch_protections"
    rule_url = collection + "/" + quote(settings.branch, safe="")
    action = "protecting the " + settings.repo + " branch " + settings.branch
    try:
        async with _client(settings) as client:
            current = await client.get(rule_url)
            if current.status_code == 404:
                response = await client.post(
                    collection, json={"rule_name": settings.branch, "branch_name": settings.branch, **wanted}
                )
            else:
                _raise_for(current, action)
                rule = current.json() or {}
                if (
                    all(rule.get(key) == value for key, value in wanted.items() if not key.endswith("_usernames"))
                    and _same_names(rule.get("push_whitelist_usernames"), names)
                    and _same_names(rule.get("merge_whitelist_usernames"), names)
                ):
                    return False
                response = await client.patch(rule_url, json=wanted)
    except httpx.HTTPError as exc:
        raise GiteaError(f"Could not reach Gitea: {exc.__class__.__name__}") from exc
    _raise_for(response, action)
    return True


async def ensure_push_hook(settings: GiteaSettings, url: str, secret: str, *, match: str) -> bool:
    """Make the repository send push events for its branch to ``url``, signed
    with ``secret``. A hook whose address contains ``match`` is MyPortal's own:
    it is updated when its address differs and any duplicates are removed.
    Returns whether a hook was created or changed."""

    wanted: dict[str, Any] = {
        "config": {"url": url, "content_type": "json", "secret": secret},
        "events": ["push"],
        "active": True,
        "branch_filter": settings.branch,
    }
    collection = _repo_url(settings) + "/hooks"
    action = "registering the " + settings.repo + " webhook"
    try:
        async with _client(settings) as client:
            current = await client.get(collection)
            _raise_for(current, action)
            ours = [
                hook for hook in (current.json() or [])
                if isinstance(hook, dict) and match in str((hook.get("config") or {}).get("url") or "")
            ]
            for extra in ours[1:]:
                removed = await client.delete(collection + "/" + str(int(extra["id"])))
                _raise_for(removed, action)
            if not ours:
                response = await client.post(collection, json={"type": "gitea", **wanted})
            else:
                hook = ours[0]
                if (
                    (hook.get("config") or {}).get("url") == url
                    and hook.get("active")
                    and list(hook.get("events") or []) == ["push"]
                    and (hook.get("branch_filter") or "") == settings.branch
                ):
                    return len(ours) > 1
                response = await client.patch(collection + "/" + str(int(hook["id"])), json=wanted)
    except httpx.HTTPError as exc:
        raise GiteaError(f"Could not reach Gitea: {exc.__class__.__name__}") from exc
    _raise_for(response, action)
    return True
