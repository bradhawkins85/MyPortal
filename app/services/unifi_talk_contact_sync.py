"""Keep Unifi Talk's contact directory in step with MyPortal staff.

MyPortal is the source of truth. Every enabled staff member with a phone
number becomes one Talk contact. Disabled staff lose their contact, unless a
technician linked it to them as ex-staff: then it stays, marked
"(Ex Staff)" after the surname. Re-enabling them clears that, and an enabled
staff member sharing the contact's number takes it over. The link (Talk uuid and id) is stored in
``unifi_talk_contact_links``; only linked contacts are ever updated or
deleted, so contacts made directly in Talk are left alone unless they match a
staff member's number or email, in which case they are linked rather than
duplicated.

Each contact also shows its company's icon. Talk keeps a separate copy, under a
name of its own, for every contact; the link remembers that name so a picture
someone set by hand in Talk (any other name) is never replaced or removed.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import Any

from loguru import logger

from app.core.database import db
from app.core.phone_utils import normalize_to_e164
from app.repositories import staff_phone_numbers as staff_phone_numbers_repo
from app.repositories import unifi_talk_contact_links as links_repo
from app.services import company_logo_files, unifi_talk_api

MODULE_SLUG = "unifi-talk"
_MATCH_DIGITS = 9
EX_STAFF_SUFFIX = "(Ex Staff)"

_sync_lock = asyncio.Lock()
_DB_LOCK_NAME = "unifi_talk_contact_sync"
_DB_LOCK_WAIT_SECONDS = 120


class _RunState:
    """Whether a run was requested while another was in progress in this worker."""

    rerun_requested = False


def is_ex_staff(staff: Mapping[str, Any]) -> bool:
    """A disabled staff record; rows without ``enabled`` count as enabled."""
    return "enabled" in staff and not staff["enabled"]


def _last_name(staff: Mapping[str, Any]) -> str:
    last = str(staff.get("last_name") or "").strip()
    if not is_ex_staff(staff) or last.casefold().endswith(EX_STAFF_SUFFIX.casefold()):
        return last
    return f"{last} {EX_STAFF_SUFFIX}".strip()


def talk_label(label: Any) -> str:
    """The Talk number label for a MyPortal phone number label."""
    text = str(label or "").casefold()
    if "mobile" in text or "cell" in text:
        return "mobile"
    if "home" in text:
        return "home"
    return "work"


def build_contact(staff: Mapping[str, Any]) -> dict[str, Any] | None:
    """The Talk contact for a staff member, or ``None`` when they have no number.

    The primary number (``mobile_phone``) comes first, then the staff
    member's other labelled numbers (``phone_numbers``, when loaded), then
    the landline. Ex-staff are marked with "(Ex Staff)" after their surname.
    """
    labelled = [
        (str(row.get("phone") or ""), talk_label(row.get("label")))
        for row in staff.get("phone_numbers") or []
        if isinstance(row, Mapping)
    ]
    primary = str(staff.get("mobile_phone") or "")
    primary_label = next(
        (label for phone, label in labelled if staff_phone_numbers_repo.same_number(phone, primary)),
        "mobile",
    )
    candidates = [(primary, primary_label), *labelled, (str(staff.get("landline_phone") or ""), "work")]
    numbers: list[dict[str, str]] = []
    seen: set[str] = set()
    for phone, label in candidates:
        did = normalize_to_e164(phone)
        if did and did not in seen:
            seen.add(did)
            numbers.append({"did": did, "label": label})
    if not numbers:
        return None
    return {
        "first_name": str(staff.get("first_name") or "").strip(),
        "last_name": _last_name(staff),
        "email": str(staff.get("email") or "").strip(),
        "organization": str(staff.get("company_name") or "").strip(),
        "title": str(staff.get("job_title") or "").strip(),
        "contactLists": [],
        "numbers": numbers,
    }


def contact_hash(contact: Mapping[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(contact, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _digits(value: Any) -> str:
    return "".join(ch for ch in str(value or "") if ch.isdigit())


def _talk_numbers(talk_contact: Mapping[str, Any]) -> set[str]:
    numbers = talk_contact.get("phone_numbers") or talk_contact.get("numbers") or []
    return {
        _digits(item.get("did"))[-_MATCH_DIGITS:]
        for item in numbers
        if isinstance(item, Mapping) and len(_digits(item.get("did"))) >= _MATCH_DIGITS
    }


def _find_match(
    contact: Mapping[str, Any], candidates: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """An unlinked Talk contact sharing a phone number, or failing that the email."""
    wanted = {_digits(n["did"])[-_MATCH_DIGITS:] for n in contact["numbers"]}
    for candidate in candidates:
        if wanted & _talk_numbers(candidate):
            return candidate
    email = contact["email"].casefold()
    if email:
        for candidate in candidates:
            if str(candidate.get("email") or "").strip().casefold() == email:
                return candidate
    return None


def _staff_label(staff: Mapping[str, Any]) -> str:
    name = f"{staff.get('first_name') or ''} {staff.get('last_name') or ''}".strip()
    company = staff.get("company_name")
    return f"{name} ({company})" if company else name


def picture_change(
    staff: Mapping[str, Any], link: Mapping[str, Any] | None, talk_contact: Mapping[str, Any]
) -> str | None:
    """``"send"`` the company icon, ``"remove"`` the one sent before, or ``None``.

    ``link`` is the link the Talk contact has now, whoever it belongs to.
    """
    icon = staff.get("company_icon_hash")
    current = talk_contact.get("avatar_filename")
    sent = (link or {}).get("avatar_hash")
    known_name = (link or {}).get("avatar_filename")
    if not current:
        return "send" if icon else None
    if not sent or (known_name and known_name != current):
        return None  # set by hand in Talk
    if not icon:
        return "remove"
    return None if sent == icon else "send"


def plan_sync(
    staff_rows: list[dict[str, Any]],
    links: list[dict[str, Any]],
    talk_contacts: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Work out what to do in Talk. Pure: no I/O, so it doubles as the preview."""

    by_uuid = {str(c.get("uuid")): c for c in talk_contacts if c.get("uuid")}
    link_by_staff = {int(link["staff_id"]): link for link in links}
    link_by_uuid = {str(link["talk_uuid"]): link for link in links}
    claimed = {
        str(link["talk_uuid"]) for link in links if str(link["talk_uuid"]) in by_uuid
    }
    actions: list[dict[str, Any]] = []
    desired_staff: set[int] = set()

    # Contacts kept for ex-staff can be taken over by enabled staff who share
    # their number, so enabled staff are planned first.
    ex_staff_ids = {int(staff["id"]) for staff in staff_rows if is_ex_staff(staff)}
    kept_for_ex_staff = {
        str(link["talk_uuid"]) for link in links
        if link.get("keep_as_ex_staff") and int(link["staff_id"]) in ex_staff_ids
    }
    claimed -= kept_for_ex_staff
    taken_over: set[str] = set()

    for staff in sorted(staff_rows, key=is_ex_staff):
        staff_id = int(staff["id"])
        link = link_by_staff.get(staff_id)
        talk_contact = by_uuid.get(str(link["talk_uuid"])) if link else None
        if is_ex_staff(staff) and talk_contact is not None and str(link["talk_uuid"]) in taken_over:
            # An enabled staff member now has this contact; just drop the link.
            desired_staff.add(staff_id)
            actions.append({
                "staff_id": staff_id, "staff": _staff_label(staff),
                "action": "unlink", "talk_uuid": str(link["talk_uuid"]),
            })
            continue
        if is_ex_staff(staff):
            # Ex-staff are only kept, never created or matched, and only when
            # a technician linked them as ex-staff; otherwise they are removed.
            if not (link and link.get("keep_as_ex_staff")):
                continue
            desired_staff.add(staff_id)
            if talk_contact is None:
                actions.append({
                    "staff_id": staff_id, "staff": _staff_label(staff),
                    "action": "unlink", "talk_uuid": str(link["talk_uuid"]),
                })
                continue
        contact = build_contact(staff)
        if contact is None:
            continue
        desired_staff.add(staff_id)
        digest = contact_hash(contact)
        base = {
            "staff_id": staff_id, "staff": _staff_label(staff), "contact": contact, "hash": digest,
            "details": True, "company_id": staff.get("company_id"),
            "icon_hash": staff.get("company_icon_hash"), "icon_name": staff.get("company_icon_name"),
        }
        if talk_contact is not None:
            details = link.get("content_hash") != digest
            picture = picture_change(staff, link, talk_contact)
            if details or picture:
                actions.append({
                    **base, "action": "update", "talk": talk_contact, "details": details, "picture": picture,
                })
            continue
        candidates = [c for uuid, c in by_uuid.items() if uuid not in claimed]
        match = _find_match(contact, candidates)
        if match is not None:
            claimed.add(str(match["uuid"]))
            if str(match["uuid"]) in kept_for_ex_staff:
                taken_over.add(str(match["uuid"]))
            picture = picture_change(staff, link_by_uuid.get(str(match["uuid"])), match)
            actions.append({**base, "action": "link", "talk": match, "picture": picture})
        else:
            actions.append({**base, "action": "create", "picture": picture_change(staff, None, {})})

    for staff_id, link in link_by_staff.items():
        if staff_id in desired_staff:
            continue
        uuid = str(link["talk_uuid"])
        actions.append({
            "staff_id": staff_id,
            "staff": f"Staff #{staff_id}",
            "action": "delete" if uuid in by_uuid else "unlink",
            "talk_uuid": uuid,
        })
    return actions


def _summarise(actions: list[dict[str, Any]], *, dry_run: bool) -> dict[str, Any]:
    counts = {name: 0 for name in ("create", "update", "link", "delete", "unlink")}
    for item in actions:
        counts[item["action"]] += 1
    return {
        "dry_run": dry_run,
        "counts": counts,
        "actions": [
            {key: item[key] for key in ("action", "staff_id", "staff") if key in item}
            | ({"picture": item["picture"]} if item.get("picture") else {})
            | ({"error": item["error"]} if item.get("error") else {})
            for item in actions
        ],
        "errors": sum(1 for item in actions if item.get("error")),
    }


async def _find_created(
    session: unifi_talk_api.TalkSession,
    contact: Mapping[str, Any],
    known_uuids: set[str],
) -> dict[str, Any] | None:
    """Locate a just-created contact when the create response did not echo it."""
    fresh = [
        c for c in await session.list_contacts()
        if c.get("uuid") and str(c["uuid"]) not in known_uuids
        and c.get("first_name") == contact["first_name"]
        and c.get("last_name") == contact["last_name"]
    ]
    return _find_match(contact, fresh) or (fresh[0] if len(fresh) == 1 else None)


async def _change_picture(
    session: unifi_talk_api.TalkSession, item: dict[str, Any], talk_id: int, icons: dict[str, bytes]
) -> None:
    """Send or remove a contact's company icon. Talk has no request for the
    picture alone, so the contact's details go with it."""
    picture: bytes | None = None
    if item["picture"] == "send":
        icon_hash = str(item["icon_hash"])
        if icon_hash not in icons:
            icons[icon_hash] = await company_logo_files.talk_picture(int(item["company_id"]), str(item["icon_name"]))
        picture = icons[icon_hash]
    await session.update_contact(
        talk_id, item["contact"], picture=picture,
        avatar_filename=item["picture_before"] if picture is not None else None,
    )


async def _confirm_pictures(session: unifi_talk_api.TalkSession, items: list[dict[str, Any]]) -> None:
    """Read back the names Talk gave the pictures just changed, and record them."""
    if not items:
        return
    names: dict[str, Any] | None = None
    try:
        names = {str(c.get("uuid")): c.get("avatar_filename") for c in await session.list_contacts()}
    except unifi_talk_api.UnifiTalkAPIError as exc:
        logger.warning("Unifi Talk contact pictures could not be read back", error=str(exc))
    for item in items:
        sent = item["picture"] == "send"
        if names is None:
            if sent and not item.get("error"):
                await links_repo.set_avatar(item["staff_id"], icon_hash=item["icon_hash"], filename=None)
            continue
        name = names.get(item["picture_uuid"])
        if item.get("error"):
            # It may have arrived although the console's answer did not.
            if sent and name and name != item["picture_before"]:
                await links_repo.set_avatar(item["staff_id"], icon_hash=item["icon_hash"], filename=name)
        elif sent and name:
            await links_repo.set_avatar(item["staff_id"], icon_hash=item["icon_hash"], filename=name)
        elif not sent and not name:
            await links_repo.set_avatar(item["staff_id"], icon_hash=None, filename=None)
        else:
            item["error"] = f"Talk did not {'keep' if sent else 'remove'} the company icon"
            await links_repo.set_link_error(item["staff_id"], item["error"])


async def _apply(
    session: unifi_talk_api.TalkSession,
    actions: list[dict[str, Any]],
    known_uuids: set[str],
) -> None:
    icons: dict[str, bytes] = {}
    pictures: list[dict[str, Any]] = []
    for item in actions:
        action = item["action"]
        if action not in {"create", "update", "link"}:
            continue
        try:
            if action == "create":
                created = await session.create_contact(item["contact"])
                if not created:
                    created = await _find_created(session, item["contact"], known_uuids)
                if not created:
                    raise unifi_talk_api.UnifiTalkAPIError(
                        "Talk created the contact but its uuid could not be found"
                    )
                talk_id, talk_uuid = created.get("id"), str(created["uuid"])
                known_uuids.add(talk_uuid)
            else:
                talk = item["talk"]
                talk_id, talk_uuid = talk.get("id"), str(talk["uuid"])
                if item["details"]:
                    await session.update_contact(
                        int(talk_id), item["contact"], avatar_filename=talk.get("avatar_filename")
                    )
            if item["details"]:
                await links_repo.save_link(
                    staff_id=item["staff_id"],
                    talk_id=int(talk_id) if talk_id is not None else None,
                    talk_uuid=talk_uuid,
                    content_hash=item["hash"],
                )
        except Exception as exc:  # one bad contact must not stop the rest
            item["error"] = str(exc)
            logger.warning(
                "Unifi Talk contact sync failed for staff",
                staff_id=item["staff_id"], action=action, error=str(exc),
            )
            if action != "create":
                await links_repo.set_link_error(item["staff_id"], str(exc))
            continue
        if not item.get("picture") or talk_id is None:
            continue
        item["picture_uuid"] = talk_uuid
        item["picture_before"] = (item.get("talk") or {}).get("avatar_filename")
        pictures.append(item)
        try:
            await _change_picture(session, item, int(talk_id), icons)
        except Exception as exc:  # the details above are saved either way
            item["error"] = f"Company icon: {exc}"
            logger.warning(
                "Unifi Talk contact picture failed", staff_id=item["staff_id"], error=str(exc)
            )
            await links_repo.set_link_error(item["staff_id"], item["error"])
    await _confirm_pictures(session, pictures)

    removals = [item for item in actions if item["action"] in {"delete", "unlink"}]
    uuids = [item["talk_uuid"] for item in removals if item["action"] == "delete"]
    try:
        await session.delete_contacts(uuids)
    except Exception as exc:
        for item in removals:
            if item["action"] == "delete":
                item["error"] = str(exc)
        logger.warning("Unifi Talk contact delete failed", count=len(uuids), error=str(exc))
        removals = [item for item in removals if item["action"] == "unlink"]
    await links_repo.delete_links([item["staff_id"] for item in removals])


async def _record_unconfirmed_pictures(
    links: list[dict[str, Any]], talk_contacts: list[dict[str, Any]]
) -> None:
    """Record the names of icons sent by a run that could not read Talk afterwards."""
    names = {str(c.get("uuid")): c.get("avatar_filename") for c in talk_contacts}
    for link in links:
        name = names.get(str(link["talk_uuid"]))
        if link.get("avatar_hash") and not link.get("avatar_filename") and name:
            await links_repo.set_avatar(int(link["staff_id"]), icon_hash=link["avatar_hash"], filename=name)


async def sync_contacts(
    settings: Mapping[str, Any],
    *,
    dry_run: bool = False,
    transport: Any = None,
) -> dict[str, Any]:
    """Bring Talk's contacts in line with enabled staff and kept ex-staff; ``dry_run`` only plans."""

    if not dry_run:
        await links_repo.clear_ex_staff_flags_of_enabled_staff()
    staff_rows = await links_repo.list_syncable_staff()
    phone_numbers = await staff_phone_numbers_repo.list_grouped_by_staff()
    for staff in staff_rows:
        staff["phone_numbers"] = phone_numbers.get(int(staff["id"]), [])
    links = await links_repo.list_links()
    async with unifi_talk_api.open_session(settings, transport=transport) as session:
        talk_contacts = await session.list_contacts()
        actions = plan_sync(staff_rows, links, talk_contacts)
        if not dry_run:
            known = {str(c["uuid"]) for c in talk_contacts if c.get("uuid")}
            await _record_unconfirmed_pictures(links, talk_contacts)
            await _apply(session, actions, known)
    summary = _summarise(actions, dry_run=dry_run)
    logger.info(
        "Unifi Talk contact sync finished", dry_run=dry_run,
        errors=summary["errors"], **summary["counts"],
    )
    return summary


async def run_sync(*, dry_run: bool = False, automatic: bool = True) -> dict[str, Any]:
    """Sync using the module's settings.

    Automatic runs (after staff changes and on schedule) only happen when the
    module and its ``contact_sync_enabled`` setting are both on; a manual run
    from the Modules page only needs the module enabled. Runs are serialised:
    one requested while another is running in this worker makes that run go
    again once finished, and a run waits for one in another worker, so changes
    made mid-run are not missed.
    """
    from app.services import modules as modules_service

    module = await modules_service.get_module(MODULE_SLUG, redact=False)
    settings = (module or {}).get("settings") or {}
    if not module or not module.get("enabled"):
        return {"status": "skipped", "reason": "The Unifi Talk module is disabled"}
    if automatic and not settings.get("contact_sync_enabled"):
        return {"status": "skipped", "reason": "Unifi Talk contact sync is turned off"}
    if dry_run:
        return {"status": "ok", **await sync_contacts(settings, dry_run=True)}
    if _sync_lock.locked():
        _RunState.rerun_requested = True
        return {"status": "queued", "reason": "A contact sync is already running"}
    async with _sync_lock:
        while True:
            _RunState.rerun_requested = False
            # Web workers are separate processes; the database lock stops two
            # of them syncing at once and creating the same contact twice.
            async with db.acquire_lock(_DB_LOCK_NAME, timeout=_DB_LOCK_WAIT_SECONDS) as acquired:
                if not acquired:
                    return {"status": "busy", "reason": "Another worker is syncing contacts"}
                summary = await sync_contacts(settings)
            if not _RunState.rerun_requested:
                return {"status": "ok", **summary}


class ContactSyncBusy(Exception):
    """A contact sync is running and did not finish in time."""


@asynccontextmanager
async def paused(*, wait_seconds: int = 20) -> AsyncIterator[None]:
    """Hold off syncs (in every worker) while links are being written.

    Used when a technician links or adds a Talk contact: the staff change
    queues a sync, which must not run until the new link is saved, or it could
    create a second Talk contact for the same person.
    """
    async with _sync_lock:
        async with db.acquire_lock(_DB_LOCK_NAME, timeout=wait_seconds) as acquired:
            if not acquired:
                raise ContactSyncBusy("A contact sync is running; try again in a moment.")
            yield


_pending_tasks: set[asyncio.Task[Any]] = set()


def request_sync(*, automatic: bool = True) -> None:
    """Run a sync in the background (e.g. after a staff change); never raises."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return

    async def _run() -> None:
        try:
            # Runs even with automatic sync off, so re-enabled staff stop
            # being kept as ex-staff straight away.
            await links_repo.clear_ex_staff_flags_of_enabled_staff()
        except Exception as exc:
            logger.warning("Unifi Talk ex-staff flags could not be cleared", error=str(exc))
        try:
            await run_sync(automatic=automatic)
        except Exception as exc:
            logger.warning("Unifi Talk contact sync failed", error=str(exc))

    task = loop.create_task(_run())
    _pending_tasks.add(task)
    task.add_done_callback(_pending_tasks.discard)
