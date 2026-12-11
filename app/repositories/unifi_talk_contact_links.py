"""Links between MyPortal staff and the Unifi Talk contacts made for them."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from app.core.database import db

_MAX_ERROR_LENGTH = 500


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def list_syncable_staff() -> list[dict[str, Any]]:
    """Enabled staff, and ex-staff kept in Talk, with the company name for Talk."""
    rows = await db.fetch_all(
        "SELECT s.id, s.first_name, s.last_name, s.email, s.mobile_phone, "
        "s.landline_phone, s.job_title, s.enabled, c.name AS company_name "
        "FROM staff s JOIN companies c ON c.id = s.company_id "
        "LEFT JOIN unifi_talk_contact_links l ON l.staff_id = s.id "
        "WHERE s.enabled = 1 OR l.keep_as_ex_staff = 1 ORDER BY s.id ASC"
    )
    return [dict(row) for row in rows or []]


async def list_link_candidates() -> list[dict[str, Any]]:
    """Staff a Talk contact can be linked to, ex-staff included, with their current link."""
    rows = await db.fetch_all(
        "SELECT s.id, s.company_id, s.first_name, s.last_name, s.email, "
        "s.mobile_phone, s.landline_phone, s.job_title, s.enabled, "
        "c.name AS company_name, l.talk_uuid "
        "FROM staff s JOIN companies c ON c.id = s.company_id "
        "LEFT JOIN unifi_talk_contact_links l ON l.staff_id = s.id "
        "ORDER BY c.name ASC, s.last_name ASC, s.first_name ASC"
    )
    return [dict(row) for row in rows or []]


async def get_link_by_uuid(talk_uuid: str) -> dict[str, Any] | None:
    row = await db.fetch_one(
        "SELECT staff_id, talk_id, talk_uuid FROM unifi_talk_contact_links WHERE talk_uuid = %s",
        (talk_uuid,),
    )
    return dict(row) if row else None


async def list_links() -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        "SELECT staff_id, talk_id, talk_uuid, content_hash, synced_at, last_error, "
        "keep_as_ex_staff FROM unifi_talk_contact_links ORDER BY staff_id ASC"
    )
    return [dict(row) for row in rows or []]


async def save_link(
    *,
    staff_id: int,
    talk_id: int | None,
    talk_uuid: str,
    content_hash: str,
    keep_as_ex_staff: bool | None = None,
) -> None:
    """Record that ``staff_id`` is the Talk contact ``talk_uuid``, freshly synced.

    ``keep_as_ex_staff`` keeps the contact in Talk once the staff member is
    disabled; ``None`` keeps the value the staff member's link already has.
    """
    if keep_as_ex_staff is None:
        existing = await db.fetch_one(
            "SELECT keep_as_ex_staff FROM unifi_talk_contact_links WHERE staff_id = %s",
            (staff_id,),
        )
        keep_as_ex_staff = bool(existing and dict(existing).get("keep_as_ex_staff"))
    await db.execute(
        "DELETE FROM unifi_talk_contact_links WHERE staff_id = %s OR talk_uuid = %s",
        (staff_id, talk_uuid),
    )
    await db.execute(
        "INSERT INTO unifi_talk_contact_links "
        "(staff_id, talk_id, talk_uuid, content_hash, synced_at, last_error, keep_as_ex_staff) "
        "VALUES (%s, %s, %s, %s, %s, NULL, %s)",
        (staff_id, talk_id, talk_uuid, content_hash, _utcnow(), 1 if keep_as_ex_staff else 0),
    )


async def clear_ex_staff_flags_of_enabled_staff() -> None:
    """Staff who are enabled again are no longer kept in Talk as ex-staff."""
    await db.execute(
        "UPDATE unifi_talk_contact_links SET keep_as_ex_staff = 0 "
        "WHERE keep_as_ex_staff = 1 AND staff_id IN (SELECT id FROM staff WHERE enabled = 1)"
    )


async def set_link_error(staff_id: int, error: str) -> None:
    await db.execute(
        "UPDATE unifi_talk_contact_links SET last_error = %s WHERE staff_id = %s",
        (error[:_MAX_ERROR_LENGTH], staff_id),
    )


async def delete_links(staff_ids: list[int]) -> None:
    for staff_id in dict.fromkeys(staff_ids):
        await db.execute(
            "DELETE FROM unifi_talk_contact_links WHERE staff_id = %s", (staff_id,)
        )
