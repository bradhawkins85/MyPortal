"""Labelled phone numbers belonging to staff members.

One number can be the staff member's primary contact number. The primary
number is mirrored into ``staff.mobile_phone`` so everything that reads that
column (texts, caller ID, lists, Talk) keeps using the primary number; a
number found only in that column is shown as the primary "Mobile" entry.
"""

from __future__ import annotations

from typing import Any, Mapping

from app.core.database import db

MAX_LABEL_LENGTH = 100
MAX_PHONE_LENGTH = 50


async def list_for_staff(staff_id: int) -> list[dict[str, Any]]:
    return await db.fetch_all(
        """SELECT id, staff_id, label, phone
           FROM staff_phone_numbers WHERE staff_id = %s ORDER BY label, id""",
        (staff_id,),
    )


async def list_for_company(company_id: int) -> dict[int, list[dict[str, Any]]]:
    """All labelled numbers of a company's staff, grouped by staff id."""
    rows = await db.fetch_all(
        """SELECT p.id, p.staff_id, p.label, p.phone
           FROM staff_phone_numbers p
           JOIN staff s ON s.id = p.staff_id
           WHERE s.company_id = %s
           ORDER BY p.staff_id, p.label, p.id""",
        (company_id,),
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


async def list_grouped_by_staff() -> dict[int, list[dict[str, Any]]]:
    """Every staff member's labelled numbers, grouped by staff id."""
    rows = await db.fetch_all(
        "SELECT id, staff_id, label, phone FROM staff_phone_numbers ORDER BY staff_id, label, id"
    )
    grouped: dict[int, list[dict[str, Any]]] = {}
    for row in rows or []:
        grouped.setdefault(int(row["staff_id"]), []).append(dict(row))
    return grouped


def _digits(value: Any) -> str:
    return "".join(ch for ch in str(value or "") if ch.isdigit())


_MATCH_DIGITS = 9


def same_number(first: Any, second: Any) -> bool:
    """Whether two phone numbers are the same, ignoring formatting.

    Long numbers match on their last nine digits, so a local number
    (0400 000 000) matches its international form (+61400000000).
    """
    a, b = _digits(first), _digits(second)
    if not a or not b:
        return False
    if len(a) >= _MATCH_DIGITS and len(b) >= _MATCH_DIGITS:
        return a[-_MATCH_DIGITS:] == b[-_MATCH_DIGITS:]
    return a == b


def with_primary(rows: list[Mapping[str, Any]], primary_phone: Any) -> list[dict[str, Any]]:
    """The staff member's numbers with the primary flagged and listed first.

    ``primary_phone`` is ``staff.mobile_phone``. When no labelled number
    matches it, it is listed as a "Mobile" entry without an id.
    """
    numbers = [
        {
            "id": row.get("id"),
            "label": str(row.get("label") or ""),
            "phone": str(row.get("phone") or ""),
            "is_primary": False,
        }
        for row in rows
    ]
    primary = str(primary_phone or "").strip()
    if primary:
        match = next((n for n in numbers if same_number(n["phone"], primary)), None)
        if match:
            match["is_primary"] = True
        else:
            numbers.insert(0, {"id": None, "label": "Mobile", "phone": primary, "is_primary": True})
    numbers.sort(key=lambda n: not n["is_primary"])
    return numbers


def normalise_entries(raw: Any) -> list[dict[str, Any]] | None:
    """Turn a submitted list of ``{label, phone, isPrimary}`` items into clean entries.

    Returns ``None`` when ``raw`` is not a list, so callers can tell "not
    submitted" apart from "submitted empty". Rows without a number are
    dropped; a row with a number but no label is labelled "Other". Only the
    first row flagged primary keeps the flag.
    """
    if not isinstance(raw, list):
        return None
    entries: list[dict[str, Any]] = []
    has_primary = False
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        phone = str(item.get("phone") or "").strip()[:MAX_PHONE_LENGTH]
        if not phone:
            continue
        label = str(item.get("label") or "").strip()[:MAX_LABEL_LENGTH] or "Other"
        is_primary = bool(item.get("is_primary") or item.get("isPrimary")) and not has_primary
        has_primary = has_primary or is_primary
        entries.append({"label": label, "phone": phone, "is_primary": is_primary})
    return entries


def resolve_primary(entries: list[dict[str, Any]], fallback_phone: Any = None) -> list[dict[str, Any]]:
    """Make sure exactly one entry is primary when there are any.

    A flagged entry wins. Otherwise the entry matching ``fallback_phone``
    (a mobile number sent the old way) is primary, or that number is added
    as a primary "Mobile" entry; failing both, the first entry is primary.
    """
    resolved = [dict(entry) for entry in entries]
    if any(entry.get("is_primary") for entry in resolved):
        return resolved
    fallback = str(fallback_phone or "").strip()[:MAX_PHONE_LENGTH]
    if fallback:
        match = next((e for e in resolved if same_number(e["phone"], fallback)), None)
        if match:
            match["is_primary"] = True
        else:
            resolved.insert(0, {"label": "Mobile", "phone": fallback, "is_primary": True})
    elif resolved:
        resolved[0]["is_primary"] = True
    return resolved


def primary_phone(entries: list[Mapping[str, Any]]) -> str | None:
    """The phone of the entry flagged primary, if any."""
    return next((str(e["phone"]) for e in entries if e.get("is_primary")), None)


async def replace_for_staff(staff_id: int, entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Make the staff member's numbers exactly ``entries``, keeping matching rows."""
    existing = await list_for_staff(staff_id)
    remaining = [{"label": e["label"], "phone": e["phone"]} for e in entries]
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
