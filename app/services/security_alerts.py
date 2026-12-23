"""Tell super admins about events that can mean an account or key was taken over.

Each alert is an ordinary notification event, so every super admin chooses
under *Notifications > Configure* whether it reaches them in the portal, by email or
both. Alerts are sent in the background and never fail the request they are
about.
"""

from __future__ import annotations

import hashlib
import time
from collections import OrderedDict
from collections.abc import Mapping
from typing import Any

from fastapi import Request

from app.core.config import get_settings
from app.core.logging import log_error, log_warning
from app.repositories import auth as auth_repo
from app.repositories import rmm as rmm_repo
from app.repositories import users as user_repo
from app.security.client_ip import get_client_ip
from app.services import audit as audit_service
from app.services import notifications
from app.services.background import queue_background_task

SUPER_ADMIN_ADDED = "security.super_admin_added"
IMPERSONATION_STARTED = "security.impersonation_started"
API_KEY_CREATED = "security.api_key_created"
ACCESS_REFUSED = "security.access_refused"
RMM_VOLUME = "security.rmm_volume"

# Refusals for this many different records within the window are an alert. One
# stale link, or a page polling for one deleted record, never gets there.
REFUSAL_THRESHOLD = 10
REFUSAL_WINDOW_SECONDS = 600
REPEAT_SECONDS = 3600
_MAX_TRACKED = 2000

# Who was refused -> address digest -> when. Kept per worker process.
_refusals: OrderedDict[str, dict[str, float]] = OrderedDict()


def _name(user: Mapping[str, Any] | None, user_id: int | None) -> str:
    if not user:
        return f"User {user_id}" if user_id is not None else "Someone"
    name = " ".join(str(part).strip() for part in (user.get("first_name"), user.get("last_name")) if part)
    email = str(user.get("email") or "")
    return f"{name} ({email})" if name else email


async def _person(user_id: int | None) -> str:
    return _name(await user_repo.get_user_by_id(user_id) if user_id is not None else None, user_id)


async def _send(event_type: str, message: str, metadata: dict[str, Any]) -> None:
    for admin_id in await user_repo.list_active_super_admin_ids():
        try:
            await notifications.emit_notification(
                event_type=event_type, message=message, user_id=admin_id, metadata=metadata
            )
        except Exception as exc:  # noqa: BLE001 - the others are still told
            log_error("Failed to send a security alert", event_type=event_type, user_id=admin_id, error=str(exc))


def _queue(factory, description: str) -> None:
    try:
        queue_background_task(
            factory,
            description=description,
            on_error=lambda exc: log_error("Security alert failed", alert=description, error=str(exc)),
        )
    except Exception as exc:  # noqa: BLE001 - an alert never fails the action it is about
        log_error("Failed to queue a security alert", alert=description, error=str(exc))


def super_admin_added(*, actor_id: int, user_id: int) -> None:
    async def send() -> None:
        await _send(
            SUPER_ADMIN_ADDED,
            f"{await _person(actor_id)} made {await _person(user_id)} a super admin. "
            "Super admins can open and change every company.",
            {"actor_id": actor_id, "user_id": user_id, "url": "/admin/audit-logs"},
        )

    _queue(send, SUPER_ADMIN_ADDED)


def impersonation_started(*, actor_id: int, user_id: int) -> None:
    async def send() -> None:
        await _send(
            IMPERSONATION_STARTED,
            f"{await _person(actor_id)} is now signed in as {await _person(user_id)}.",
            {"actor_id": actor_id, "user_id": user_id, "url": "/admin/audit-logs"},
        )

    _queue(send, IMPERSONATION_STARTED)


def api_key_created(*, actor_id: int | None, key: Mapping[str, Any], replaced: bool = False) -> None:
    key_id = int(key["id"])
    name = str(key.get("description") or "").strip() or f"number {key_id}"
    companies = len(key.get("allowed_company_ids") or [])
    reach = f"{companies} {'company' if companies == 1 else 'companies'}" if companies else "every company"

    async def send() -> None:
        verb = "replaced" if replaced else "created"
        await _send(
            API_KEY_CREATED,
            f"{await _person(actor_id)} {verb} the API key “{name}”. It can reach {reach}.",
            {"actor_id": actor_id, "api_key_id": key_id, "url": "/admin/api-keys"},
        )

    _queue(send, API_KEY_CREATED)


# --------------------------------------------------------------------------- #
# Repeated refusals
# --------------------------------------------------------------------------- #


def _requester(request: Request) -> tuple[str, int] | None:
    session = getattr(request.state, "session", None)
    if session is not None:
        return "user", int(getattr(session, "impersonator_user_id", None) or session.user_id)
    api_key_id = getattr(request.state, "api_key_id", None)
    return ("api_key", int(api_key_id)) if api_key_id is not None else None


def _record_refusal(who: str, what: str) -> bool:
    """Note one refusal and return whether *who* has just reached the threshold."""
    now = time.monotonic()
    seen = _refusals.setdefault(who, {})
    _refusals.move_to_end(who)
    while len(_refusals) > _MAX_TRACKED:
        _refusals.popitem(last=False)
    for address in [key for key, at in seen.items() if now - at > REFUSAL_WINDOW_SECONDS]:
        del seen[address]
    if len(seen) >= REFUSAL_THRESHOLD or what in seen:
        return False
    seen[what] = now
    return len(seen) == REFUSAL_THRESHOLD


def note_refusal(request: Request, status_code: int, *, company_id: int | None = None) -> None:
    """Count a refused or missing record, and alert when someone tries many.

    Another company's record is refused as "not found" in most places, so both
    answers count. Someone working through other companies' record numbers is
    refused many different ones in a short time.
    """
    try:
        if status_code not in (403, 404):
            return
        numbers = [str(value) for value in request.path_params.values() if str(value).isdigit()]
        if company_id is not None:
            numbers.append(f"company {company_id}")
        requester = _requester(request) if numbers else None
        if requester is None:
            return
        kind, identifier = requester
        what = hashlib.sha256(f"{request.url.path}|{'|'.join(numbers)}".encode()).hexdigest()
        if not _record_refusal(f"{kind}:{identifier}", what):
            return
        label = getattr(request.state, "api_key_label", None)
        path = request.url.path
        client = get_client_ip(request, default=None)
    except Exception as exc:  # noqa: BLE001 - counting must never change the answer
        log_error("Failed to count a refused request", error=str(exc))
        return
    _queue(lambda: _alert_refusals(kind, identifier, label, path, client), ACCESS_REFUSED)


async def _alert_refusals(kind: str, identifier: int, label: str | None, path: str, client: str | None) -> None:
    if kind == "user":
        user = await user_repo.get_user_by_id(identifier)
        if user and user.get("is_super_admin"):
            return  # Nothing is refused to them: these records do not exist.
        who = _name(user, identifier)
    else:
        who = f"API key {label or identifier}"
    if not await _first_this_hour(f"{ACCESS_REFUSED}:{kind}:{identifier}"):
        return
    log_warning("Many different records refused", requester=f"{kind}:{identifier}", last_path=path)
    await audit_service.record(
        action=ACCESS_REFUSED,
        user_id=identifier if kind == "user" else None,
        entity_type=kind,
        entity_id=identifier,
        metadata={"records": REFUSAL_THRESHOLD, "last_path": path, "ip_address": client},
    )
    await _send(
        ACCESS_REFUSED,
        f"{who} was refused {REFUSAL_THRESHOLD} different records within "
        f"{REFUSAL_WINDOW_SECONDS // 60} minutes. They may be trying to open another company's data.",
        {"requester": f"{kind}:{identifier}", "last_path": path, "url": "/admin/audit-logs"},
    )


async def _first_this_hour(identifier: str) -> bool:
    """Whether no worker has sent this alert within the last hour."""
    return await auth_repo.register_login_attempt(
        f"alert:{identifier}", window_seconds=REPEAT_SECONDS, max_attempts=1
    )


# --------------------------------------------------------------------------- #
# RMM volume
# --------------------------------------------------------------------------- #


async def rmm_volume_tick() -> None:
    """Alert when one person has run scripts on unusually many devices this hour."""
    threshold = int(get_settings().rmm_volume_alert_devices or 0)
    if threshold <= 0:
        return
    for row in await rmm_repo.busiest_requesters(window_seconds=REPEAT_SECONDS, min_devices=threshold):
        user_id = int(row["user_id"])
        if not await _first_this_hour(f"{RMM_VOLUME}:{user_id}"):
            continue
        devices, companies = int(row["devices"]), int(row["companies"])
        where = f"{companies} {'company' if companies == 1 else 'companies'}"
        message = (
            f"{await _person(user_id)} ran scripts or commands on {devices} devices in {where} within the "
            "last hour. If you weren't expecting this, turn off their account and check the RMM run history."
        )
        metadata = {"user_id": user_id, "devices": devices, "runs": int(row["runs"]), "url": "/rmm/scripts"}
        _queue(lambda message=message, metadata=metadata: _send(RMM_VOLUME, message, metadata), RMM_VOLUME)
