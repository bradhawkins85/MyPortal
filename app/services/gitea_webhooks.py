"""Refresh MyPortal's script library when Gitea reports a push.

MyPortal registers a push webhook on the scripts repository and on
``Private-Files`` (:func:`ensure_webhooks`, run by the background folder
check). When a script or a file is added, edited or deleted, Gitea posts to
``/api/webhooks/gitea`` and MyPortal re-reads that repository in the
background, so nobody has to press *Sync from Gitea*. ``Public-Files`` has no
list in MyPortal (downloads go straight to Gitea), so it needs no hook.

Deliveries are signed with a secret derived from ``SESSION_SECRET``; the
webhook address carries a short fingerprint of it so a changed secret makes
the next check update the hooks.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from typing import Any, Mapping

from app.core.config import get_settings
from app.core.logging import log_info, log_warning
from app.services import gitea

WEBHOOK_PATH = "/api/webhooks/gitea"
SIGNATURE_HEADER = "X-Gitea-Signature"
MAX_PAYLOAD_BYTES = 5 * 1024 * 1024
# Pushes that arrive close together (a multi-file upload, a merge) share one sync.
DEBOUNCE_SECONDS = 3.0

SCRIPTS = "scripts"
FILES = "files"

_pending: set[str] = set()
_runner: asyncio.Task[None] | None = None


def webhook_secret() -> str:
    key = str(get_settings().secret_key or "").encode("utf-8")
    return hmac.new(key, b"myportal-gitea-webhook", hashlib.sha256).hexdigest()


def webhook_url() -> str | None:
    """Where Gitea posts pushes: ``GITEA_WEBHOOK_URL`` (MyPortal as Gitea
    reaches it), else ``PORTAL_URL``; None when neither is set."""

    settings = get_settings()
    portal = settings.gitea_webhook_url or settings.portal_url
    if not portal:
        return None
    fingerprint = hashlib.sha256(webhook_secret().encode("ascii")).hexdigest()[:12]
    return str(portal).rstrip("/") + WEBHOOK_PATH + "?k=" + fingerprint


def signature_valid(body: bytes, signature: str | None) -> bool:
    if not signature:
        return False
    expected = hmac.new(webhook_secret().encode("ascii"), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature.strip().lower())


async def ensure_webhooks() -> int:
    """Register (or repair) the push webhooks. Returns how many changed."""

    url = webhook_url()
    if not url:
        log_info("Gitea webhooks not registered", reason="Set PORTAL_URL (or GITEA_WEBHOOK_URL) so Gitea can reach MyPortal.")
        return 0
    settings = await gitea.load_settings()
    secret = webhook_secret()
    changed = int(await gitea.ensure_push_hook(settings, url, secret, match=WEBHOOK_PATH))
    try:
        private = gitea.private_files_settings(settings)
        changed += int(await gitea.ensure_push_hook(private, url, secret, match=WEBHOOK_PATH))
    except gitea.GiteaError as exc:
        log_info("Private-Files webhook not registered", reason=str(exc))
    if changed:
        log_info("Gitea webhooks registered", changed=changed)
    return changed


def _same_repo(full_name: str, settings: gitea.GiteaSettings) -> bool:
    return full_name.casefold() == f"{settings.owner}/{settings.repo}".casefold()


def push_target(payload: Mapping[str, Any], settings: gitea.GiteaSettings) -> str | None:
    """Which list a push changes: :data:`SCRIPTS`, :data:`FILES` or None."""

    repository = payload.get("repository")
    if not isinstance(repository, Mapping):
        return None
    full_name = str(repository.get("full_name") or "")
    ref = str(payload.get("ref") or "")
    if _same_repo(full_name, settings):
        return SCRIPTS if ref == "refs/heads/" + settings.branch else None
    try:
        private = gitea.private_files_settings(settings)
    except gitea.GiteaError:
        return None
    if _same_repo(full_name, private):
        return FILES if ref == "refs/heads/" + private.branch else None
    return None


def parse_payload(body: bytes) -> Mapping[str, Any] | None:
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return payload if isinstance(payload, Mapping) else None


def request_sync(target: str) -> None:
    """Queue a background refresh; pushes close together share one run."""

    global _runner
    _pending.add(target)
    if _runner is None or _runner.done():
        _runner = asyncio.create_task(_run_pending())


async def _run_pending() -> None:
    from app.services import rmm_script_files
    from app.services import rmm_scripts

    await asyncio.sleep(DEBOUNCE_SECONDS)
    while _pending:
        targets = set(_pending)
        _pending.clear()
        try:
            if SCRIPTS in targets:
                # Also refreshes the Private-Files list.
                summary = await rmm_scripts.sync_from_gitea()
                log_info("Scripts refreshed after a Gitea push", **summary.to_dict())
            else:
                stored, _created, warning = await rmm_script_files.sync_file_list(await gitea.load_settings())
                log_info("Private-Files list refreshed after a Gitea push", files=stored, warning=warning or "")
        except asyncio.CancelledError:
            raise
        except gitea.GiteaError as exc:
            log_warning("Gitea push not applied", targets=sorted(targets), error=str(exc))
        except Exception as exc:  # pragma: no cover - logged; the next push or manual sync retries
            log_warning("Gitea push sync failed", targets=sorted(targets), error=str(exc))
