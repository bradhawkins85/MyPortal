from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.core.logging import log_info
from app.repositories import companies as company_repo
from app.repositories import staff as staff_repo
from app.services import syncro
from app.services import m365 as m365_service


@dataclass(slots=True)
class ImportSummary:
    company_id: int
    created: int
    updated: int
    skipped: int
    removed: int = 0

    @property
    def total(self) -> int:
        return self.created + self.updated + self.skipped


def _normalise(value: str | None) -> str:
    return value.strip() if value else ""


def _default_account_action(*, account_enabled: bool) -> str:
    return "Onboarded" if account_enabled else "Offboarded"


def _names_match(member: dict[str, Any], *, first_name: str, last_name: str) -> bool:
    member_first = (member.get("first_name") or "").strip().lower()
    member_last = (member.get("last_name") or "").strip().lower()
    return member_first == first_name.strip().lower() and member_last == last_name.strip().lower()


def _find_pending_request_by_name(
    existing_staff: list[dict[str, Any]],
    *,
    first_name: str,
    last_name: str,
) -> dict[str, Any] | None:
    """Return the single staff record with no email that matches the name.

    New staff requests are created before the directory account exists, so
    they have no email address. When the account is later synced from the
    directory it must be merged into that request rather than duplicated.
    Ambiguous matches (more than one candidate) are ignored.
    """
    candidates = [
        member
        for member in existing_staff
        if not (member.get("email") or "").strip()
        and _names_match(member, first_name=first_name, last_name=last_name)
    ]
    return candidates[0] if len(candidates) == 1 else None


def _find_existing_staff(
    existing_staff: list[dict[str, Any]],
    *,
    first_name: str,
    last_name: str,
    email: str | None,
) -> dict[str, Any] | None:
    email_lower = email.lower() if email else None
    if email_lower:
        for member in existing_staff:
            member_email = member.get("email")
            if member_email and member_email.lower() == email_lower:
                return member
        return _find_pending_request_by_name(
            existing_staff, first_name=first_name, last_name=last_name
        )
    for member in existing_staff:
        if _names_match(member, first_name=first_name, last_name=last_name):
            return member
    return None


async def _merge_m365_duplicate_into_request(
    existing_staff: list[dict[str, Any]],
    existing: dict[str, Any],
    *,
    first_name: str,
    last_name: str,
) -> dict[str, Any]:
    """Fold a previously auto-created M365 duplicate into its staff request.

    Earlier syncs created a second ``source='m365'`` record instead of
    filling in the email on the original new staff request. The request holds
    the onboarding details (groups, approvals, notes), so it is kept and the
    M365 copy is removed; the caller then writes the directory details onto
    the request.
    """
    if (existing.get("source") or "") != "m365":
        return existing
    request = _find_pending_request_by_name(
        existing_staff, first_name=first_name, last_name=last_name
    )
    if not request or request.get("id") == existing.get("id"):
        return existing
    # Only a record created after the request can be its sync duplicate; an
    # older M365 record with the same name is a different person.
    try:
        if int(existing["id"]) < int(request["id"]):
            return existing
    except (KeyError, TypeError, ValueError):
        return existing
    await staff_repo.delete_staff(int(existing["id"]))
    existing_staff.remove(existing)
    log_info(
        "Merged duplicate M365 staff record into staff request",
        company_id=request.get("company_id"),
        staff_id=request.get("id"),
        removed_staff_id=existing.get("id"),
    )
    return request


async def import_contacts_for_company(
    company_id: int,
    *,
    syncro_company_id: str | None = None,
) -> ImportSummary:
    company = await company_repo.get_company_by_id(company_id)
    if not company:
        raise ValueError(f"Company {company_id} not found")
    syncro_id = syncro_company_id or company.get("syncro_company_id")

    if syncro_id:
        return await _import_from_syncro(company_id, syncro_id)

    # Fall back to M365 directory if the company has M365 credentials.
    m365_creds = await m365_service.get_credentials(company_id)
    if m365_creds:
        return await _import_from_m365(company_id)

    raise syncro.SyncroConfigurationError(
        "Company is missing a Syncro mapping and has no M365 credentials configured"
    )


async def _import_from_syncro(company_id: int, syncro_id: str) -> ImportSummary:
    log_info("Starting Syncro contact import", company_id=company_id, syncro_id=syncro_id)
    contacts = await syncro.get_contacts(syncro_id)
    existing_staff = await staff_repo.list_all_staff_for_import(company_id)

    created = 0
    updated = 0
    skipped = 0

    for contact in contacts:
        full_name = " ".join(
            part
            for part in (
                _normalise(contact.get("first_name")),
                _normalise(contact.get("last_name")),
            )
            if part
        ).strip()
        if not full_name and contact.get("name"):
            full_name = _normalise(contact.get("name"))
        if not full_name:
            skipped += 1
            continue
        if "ex staff" in full_name.lower():
            skipped += 1
            continue

        parts = full_name.split()
        first_name = _normalise(contact.get("first_name") or (parts[0] if parts else ""))
        last_name = _normalise(
            contact.get("last_name")
            or (" ".join(parts[1:]) if len(parts) > 1 else "")
        )
        email = _normalise(contact.get("email") or contact.get("email_address") or None)
        email = email or None
        phone = _normalise(contact.get("mobile") or contact.get("phone") or None) or None

        existing = _find_existing_staff(
            existing_staff,
            first_name=first_name or "Unknown",
            last_name=last_name or "",
            email=email,
        )

        address = _normalise(contact.get("address1") or contact.get("address") or None)
        city = _normalise(contact.get("city") or None) or None
        state = _normalise(contact.get("state") or None) or None
        postcode = _normalise(contact.get("zip") or None) or None
        country = _normalise(contact.get("country") or None) or None
        department = _normalise(contact.get("department") or None) or None
        job_title = _normalise(contact.get("title") or None) or None

        if existing:
            await staff_repo.update_staff(
                existing["id"],
                company_id=company_id,
                first_name=first_name or existing.get("first_name", ""),
                last_name=last_name or existing.get("last_name", ""),
                email=email or existing.get("email", ""),
                mobile_phone=phone or existing.get("mobile_phone"),
                date_onboarded=existing.get("date_onboarded"),
                date_offboarded=existing.get("date_offboarded"),
                enabled=bool(existing.get("enabled", True)),
                street=address or existing.get("street"),
                city=city or existing.get("city"),
                state=state or existing.get("state"),
                postcode=postcode or existing.get("postcode"),
                country=country or existing.get("country"),
                department=department or existing.get("department"),
                job_title=job_title or existing.get("job_title"),
                org_company=existing.get("org_company"),
                manager_name=existing.get("manager_name"),
                account_action=existing.get("account_action"),
                syncro_contact_id=str(contact.get("id")) if contact.get("id") else existing.get("syncro_contact_id"),
            )
            updated += 1
        else:
            created_staff = await staff_repo.create_staff(
                company_id=company_id,
                first_name=first_name or "Unknown",
                last_name=last_name or "",
                email=email or "",
                mobile_phone=phone,
                date_onboarded=None,
                date_offboarded=None,
                enabled=True,
                street=address or None,
                city=city,
                state=state,
                postcode=postcode,
                country=country,
                department=department,
                job_title=job_title,
                org_company=None,
                manager_name=None,
                account_action=None,
                syncro_contact_id=str(contact.get("id")) if contact.get("id") else None,
                source="syncro",
            )
            existing_staff.append(created_staff)
            created += 1

    log_info(
        "Completed Syncro contact import",
        company_id=company_id,
        created=created,
        updated=updated,
        skipped=skipped,
    )
    return ImportSummary(company_id=company_id, created=created, updated=updated, skipped=skipped)


async def _store_on_premises_sid(
    staff: dict[str, Any] | None, on_premises_sid: str | None
) -> None:
    if not staff or staff.get("id") is None:
        return
    if (str(staff.get("m365_on_premises_sid") or "").strip() or None) == on_premises_sid:
        return
    await staff_repo.update_m365_on_premises_sid(int(staff["id"]), on_premises_sid)
    staff["m365_on_premises_sid"] = on_premises_sid


def _m365_manager_name(user: dict[str, Any]) -> str | None:
    """Name of the user's manager in M365, written as the staff record names them."""
    manager = user.get("manager")
    if not isinstance(manager, dict):
        return None
    first = _normalise(manager.get("givenName"))
    last = _normalise(manager.get("surname"))
    if first and last:
        return f"{first} {last}"
    return _normalise(manager.get("displayName")) or first or last or None


async def _import_from_m365(company_id: int) -> ImportSummary:
    log_info("Starting M365 directory staff import", company_id=company_id)
    users = await m365_service.get_all_users(company_id)
    existing_staff = await staff_repo.list_all_staff_for_import(company_id)

    created = 0
    updated = 0
    skipped = 0
    seen_emails: set[str] = set()

    for user in users:
        first_name = _normalise(user.get("givenName")) or None
        last_name = _normalise(user.get("surname")) or None
        display_name = _normalise(user.get("displayName") or None)
        if not first_name and not last_name:
            if display_name:
                parts = display_name.split()
                first_name = parts[0]
                last_name = " ".join(parts[1:]) if len(parts) > 1 else None
            else:
                skipped += 1
                continue

        email = _normalise(user.get("mail") or user.get("userPrincipalName")) or None
        phones = user.get("businessPhones") or []
        phone = _normalise(user.get("mobilePhone") or (phones[0] if phones else None)) or None
        street = _normalise(user.get("streetAddress")) or None
        city = _normalise(user.get("city")) or None
        state = _normalise(user.get("state")) or None
        postcode = _normalise(user.get("postalCode")) or None
        country = _normalise(user.get("country")) or None
        department = _normalise(user.get("department")) or None
        job_title = _normalise(user.get("jobTitle")) or None
        sign_in_activity = user.get("signInActivity") or {}
        m365_last_sign_in = m365_service.parse_graph_datetime(
            sign_in_activity.get("lastSignInDateTime")
        )
        account_enabled = bool(user.get("accountEnabled", True))
        is_ex_staff = not account_enabled
        on_premises_sid = _normalise(user.get("onPremisesSecurityIdentifier")) or None
        manager_name = _m365_manager_name(user)

        existing = _find_existing_staff(
            existing_staff,
            first_name=first_name or "Unknown",
            last_name=last_name or "",
            email=email,
        )

        if email:
            seen_emails.add(email.lower())

        if existing and email:
            existing = await _merge_m365_duplicate_into_request(
                existing_staff,
                existing,
                first_name=first_name or "Unknown",
                last_name=last_name or "",
            )

        if existing:
            updated_staff = await staff_repo.update_staff(
                existing["id"],
                company_id=company_id,
                first_name=first_name or existing.get("first_name", ""),
                last_name=last_name or existing.get("last_name", ""),
                email=email or existing.get("email", ""),
                mobile_phone=phone or existing.get("mobile_phone"),
                date_onboarded=existing.get("date_onboarded"),
                date_offboarded=existing.get("date_offboarded"),
                enabled=account_enabled,
                is_ex_staff=is_ex_staff,
                street=street or existing.get("street"),
                city=city or existing.get("city"),
                state=state or existing.get("state"),
                postcode=postcode or existing.get("postcode"),
                country=country or existing.get("country"),
                department=department or existing.get("department"),
                job_title=job_title or existing.get("job_title"),
                org_company=existing.get("org_company"),
                manager_name=manager_name or existing.get("manager_name"),
                account_action=existing.get("account_action")
                or _default_account_action(account_enabled=account_enabled),
                syncro_contact_id=existing.get("syncro_contact_id"),
                m365_last_sign_in=m365_last_sign_in,
            )
            if updated_staff:
                existing.update(updated_staff)
            await _store_on_premises_sid(existing, on_premises_sid)
            updated += 1
        else:
            created_staff = await staff_repo.create_staff(
                company_id=company_id,
                first_name=first_name or "Unknown",
                last_name=last_name or "",
                email=email or "",
                mobile_phone=phone,
                date_onboarded=None,
                date_offboarded=None,
                enabled=account_enabled,
                is_ex_staff=is_ex_staff,
                street=street,
                city=city,
                state=state,
                postcode=postcode,
                country=country,
                department=department,
                job_title=job_title,
                org_company=None,
                manager_name=manager_name,
                account_action=_default_account_action(account_enabled=account_enabled),
                syncro_contact_id=None,
                source="m365",
                m365_last_sign_in=m365_last_sign_in,
            )
            await _store_on_premises_sid(created_staff, on_premises_sid)
            existing_staff.append(created_staff)
            created += 1

    removed = await staff_repo.delete_m365_staff_not_in(company_id, seen_emails)

    log_info(
        "Completed M365 directory staff import",
        company_id=company_id,
        created=created,
        updated=updated,
        skipped=skipped,
        removed=removed,
    )
    return ImportSummary(company_id=company_id, created=created, updated=updated, skipped=skipped, removed=removed)


async def import_m365_contacts_for_company(company_id: int) -> ImportSummary:
    """Import staff from Microsoft 365 only, ignoring any Syncro mapping."""
    m365_creds = await m365_service.get_credentials(company_id)
    if not m365_creds:
        log_info("Skipping M365 staff import: no M365 credentials configured", company_id=company_id)
        return ImportSummary(company_id=company_id, created=0, updated=0, skipped=0)
    return await _import_from_m365(company_id)


async def import_contacts_for_syncro_id(syncro_company_id: str) -> ImportSummary:
    company = await company_repo.get_company_by_syncro_id(syncro_company_id)
    if not company:
        raise ValueError("Company not found for supplied Syncro identifier")
    return await import_contacts_for_company(company["id"], syncro_company_id=syncro_company_id)
