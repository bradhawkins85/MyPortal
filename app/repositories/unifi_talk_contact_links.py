"""Links between MyPortal staff and the Unifi Talk contacts made for them."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from app.core.database import db

_MAX_ERROR_LENGTH = 500


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def list_syncable_staff() -> list[dict[str, Any]]:
    """Enabled staff of every company, with the company name for Talk."""
    rows = await db.fetch_all(
        "SELECT s.id, s.first_name, s.last_name, s.email, s.mobile_phone, "
        "s.landline_phone, s.job_title, c.name AS company_name "
        "FROM staff s JOIN companies c ON c.id = s.company_id "
        "WHERE s.enabled = 1 ORDER BY s.id ASC"
    )
    return [dict(row) for row in rows or []]


async def list_link_candidates() -> list[dict[str, Any]]:
    """Enabled staff a Talk contact can be linked to, with their current link."""
    rows = await db.fetch_all(
        "SELECT s.id, s.company_id, s.first_name, s.last_name, s.email, "
        "s.mobile_phone, s.landline_phone, s.job_title, c.name AS company_name, "
        "l.talk_uuid "
        "FROM staff s JOIN companies c ON c.id = s.company_id "
        "LEFT JOIN unifi_talk_contact_links l ON l.staff_id = s.id "
        "WHERE s.enabled = 1 ORDER BY c.name ASC, s.last_name ASC, s.first_name ASC"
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
        "SELECT staff_id, talk_id, talk_uuid, content_hash, synced_at, last_error "
        "FROM unifi_talk_contact_links ORDER BY staff_id ASC"
    )
    return [dict(row) for row in rows or []]


async def save_link(
    *, staff_id: int, talk_id: int | None, talk_uuid: str, content_hash: str
) -> None:
    """Record that ``staff_id`` is the Talk contact ``talk_uuid``, freshly synced."""
    await db.execute(
        "DELETE FROM unifi_talk_contact_links WHERE staff_id = %s OR talk_uuid = %s",
        (staff_id, talk_uuid),
    )
    await db.execute(
        "INSERT INTO unifi_talk_contact_links "
        "(staff_id, talk_id, talk_uuid, content_hash, synced_at, last_error) "
        "VALUES (%s, %s, %s, %s, %s, NULL)",
        (staff_id, talk_id, talk_uuid, content_hash, _utcnow()),
    )


async def set_link_error(staff_id: int, error: str) -> None:
    await db.execute(
        "UPDATE unifi_talk_contact_links SET last_error = %s WHERE staff_id = %s",
        (error[:_MAX_ERROR_LENGTH], staff_id),
    )


async def delete_links(staff_ids: list[int]) -> None:
    if not staff_ids:
        return
    placeholders = ", ".join(["%s"] * len(staff_ids))
    await db.execute(
        "DELETE FROM unifi_talk_contact_links WHERE staff_id IN (" + placeholders + ")",
        tuple(staff_ids),
    )
