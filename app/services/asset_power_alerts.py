"""Power-on alerts: tell chosen people when a particular device comes online.

An alert is set up on the asset's page and stored by
:mod:`app.repositories.asset_power_alerts`. A device's tray agent check-in
starts a new power session when the device has been away
(:func:`app.repositories.asset_power.record_check_in`), which calls
:func:`device_returned`. That decides whether the absence was long enough,
claims the alert so only one worker sends it, and sends it in the background.

Coming online covers turning on, waking and reconnecting: a check-in cannot
tell them apart. Portal staff get the full message. Outside contacts and ntfy
topics, which may be public, are never told who is signed in, and outside
contacts are not sent the company or a portal link either.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
from html import escape
from typing import Any
from zoneinfo import ZoneInfo

from email_validator import EmailNotValidError, validate_email

from app.core.config import get_settings
from app.core.logging import log_error, log_info
from app.core.phone_utils import normalize_to_e164
from app.repositories import asset_power_alerts as repo
from app.repositories import assets as assets_repo
from app.repositories import companies as companies_repo
from app.repositories import company_memberships as memberships_repo
from app.repositories import notifications as notifications_repo
from app.repositories import staff as staff_repo
from app.repositories import user_companies as user_companies_repo
from app.repositories import users as users_repo
from app.repositories.asset_power import Return
from app.security.menu_permissions import membership_menu_can
from app.services import audit as audit_service
from app.services import email as email_service
from app.services import modules as modules_service
from app.services import sms as sms_service
from app.services.background import queue_background_task
from app.services.sms_gate import sending as sms_gate_sending

EVENT_TYPE = "assets.power_on"
MODES = {"off": "Off", "once": "Next time only", "always": "Every time"}
OFFLINE_CHOICES = {5: "5 minutes", 15: "15 minutes", 60: "1 hour", 240: "4 hours", 1440: "1 day", 10080: "7 days"}
DEFAULT_OFFLINE_MINUTES = 15
CHANNELS = ("in_app", "email", "sms", "ntfy")
CHANNEL_LABELS = {"in_app": "In-app", "email": "Email", "sms": "SMS", "ntfy": "ntfy"}
MAX_CONTACTS = 10
MAX_USERS = 25

# The stored signed-in person is from before the device went off until its
# agent reports again, which it does moments after starting.
USER_WAIT = timedelta(seconds=45)
_USER_POLL_SECONDS = 5


class AlertError(ValueError):
    """Something entered that cannot be saved; the message is for the user."""

    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field
        self.message = message


@dataclass(frozen=True)
class Messages:
    staff: str
    outside: str
    ntfy: str


@dataclass(frozen=True)
class _Person:
    email: str
    mobile: str
    user_id: int | None = None


# --------------------------------------------------------------------------- #
# Wording
# --------------------------------------------------------------------------- #


def time_away(away: timedelta) -> str:
    """``3 days`` style, in the largest whole unit."""
    minutes = max(1, int(away.total_seconds() // 60))
    for size, unit in ((24 * 60, "day"), (60, "hour"), (1, "minute")):
        if minutes >= size:
            count = minutes // size
            return f"{count} {unit}{'' if count == 1 else 's'}"
    return "1 minute"  # pragma: no cover - minutes is at least one


def build_messages(
    asset_name: str,
    company_name: str,
    *,
    seen: datetime,
    offline_since: datetime | None,
    signed_in: str,
    zone: tzinfo,
) -> Messages:
    local = seen.replace(tzinfo=timezone.utc).astimezone(zone)
    clock = f"{local.hour % 12 or 12}:{local.minute:02d} {'am' if local.hour < 12 else 'pm'}"
    full = f"{asset_name} ({company_name})" if company_name else asset_name
    away = f" after {time_away(seen - offline_since)} offline" if offline_since else ""
    ntfy = f"{full} came online at {clock}{away}."
    return Messages(
        staff=f"{ntfy} Signed in: {signed_in}." if signed_in else ntfy,
        outside=f"{asset_name} came online at {clock}.",
        ntfy=ntfy,
    )


def portal_zone() -> tzinfo:
    try:
        return ZoneInfo(str(get_settings().default_timezone or "UTC"))
    except Exception:  # noqa: BLE001 - an unknown zone name must not stop the alert
        return timezone.utc


def _link(asset_id: int) -> str:
    base = str(get_settings().portal_url or "").rstrip("/")
    return f"{base}/assets/{asset_id}" if base else ""


def _one_line(value: Any) -> str:
    return " ".join(str(value or "").split())


def person_name(record: Mapping[str, Any]) -> str:
    name = _one_line(f"{record.get('first_name') or ''} {record.get('last_name') or ''}")
    return name or str(record.get("email") or "").strip()


# --------------------------------------------------------------------------- #
# Channels and people
# --------------------------------------------------------------------------- #


async def channel_status() -> dict[str, dict[str, Any]]:
    """Each channel, whether it is set up, and what to do when it is not."""

    async def module(slug: str) -> Mapping[str, Any]:
        try:
            found = await modules_service.get_module(slug, redact=True)
        except Exception:  # noqa: BLE001 - counts as not set up
            return {}
        return found if found and found.get("enabled") else {}

    settings = get_settings()
    email = bool(settings.smtp_host) or bool(await module("m365-direct-delivery"))
    sms = sms_gate_sending.is_enabled() or bool(settings.sms_endpoint and settings.sms_auth)
    ntfy_module = await module("ntfy")
    ntfy = bool(str((ntfy_module.get("settings") or {}).get("topic") or "").strip())
    available = {"in_app": True, "email": email, "sms": sms, "ntfy": ntfy}
    reasons = {
        "email": "Outgoing email is not set up.",
        "sms": "SMS sending is not set up.",
        "ntfy": "Turn on the ntfy module and give it a topic." if not ntfy_module else "The ntfy module has no topic.",
    }
    return {
        key: {
            "label": CHANNEL_LABELS[key],
            "available": available[key],
            "reason": "" if available[key] else reasons.get(key, ""),
        }
        for key in CHANNELS
    }


async def _user_can_open(user: Mapping[str, Any] | None, company_id: int) -> bool:
    """Is the account active, and does it see the company's assets internally?"""
    if not user or not user.get("is_active"):
        return False
    if user.get("is_super_admin"):
        return True
    membership = await user_companies_repo.get_user_company(int(user["id"]), company_id)
    return bool(membership) and membership_menu_can(dict(user), membership, "menu.assets")


def _contact_ok(contact: Mapping[str, Any] | None, company_id: int) -> bool:
    return bool(
        contact
        and int(contact.get("company_id") or 0) == company_id
        and contact.get("enabled")
        and not contact.get("is_ex_staff")
    )


async def eligible_users(company_id: int) -> list[dict[str, Any]]:
    """Portal staff who can be chosen, by name: those who can open the asset."""
    assignments = {int(row["user_id"]): row for row in await user_companies_repo.list_assignments(company_id)}
    candidates = set(assignments)
    candidates.update(int(row["user_id"]) for row in await memberships_repo.list_company_memberships(company_id))
    candidates.update(
        int(row["id"])
        for row in await memberships_repo.list_users_with_permission(
            user_companies_repo.TECHNICIAN_SWITCH_ALL_PERMISSION
        )
    )
    found = []
    for user_id, user in (await users_repo.get_users_by_ids(candidates)).items():
        # Most people are answered by the list; only the rest need a lookup.
        listed = assignments.get(int(user_id))
        if listed is not None and user.get("is_active") and not user.get("is_super_admin"):
            allowed = membership_menu_can(dict(user), listed, "menu.assets")
        else:
            allowed = await _user_can_open(user, company_id)
        if allowed:
            found.append(_user_option(user))
    return sorted(found, key=lambda item: (item["name"].lower(), item["id"]))


def _user_option(user: Mapping[str, Any]) -> dict[str, Any]:
    return {"id": int(user["id"]), "name": person_name(user), "email": str(user.get("email") or ""),
            "mobile": str(user.get("mobile_phone") or "")}


async def eligible_contacts(company_id: int) -> list[dict[str, Any]]:
    """The company's current contacts who have an email address or mobile."""
    rows = await staff_repo.list_staff(
        company_id, enabled=True, exclude_ex_staff=True, exclude_package_staff=True
    )
    found = [_user_option(row) for row in rows if row.get("email") or row.get("mobile_phone")]
    return sorted(found, key=lambda item: (item["name"].lower(), item["id"]))


async def describe_recipients(rows: Iterable[Mapping[str, Any]], company_id: int) -> dict[str, Any]:
    """Saved recipients for display, and how many can no longer be told."""
    users, contacts, typed, gone = [], [], [], 0
    for row in rows:
        if row.get("user_id"):
            user = await users_repo.get_user_by_id(int(row["user_id"]))
            if await _user_can_open(user, company_id):
                users.append(_user_option(user))
            else:
                gone += 1
        elif row.get("staff_id"):
            contact = await staff_repo.get_staff_by_id(int(row["staff_id"]))
            if _contact_ok(contact, company_id):
                contacts.append(_user_option(contact))
            else:
                gone += 1
        else:
            typed.append({key: row.get(key) or "" for key in ("name", "email", "mobile")})
    return {"users": users, "contacts": contacts, "typed": typed, "gone": gone}


# --------------------------------------------------------------------------- #
# Checking what was entered
# --------------------------------------------------------------------------- #


def _ids(values: Any, field: str) -> list[int]:
    try:
        return list(dict.fromkeys(int(value) for value in values or [] if str(value).strip()))
    except (TypeError, ValueError) as exc:
        raise AlertError(field, "Choose people from the list.") from exc


def _typed_contact(raw: Mapping[str, Any]) -> dict[str, Any] | None:
    """A typed contact, tidied; ``None`` for a row left blank."""
    name, email, mobile = (_one_line(raw.get(key)) for key in ("name", "email", "mobile"))
    if not (name or email or mobile):
        return None
    who = name or email or mobile
    if not (email or mobile):
        raise AlertError("contacts", f"Enter an email address or mobile number for {who}.")
    if email:
        try:
            email = validate_email(email, check_deliverability=False).normalized
        except EmailNotValidError as exc:
            raise AlertError("contacts", f"Enter a valid email address for {who}.") from exc
    if mobile:
        number = normalize_to_e164(mobile)
        if not number:
            raise AlertError("contacts", f"Enter a valid mobile number for {who}.")
        mobile = number
    return {"name": name[:255] or None, "email": email or None, "mobile": mobile or None}


async def parse(payload: Mapping[str, Any], *, company_id: int) -> dict[str, Any]:
    """Validated settings ready for :func:`repo.save`. Raises :class:`AlertError`."""
    mode = str(payload.get("mode") or "off")
    if mode not in MODES:
        raise AlertError("mode", "Choose Off, Next time only or Every time.")
    try:
        minutes = int(payload.get("min_offline_minutes") or DEFAULT_OFFLINE_MINUTES)
    except (TypeError, ValueError):
        minutes = 0
    if minutes not in OFFLINE_CHOICES:
        raise AlertError("min_offline_minutes", "Choose how long the device must be offline from the list.")
    chosen = {str(value) for value in payload.get("channels") or []}
    if chosen - set(CHANNELS):
        raise AlertError("channels", "Choose channels from the list.")
    channels = [key for key in CHANNELS if key in chosen]

    user_ids = _ids(payload.get("user_ids"), "recipients")
    if len(user_ids) > MAX_USERS:
        raise AlertError("recipients", f"Choose up to {MAX_USERS} portal staff.")
    staff_ids = _ids(payload.get("staff_ids"), "recipients")
    typed = [contact for contact in map(_typed_contact, payload.get("contacts") or []) if contact]
    if len(staff_ids) + len(typed) > MAX_CONTACTS:
        raise AlertError("contacts", f"Add up to {MAX_CONTACTS} outside contacts.")

    people: list[_Person] = []
    for user_id in user_ids:
        user = await users_repo.get_user_by_id(user_id)
        if not await _user_can_open(user, company_id):
            raise AlertError("recipients", "Someone chosen can no longer open this asset. Choose again.")
        people.append(_Person(str(user.get("email") or ""), str(user.get("mobile_phone") or ""), user_id))
    for staff_id in staff_ids:
        contact = await staff_repo.get_staff_by_id(staff_id)
        if not _contact_ok(contact, company_id):
            raise AlertError("recipients", "A contact chosen is no longer with this company. Choose again.")
        people.append(_Person(str(contact.get("email") or ""), str(contact.get("mobile_phone") or "")))
    people.extend(_Person(contact["email"] or "", contact["mobile"] or "") for contact in typed)

    if mode != "off":
        if not channels:
            raise AlertError("channels", "Choose at least one way to send the alert.")
        status = await channel_status()
        working = [key for key in channels if status[key]["available"]]
        if not working:
            raise AlertError("channels", "None of the chosen channels are set up. Choose another.")
        reaches = {
            "in_app": any(person.user_id for person in people),
            "email": any(person.email for person in people),
            "sms": any(person.mobile for person in people),
            "ntfy": True,
        }
        if not any(reaches[key] for key in working):
            raise AlertError("recipients", "Nobody chosen can be reached on the chosen channels.")
        if (staff_ids or typed) and not {"email", "sms"} & set(channels):
            raise AlertError("channels", "Outside contacts are only told by email or SMS. Choose one, or remove them.")
    return {
        "mode": mode,
        "min_offline_minutes": minutes,
        "channels": channels,
        "recipients": [
            *({"user_id": user_id} for user_id in user_ids),
            *({"staff_id": staff_id} for staff_id in staff_ids),
            *typed,
        ],
    }


# --------------------------------------------------------------------------- #
# Alerting
# --------------------------------------------------------------------------- #


async def device_returned(asset_id: int, device_id: int, event: Return) -> None:
    """Send the asset's alert if it has one and the device was away long enough."""
    alert = await repo.get(asset_id)
    if not alert or alert["mode"] == "off":
        return
    minimum = int(alert["min_offline_minutes"])
    # After a restart a device can check in before the first scheduled tick, so
    # the new uptime period has to be on record before looking for an outage.
    await repo.record_tick(event.seen)
    since = await repo.offline_since(event.last_seen) if event.last_seen else None
    if since and event.seen - since < timedelta(minutes=minimum):
        return
    asset = await assets_repo.get_asset_by_id(asset_id)
    if not asset or asset.get("archived_at"):
        return
    if not await repo.claim(asset_id, seen=event.seen, min_offline_minutes=minimum):
        return
    queue_background_task(
        lambda: deliver(asset_id, device_id, seen=event.seen, offline_since=since),
        description="asset power-on alert",
        on_error=lambda exc: log_error("Power-on alert failed", asset_id=asset_id, error=str(exc)),
    )


async def _signed_in(device_id: int, seen: datetime) -> str:
    """Who is signed in now, once the device has said so; ``''`` if it does not."""
    deadline = asyncio.get_running_loop().time() + USER_WAIT.total_seconds()
    while True:
        user = await repo.reported_user(device_id, since=seen)
        if user is not None:
            return user
        if asyncio.get_running_loop().time() >= deadline:
            return ""
        await asyncio.sleep(_USER_POLL_SECONDS)


async def _people(asset_id: int, company_id: int) -> tuple[list[_Person], list[_Person]]:
    """Portal staff and outside contacts who should still be told."""
    staff: list[_Person] = []
    outside: list[_Person] = []
    for row in await repo.list_recipients(asset_id):
        if row.get("user_id"):
            user = await users_repo.get_user_by_id(int(row["user_id"]))
            if await _user_can_open(user, company_id):
                staff.append(_Person(
                    str(user.get("email") or "").strip(), str(user.get("mobile_phone") or "").strip(), int(user["id"])
                ))
        elif row.get("staff_id"):
            contact = await staff_repo.get_staff_by_id(int(row["staff_id"]))
            if _contact_ok(contact, company_id):
                outside.append(_Person(
                    str(contact.get("email") or "").strip(), str(contact.get("mobile_phone") or "").strip()
                ))
        else:
            outside.append(_Person(str(row.get("email") or ""), str(row.get("mobile") or "")))
    return staff, outside


async def _send_each(
    channel: str, targets: Iterable[tuple[str, str]], send: Callable[[str, str], Awaitable[bool]]
) -> dict[str, int]:
    """Send ``(address, message)`` pairs, once per address, and count how it went."""
    counts = {"sent": 0, "failed": 0, "missing": 0}
    done: set[str] = set()
    for address, message in targets:
        if not address:
            counts["missing"] += 1
            continue
        if address.lower() in done:
            continue
        done.add(address.lower())
        try:
            ok = await send(address, message)
        except Exception as exc:  # noqa: BLE001 - the others are still told
            log_error("Power-on alert could not be sent", channel=channel, error=type(exc).__name__)
            ok = False
        counts["sent" if ok else "failed"] += 1
    return counts


async def deliver(asset_id: int, device_id: int, *, seen: datetime, offline_since: datetime | None) -> None:
    alert = await repo.get(asset_id)
    asset = await assets_repo.get_asset_by_id(asset_id)
    if not alert or not asset:
        return
    company_id = int(asset["company_id"])
    company = await companies_repo.get_company_by_id(company_id) or {}
    messages = build_messages(
        _one_line(asset.get("name")) or f"Asset {asset_id}",
        _one_line(company.get("name")),
        seen=seen,
        offline_since=offline_since,
        signed_in=_one_line(await _signed_in(device_id, seen)),
        zone=portal_zone(),
    )
    link = _link(asset_id)
    staff, outside = await _people(asset_id, company_id)
    subject = messages.outside.rstrip(".")

    async def in_app(user_id: str, message: str) -> bool:
        await notifications_repo.create_notification(
            event_type=EVENT_TYPE, message=message, user_id=int(user_id),
            metadata={"asset_id": asset_id, "url": f"/assets/{asset_id}"},
        )
        return True

    async def email(address: str, message: str) -> bool:
        to_staff = message == messages.staff and any(person.email == address for person in staff)
        text, html = message, f"<p>{escape(message)}</p>"
        if to_staff and link:
            text = f"{message}\n\n{link}"
            html += f'<p><a href="{escape(link)}">Open the asset</a></p>'
        ok, _event = await email_service.send_email(
            subject=subject, recipients=[address], html_body=html, text_body=text
        )
        return bool(ok)

    async def sms(number: str, message: str) -> bool:
        return bool(await sms_service.send_sms(message=message, phone_numbers=[number]))

    async def ntfy(_topic: str, message: str) -> bool:
        result = await modules_service.trigger_module(
            "ntfy", {"title": "Device online", "message": message, "tags": "computer"}, background=False
        )
        return str((result or {}).get("status") or "") == "succeeded"

    def number(person: _Person) -> str:
        return normalize_to_e164(person.mobile) or person.mobile if person.mobile else ""

    staff_sms = f"{messages.staff} {link}".strip()
    # Staff come first, so someone also listed as a contact gets the full message.
    sending = {
        "in_app": ([(str(person.user_id), messages.staff) for person in staff], in_app),
        "email": ([(p.email, messages.staff) for p in staff] + [(p.email, messages.outside) for p in outside], email),
        "sms": ([(number(p), staff_sms) for p in staff] + [(number(p), messages.outside) for p in outside], sms),
        "ntfy": ([("topic", messages.ntfy)], ntfy),
    }
    results = {key: await _send_each(key, *sending[key]) for key in alert["channels"] if key in sending}
    total = sum(counts["sent"] for counts in results.values())
    await repo.finish(asset_id, seen=seen, result={"channels": results}, sent=total > 0)
    log_info("Power-on alert sent", asset_id=asset_id, sent=total)
    await audit_service.record(
        action="asset.power_on_alert.send", entity_type="asset", entity_id=asset_id,
        metadata={"company_id": company_id, "channels": results},
    )
