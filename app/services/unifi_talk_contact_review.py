"""Review Unifi Talk contacts that are not linked to any MyPortal staff member.

Technicians can link such a contact to an existing staff member (blank staff
fields are filled from Talk and Talk's numbers are added to the staff member's
phone numbers, then MyPortal stays the source of truth), add it
to MyPortal as a new staff member, or remove it from Talk. When asked to, they
can also link it to ex-staff (disabled staff), which keeps the contact in Talk
marked "(Ex Staff)".
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

from app.core.phone_utils import normalize_to_e164
from app.repositories import companies as companies_repo
from app.repositories import company_phone_numbers as company_phone_numbers_repo
from app.repositories import staff as staff_repo
from app.repositories import staff_phone_numbers as staff_phone_numbers_repo
from app.repositories import unifi_talk_contact_links as links_repo
from app.services import audit as audit_service
from app.services import unifi_talk_api, unifi_talk_contact_sync
from app.services.staff_onboarding_workflows import STATE_COMPLETED

_MATCH_DIGITS = 9


class ContactReviewError(Exception):
    """A review action that cannot go ahead, with a message for the user."""


def _digits(value: Any) -> str:
    return "".join(ch for ch in str(value or "") if ch.isdigit())


def _numbers(contact: Mapping[str, Any]) -> list[dict[str, str]]:
    raw = contact.get("phone_numbers") or contact.get("numbers") or []
    return [
        {"did": str(item.get("did") or ""), "label": str(item.get("label") or "")}
        for item in raw
        if isinstance(item, Mapping) and item.get("did")
    ]


def contact_view(contact: Mapping[str, Any]) -> dict[str, Any]:
    """A Talk contact as the page shows it, with mobile and landline picked out."""
    numbers = _numbers(contact)
    mobile = next((n["did"] for n in numbers if n["label"].lower() == "mobile"), "")
    landline = next((n["did"] for n in numbers if n["did"] != mobile), "")
    first = str(contact.get("first_name") or "").strip()
    last = str(contact.get("last_name") or "").strip()
    return {
        "uuid": str(contact.get("uuid") or ""),
        "id": contact.get("id"),
        "first_name": first,
        "last_name": last,
        "name": f"{first} {last}".strip() or "(no name)",
        "email": str(contact.get("email") or "").strip(),
        "organization": str(contact.get("organization") or "").strip(),
        "title": str(contact.get("title") or "").strip(),
        "numbers": numbers,
        "mobile": mobile,
        "landline": landline,
        "updated_at": contact.get("updated_at"),
    }


def _suggest_staff(
    view: Mapping[str, Any], staff: list[dict[str, Any]], *, include_ex_staff: bool = False
) -> dict[str, Any] | None:
    """Staff sharing a number (preferred) or the email, enabled then unlinked first.

    Ex-staff are only suggested when ``include_ex_staff`` is set.
    """
    if not include_ex_staff:
        staff = [p for p in staff if not unifi_talk_contact_sync.is_ex_staff(p)]
    wanted = {_digits(n["did"])[-_MATCH_DIGITS:] for n in view["numbers"] if len(_digits(n["did"])) >= _MATCH_DIGITS}
    email = view["email"].casefold()

    def matches(person: Mapping[str, Any]) -> int:
        held = {
            _digits(person.get(column))[-_MATCH_DIGITS:]
            for column in ("mobile_phone", "landline_phone")
            if len(_digits(person.get(column))) >= _MATCH_DIGITS
        }
        if wanted & held:
            return 2
        if email and str(person.get("email") or "").strip().casefold() == email:
            return 1
        return 0

    ranked = sorted(
        (
            (matches(p), not unifi_talk_contact_sync.is_ex_staff(p), not p.get("talk_uuid"), p)
            for p in staff
        ),
        key=lambda item: item[:3],
        reverse=True,
    )
    return ranked[0][3] if ranked and ranked[0][0] else None


def _phone_key(value: Any) -> str:
    digits = _digits(value)
    return digits[-_MATCH_DIGITS:] if len(digits) >= _MATCH_DIGITS else ""


async def _companies_for_matching() -> list[dict[str, Any]]:
    """Active companies, each with the match keys of its primary and additional phones."""
    companies = await companies_repo.list_companies()
    extra: dict[int, set[str]] = {}
    for row in await company_phone_numbers_repo.list_all():
        key = _phone_key(row.get("phone"))
        if key and row.get("company_id") is not None:
            extra.setdefault(int(row["company_id"]), set()).add(key)
    for company in companies:
        keys = set(extra.get(int(company["id"]), set())) if company.get("id") is not None else set()
        primary = _phone_key(company.get("phone"))
        if primary:
            keys.add(primary)
        company["phone_keys"] = keys
    return companies


def _is_company_line(view: Mapping[str, Any], companies: list[dict[str, Any]]) -> bool:
    """Every number the contact has is already a company's primary or additional phone."""
    keys = {_phone_key(n["did"]) for n in view["numbers"]}
    if not keys or "" in keys:
        return False
    held = set().union(*(c.get("phone_keys", set()) for c in companies)) if companies else set()
    return keys <= held


def _suggest_company(
    view: Mapping[str, Any], companies: list[dict[str, Any]]
) -> tuple[dict[str, Any] | None, str]:
    """The company sharing a phone number (primary or additional), else named by Organization."""
    wanted = {key for key in (_phone_key(n["did"]) for n in view["numbers"]) if key}
    if wanted:
        by_phone = next((c for c in companies if wanted & c.get("phone_keys", set())), None)
        if by_phone:
            return by_phone, "phone"
    organization = view["organization"].casefold()
    if organization:
        by_name = next(
            (c for c in companies if str(c.get("name") or "").strip().casefold() == organization),
            None,
        )
        if by_name:
            return by_name, "organization"
    return None, ""


def staff_label(person: Mapping[str, Any]) -> str:
    name = f"{person.get('first_name') or ''} {person.get('last_name') or ''}".strip()
    return f"{name} ({person['company_name']})" if person.get("company_name") else name


def plan_ex_staff_links(
    views: list[dict[str, Any]], staff: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Unmatched contacts that match ex-staff, and who each should be linked to.

    A contact sharing a number (or the email) with ex-staff is linked to them
    and kept in Talk marked "(Ex Staff)", unless enabled staff match it too:
    then it goes to the enabled staff member, whose company it then shows,
    untagged. Staff who already have a Talk contact are left alone.
    """
    ex_staff = [p for p in staff if unifi_talk_contact_sync.is_ex_staff(p)]
    taken: set[int] = set()
    plan = []
    for view in views:
        if _suggest_staff(view, ex_staff, include_ex_staff=True) is None:
            continue
        active = _suggest_staff(view, staff)
        person = active or _suggest_staff(view, ex_staff, include_ex_staff=True)
        staff_id = int(person["id"])
        if person.get("talk_uuid") or staff_id in taken:
            continue
        taken.add(staff_id)
        plan.append({
            "talk_uuid": view["uuid"],
            "name": view["name"],
            "staff_id": staff_id,
            "staff_label": staff_label(person),
            "ex_staff": active is None,
        })
    plan.sort(key=lambda item: (item["ex_staff"] is False, item["name"].casefold()))
    return plan


def _unmatched_views(
    talk_contacts: list[dict[str, Any]], linked: set[str], companies: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], int]:
    """Talk contacts not linked to staff and not a company's line, and how many were lines."""
    views = []
    company_lines = 0
    for contact in talk_contacts:
        view = contact_view(contact)
        if not view["uuid"] or view["uuid"] in linked:
            continue
        if _is_company_line(view, companies):
            company_lines += 1
            continue
        views.append(view)
    return views, company_lines


async def load_review(
    settings: Mapping[str, Any], *, include_ex_staff: bool = False, transport: Any = None
) -> dict[str, Any]:
    """Unmatched Talk contacts with suggested staff and company, for the page.

    ``include_ex_staff`` also suggests ex-staff (disabled staff) as matches.
    Ex-staff are always in ``staff`` so the link editor can offer them.
    """
    async with unifi_talk_api.open_session(settings, transport=transport) as session:
        talk_contacts = await session.list_contacts()
    links = await links_repo.list_links()
    linked = {str(link["talk_uuid"]) for link in links}
    staff = await links_repo.list_link_candidates()
    numbers_by_staff = await staff_phone_numbers_repo.list_grouped_by_staff()
    companies = await _companies_for_matching()

    rows, company_lines = _unmatched_views(talk_contacts, linked, companies)
    for view in rows:
        person = _suggest_staff(view, staff, include_ex_staff=include_ex_staff)
        company, company_reason = _suggest_company(view, companies)
        view["suggested_staff_id"] = int(person["id"]) if person else None
        view["suggested_staff_label"] = staff_label(person) if person else ""
        view["suggested_staff_ex"] = bool(person) and unifi_talk_contact_sync.is_ex_staff(person)
        view["suggested_company_id"] = int(company["id"]) if company else None
        view["suggested_company_name"] = str(company["name"]) if company else ""
        view["suggested_company_reason"] = company_reason
    ex_staff_plan = plan_ex_staff_links(rows, staff)
    rows.sort(key=lambda row: (row["last_name"].casefold(), row["first_name"].casefold()))

    return {
        "include_ex_staff": include_ex_staff,
        "contacts": rows,
        "ex_staff_plan": ex_staff_plan,
        "counts": {
            "talk": len(talk_contacts),
            "linked": sum(1 for c in talk_contacts if str(c.get("uuid") or "") in linked),
            "company_lines": company_lines,
            "unmatched": len(rows),
            "suggested": sum(1 for row in rows if row["suggested_staff_id"]),
        },
        "staff": [
            {
                "id": int(p["id"]),
                "company_id": int(p["company_id"]),
                "label": staff_label(p),
                "email": str(p.get("email") or ""),
                "mobile": str(p.get("mobile_phone") or ""),
                "landline": str(p.get("landline_phone") or ""),
                "numbers": [
                    str(row.get("phone") or "")
                    for row in numbers_by_staff.get(int(p["id"]), [])
                ],
                "job_title": str(p.get("job_title") or ""),
                "linked": bool(p.get("talk_uuid")),
                "ex_staff": unifi_talk_contact_sync.is_ex_staff(p),
            }
            for p in staff
        ],
        "companies": [
            {"id": int(c["id"]), "name": str(c.get("name") or "")} for c in companies
        ],
    }


async def _unmatched_contact(session: unifi_talk_api.TalkSession, talk_uuid: str) -> dict[str, Any]:
    """Re-read the contact from Talk and make sure it is still unmatched."""
    if await links_repo.get_link_by_uuid(talk_uuid):
        raise ContactReviewError("That Talk contact is already linked to a staff member.")
    contact = next(
        (c for c in await session.list_contacts() if str(c.get("uuid") or "") == talk_uuid),
        None,
    )
    if contact is None:
        raise ContactReviewError("That contact no longer exists in Unifi Talk.")
    return contact


@asynccontextmanager
async def _sync_paused() -> AsyncIterator[None]:
    try:
        async with unifi_talk_contact_sync.paused():
            yield
    except unifi_talk_contact_sync.ContactSyncBusy as exc:
        raise ContactReviewError(str(exc)) from exc


def _talk_id(contact: Mapping[str, Any]) -> int | None:
    try:
        return int(contact["id"])
    except (KeyError, TypeError, ValueError):
        return None


def _talk_number_label(label: str) -> str:
    text = label.strip()
    return (text[:1].upper() + text[1:])[: staff_phone_numbers_repo.MAX_LABEL_LENGTH] if text else "Other"


async def _add_talk_numbers(staff_id: int, view: Mapping[str, Any]) -> list[str]:
    """Add the contact's numbers the staff member does not hold to their phone numbers.

    Their existing numbers, the primary (mobile) one included, are kept. A
    primary number held only on the staff record is saved to the list too, so
    the list shows every number. Returns the numbers added.
    """
    person = await staff_repo.get_staff_by_id(staff_id) or {}
    held = staff_phone_numbers_repo.with_primary(
        await staff_phone_numbers_repo.list_for_staff(staff_id), person.get("mobile_phone")
    )
    to_add: list[dict[str, str]] = []
    for number in view["numbers"]:
        phone = (normalize_to_e164(number["did"]) or number["did"])[: staff_phone_numbers_repo.MAX_PHONE_LENGTH]
        if any(staff_phone_numbers_repo.same_number(phone, n["phone"]) for n in [*held, *to_add]):
            continue
        to_add.append({"label": _talk_number_label(number["label"]), "phone": phone})
    if not to_add:
        return []
    for entry in held:
        if entry["id"] is None:
            await staff_phone_numbers_repo.create(staff_id, label=entry["label"], phone=entry["phone"])
    for entry in to_add:
        await staff_phone_numbers_repo.create(staff_id, label=entry["label"], phone=entry["phone"])
    return [entry["phone"] for entry in to_add]


async def _save_link(contact: Mapping[str, Any], staff_id: int, *, ex_staff: bool) -> list[str]:
    """Fill the staff member's blank details from Talk and link the contact to them.

    Talk's numbers are added to the staff member's phone numbers rather than
    replacing the ones they have; a blank primary (mobile) number is filled.
    """
    view = contact_view(contact)
    filled = await staff_repo.fill_blank_contact_fields(
        staff_id,
        {
            "mobile_phone": normalize_to_e164(view["mobile"]) or view["mobile"],
            "landline_phone": normalize_to_e164(view["landline"]) or view["landline"],
            "email": view["email"],
            "job_title": view["title"],
        },
    )
    added = await _add_talk_numbers(staff_id, view)
    if added:
        filled.append("phone_numbers")
        # With no primary number yet, the first of Talk's numbers becomes it.
        filled += await staff_repo.fill_blank_contact_fields(staff_id, {"mobile_phone": added[0]})
    # No fingerprint yet, so the next sync sends MyPortal's details to Talk.
    await links_repo.save_link(
        staff_id=staff_id, talk_id=_talk_id(contact), talk_uuid=view["uuid"], content_hash="",
        keep_as_ex_staff=ex_staff,
    )
    return filled


async def _audit_link(
    staff_id: int, talk_uuid: str, filled: list[str], *, ex_staff: bool, user_id: int | None,
    backfill: bool = False,
) -> None:
    metadata: dict[str, Any] = {"talk_uuid": talk_uuid, "filled_fields": filled, "ex_staff": ex_staff}
    if backfill:
        metadata["backfill"] = True
    await audit_service.log_action(
        action="staff.unifi_talk_contact_linked",
        user_id=user_id,
        entity_type="staff",
        entity_id=staff_id,
        metadata=metadata,
    )


async def link_ex_staff_contacts(
    settings: Mapping[str, Any], *, user_id: int | None, transport: Any = None
) -> dict[str, int]:
    """Link every unmatched contact that matches ex-staff, as ``plan_ex_staff_links`` says.

    The plan is worked out again here from Talk and MyPortal as they are now.
    """
    async with unifi_talk_api.open_session(settings, transport=transport) as session:
        talk_contacts = await session.list_contacts()
    linked = {str(link["talk_uuid"]) for link in await links_repo.list_links()}
    views, _ = _unmatched_views(talk_contacts, linked, await _companies_for_matching())
    plan = plan_ex_staff_links(views, await links_repo.list_link_candidates())
    by_uuid = {str(c.get("uuid") or ""): c for c in talk_contacts}
    done: list[tuple[dict[str, Any], list[str]]] = []
    if plan:
        async with _sync_paused():
            for item in plan:
                filled = await _save_link(by_uuid[item["talk_uuid"]], item["staff_id"], ex_staff=item["ex_staff"])
                done.append((item, filled))
    for item, filled in done:
        await _audit_link(
            item["staff_id"], item["talk_uuid"], filled, ex_staff=item["ex_staff"],
            user_id=user_id, backfill=True,
        )
    if done:
        unifi_talk_contact_sync.request_sync()
    return {
        "ex_staff": sum(1 for item, _ in done if item["ex_staff"]),
        "active": sum(1 for item, _ in done if not item["ex_staff"]),
    }


async def link_contact(
    settings: Mapping[str, Any],
    *,
    talk_uuid: str,
    staff_id: int,
    user_id: int | None,
    allow_ex_staff: bool = False,
    transport: Any = None,
) -> dict[str, Any]:
    """Link a Talk contact to a staff member, filling their blank fields.

    Ex-staff (disabled staff) can be chosen only with ``allow_ex_staff``; the
    contact then stays in Talk, marked "(Ex Staff)", instead of being removed.
    """
    person = await staff_repo.get_staff_by_id(staff_id)
    if not person:
        raise ContactReviewError("Choose the staff member to link to.")
    ex_staff = not person.get("enabled")
    if ex_staff and not allow_ex_staff:
        raise ContactReviewError(
            "That staff member is disabled. Tick \"Include ex-staff\" to link the contact to ex-staff."
        )
    async with unifi_talk_api.open_session(settings, transport=transport) as session:
        contact = await _unmatched_contact(session, talk_uuid)
    async with _sync_paused():
        filled = await _save_link(contact, staff_id, ex_staff=ex_staff)
    await _audit_link(staff_id, talk_uuid, filled, ex_staff=ex_staff, user_id=user_id)
    unifi_talk_contact_sync.request_sync()
    return {"staff": person, "filled": filled, "ex_staff": ex_staff}


async def _create_staff_from(
    view: Mapping[str, Any],
    *,
    company_id: int,
    user_id: int | None,
    fields: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    values = {
        "first_name": view["first_name"],
        "last_name": view["last_name"],
        "email": view["email"],
        "mobile": view["mobile"],
        "landline": view["landline"],
        "job_title": view["title"],
        **{k: str(v or "").strip() for k, v in (fields or {}).items()},
    }
    if not values["first_name"] and not values["last_name"]:
        raise ContactReviewError("A staff member needs a first or last name.")
    if not await companies_repo.get_company_by_id(company_id):
        raise ContactReviewError("Choose the company to add the staff member to.")
    email = values["email"].lower()
    if email:
        for existing in await staff_repo.list_staff_by_email(email):
            if int(existing.get("company_id") or 0) == int(company_id):
                raise ContactReviewError(
                    f"{email} is already a staff member of that company; link to them instead."
                )
    now = datetime.now(timezone.utc)
    created = await staff_repo.create_staff(
        company_id=company_id,
        first_name=values["first_name"],
        last_name=values["last_name"],
        email=email,
        mobile_phone=normalize_to_e164(values["mobile"]) or values["mobile"] or None,
        job_title=values["job_title"] or None,
        enabled=True,
        source="unifi_talk",
        onboarding_status=STATE_COMPLETED,
        onboarding_complete=True,
        onboarding_completed_at=now,
        approval_status="approved",
        approved_by_user_id=user_id,
        approved_at=now,
    )
    if values["landline"]:
        await staff_repo.update_landline_phone(
            int(created["id"]), normalize_to_e164(values["landline"]) or values["landline"]
        )
    return created


async def add_contact(
    settings: Mapping[str, Any],
    *,
    talk_uuid: str,
    company_id: int,
    fields: Mapping[str, str],
    user_id: int | None,
    transport: Any = None,
) -> dict[str, Any]:
    """Add a Talk contact to MyPortal as a new staff member and link them."""
    async with unifi_talk_api.open_session(settings, transport=transport) as session:
        contact = await _unmatched_contact(session, talk_uuid)
    async with _sync_paused():
        created = await _create_staff_from(
            contact_view(contact), company_id=company_id, user_id=user_id, fields=fields
        )
        await _link_new_staff(created, contact, user_id=user_id)
    unifi_talk_contact_sync.request_sync()
    return created


async def _link_new_staff(created: Mapping[str, Any], contact: Mapping[str, Any], *, user_id: int | None) -> None:
    staff_id = int(created["id"])
    talk_uuid = str(contact["uuid"])
    await links_repo.save_link(
        staff_id=staff_id, talk_id=_talk_id(contact), talk_uuid=talk_uuid, content_hash=""
    )
    await audit_service.log_action(
        action="staff.created_from_unifi_talk",
        user_id=user_id,
        entity_type="staff",
        entity_id=staff_id,
        metadata={"company_id": int(created["company_id"]), "talk_uuid": talk_uuid},
    )


async def add_suggested(
    settings: Mapping[str, Any],
    *,
    talk_uuids: list[str],
    user_id: int | None,
    transport: Any = None,
) -> dict[str, Any]:
    """Add each selected contact whose phone number or Organization matches a company."""
    companies = await _companies_for_matching()
    added: list[str] = []
    skipped: list[str] = []
    async with unifi_talk_api.open_session(settings, transport=transport) as session:
        talk_contacts = {str(c.get("uuid") or ""): c for c in await session.list_contacts()}
    async with _sync_paused():
        for talk_uuid in dict.fromkeys(talk_uuids):
            contact = talk_contacts.get(talk_uuid)
            view = contact_view(contact) if contact else None
            company = (
                _suggest_company(view, companies)[0]
                if view and not _is_company_line(view, companies)
                else None
            )
            if not contact or not company or await links_repo.get_link_by_uuid(talk_uuid):
                skipped.append(view["name"] if view else talk_uuid)
                continue
            try:
                created = await _create_staff_from(view, company_id=int(company["id"]), user_id=user_id)
            except ContactReviewError:
                skipped.append(view["name"])
                continue
            await _link_new_staff(created, contact, user_id=user_id)
            added.append(view["name"])
    if added:
        unifi_talk_contact_sync.request_sync()
    return {"added": added, "skipped": skipped}


_PHONE_LABEL_MAX = 100


async def add_company_phone(
    settings: Mapping[str, Any],
    *,
    talk_uuid: str,
    company_id: int,
    number: str,
    label: str,
    user_id: int | None,
    transport: Any = None,
) -> dict[str, Any]:
    """Save one of a Talk contact's numbers as an additional company phone number."""
    label = str(label or "").strip()
    if not label:
        raise ContactReviewError("Enter a label for the phone number, such as Reception.")
    if len(label) > _PHONE_LABEL_MAX:
        raise ContactReviewError(f"Keep the label to {_PHONE_LABEL_MAX} characters or fewer.")
    company = await companies_repo.get_company_by_id(company_id)
    if not company:
        raise ContactReviewError("Choose the company to add the phone number to.")
    async with unifi_talk_api.open_session(settings, transport=transport) as session:
        contact = next(
            (c for c in await session.list_contacts() if str(c.get("uuid") or "") == talk_uuid),
            None,
        )
    if contact is None:
        raise ContactReviewError("That contact no longer exists in Unifi Talk.")
    view = contact_view(contact)
    did = next((n["did"] for n in view["numbers"] if n["did"] == str(number or "").strip()), None)
    if not did:
        raise ContactReviewError("Choose one of the contact's Talk phone numbers.")
    key = _phone_key(did)
    held = {_phone_key(company.get("phone"))} | {
        _phone_key(row.get("phone")) for row in await company_phone_numbers_repo.list_for_company(company_id)
    }
    if key and key in held:
        raise ContactReviewError(f"{company.get('name') or 'That company'} already has the number {did}.")
    phone = normalize_to_e164(did) or did
    created = await company_phone_numbers_repo.create(company_id, label=label, phone=phone)
    await audit_service.log_action(
        action="company.phone_number_added_from_unifi_talk",
        user_id=user_id,
        entity_type="company",
        entity_id=company_id,
        metadata={"talk_uuid": talk_uuid, "label": label, "phone": phone},
    )
    return {"company": company, "phone_number": created}


async def remove_contacts(
    settings: Mapping[str, Any],
    *,
    talk_uuids: list[str],
    user_id: int | None,
    transport: Any = None,
) -> int:
    """Delete unmatched contacts from Talk. Linked contacts are never removed here."""
    wanted = list(dict.fromkeys(u for u in talk_uuids if u))
    if not wanted:
        raise ContactReviewError("Select at least one contact to remove.")
    removable = [u for u in wanted if not await links_repo.get_link_by_uuid(u)]
    if not removable:
        raise ContactReviewError("Linked contacts are removed by disabling their staff member.")
    async with unifi_talk_api.open_session(settings, transport=transport) as session:
        existing = {str(c.get("uuid") or "") for c in await session.list_contacts()}
        removable = [u for u in removable if u in existing]
        await session.delete_contacts(removable)
    await audit_service.log_action(
        action="unifi_talk.contacts_removed",
        user_id=user_id,
        entity_type="integration_module",
        metadata={"module": "unifi-talk", "talk_uuids": removable},
    )
    return len(removable)
