"""Labelled additional phone numbers belonging to staff members."""

from __future__ import annotations

from typing import Any, Iterable, Mapping

from app.core.database import db

MAX_LABEL_LENGTH = 100
MAX_PHONE_LENGTH = 50


async def list_for_staff(staff_id: int) -> list[dict[str, Any]]:
    return await db.fetch_all(
        """SELECT id, staff_id, label, phone
           FROM staff_phone_numbers WHERE staff_id = %s ORDER BY label, id""",
        (staff_id,),
    )


async def list_for_staff_ids(staff_ids: Iterable[int]) -> dict[int, list[dict[str, Any]]]:
    ids = sorted({int(staff_id) for staff_id in staff_ids})
    if not ids:
        return {}
    placeholders = ", ".join(["%s"] * len(ids))
    rows = await db.fetch_all(
        "SELECT id, staff_id, label, phone FROM staff_phone_numbers WHERE staff_id IN ("
        + placeholders
        + ") ORDER BY staff_id, label, id",
        tuple(ids),
    )
    grouped: dict[int, list[dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(int(row["staff_id"]), []).append(dict(row))
    return grouped


async def get_for_staff(staff_id: int, phone_id: int) -> dict[str, Any] | None:
    return await db.fetch_one(
        """SELECT id, staff_id, label, phone
           FROM staff_phone_numbers WHERE staff_id = %s AND id = %s""",
        (staff_id, phone_id),
    )


async def create(staff_id: int, *, label: str, phone: str) -> dict[str, Any]:
    phone_id = await db.execute_returning_lastrowid(
        "INSERT INTO staff_phone_numbers (staff_id, label, phone) VALUES (%s, %s, %s)",
        (staff_id, label, phone),
    )
    return (await get_for_staff(staff_id, phone_id)) or {}


async def update(staff_id: int, phone_id: int, *, label: str, phone: str) -> dict[str, Any] | None:
    if not await get_for_staff(staff_id, phone_id):
        return None
    await db.execute(
        """UPDATE staff_phone_numbers SET label = %s, phone = %s, updated_at = CURRENT_TIMESTAMP
           WHERE staff_id = %s AND id = %s""",
        (label, phone, staff_id, phone_id),
    )
    return await get_for_staff(staff_id, phone_id)


async def delete(staff_id: int, phone_id: int) -> bool:
    if not await get_for_staff(staff_id, phone_id):
        return False
    await db.execute(
        "DELETE FROM staff_phone_numbers WHERE staff_id = %s AND id = %s",
        (staff_id, phone_id),
    )
    return True


def normalise_entries(raw: Any) -> list[dict[str, str]] | None:
    """Turn a submitted list of ``{label, phone}`` items into clean entries.

    Returns ``None`` when ``raw`` is not a list, so callers can tell "not
    submitted" apart from "submitted empty". Rows without a number are
    dropped; a row with a number but no label is labelled "Other".
    """
    if not isinstance(raw, list):
        return None
    entries: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        phone = str(item.get("phone") or "").strip()[:MAX_PHONE_LENGTH]
        if not phone:
            continue
        label = str(item.get("label") or "").strip()[:MAX_LABEL_LENGTH] or "Other"
        entries.append({"label": label, "phone": phone})
    return entries


async def replace_for_staff(staff_id: int, entries: list[dict[str, str]]) -> list[dict[str, Any]]:
    """Make the staff member's numbers exactly ``entries``, keeping matching rows."""
    existing = await list_for_staff(staff_id)
    remaining = list(entries)
    for row in existing:
        key = {"label": str(row.get("label") or ""), "phone": str(row.get("phone") or "")}
        if key in remaining:
            remaining.remove(key)
            continue
        await db.execute(
            "DELETE FROM staff_phone_numbers WHERE staff_id = %s AND id = %s",
            (staff_id, int(row["id"])),
        )
    for entry in remaining:
        await db.execute(
            "INSERT INTO staff_phone_numbers (staff_id, label, phone) VALUES (%s, %s, %s)",
            (staff_id, entry["label"], entry["phone"]),
        )
    return await list_for_staff(staff_id)
