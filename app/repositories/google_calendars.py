"""Technicians' Google Calendar connections (``technician_google_calendars``).

``refresh_token`` is stored encrypted by the caller; ``calendars`` (``[{"id", "summary", "primary"}]``) and
``selected_calendar_ids`` are JSON text, returned here as lists.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from app.core.database import db

_SELECT = (
    "SELECT user_id, google_email, refresh_token, selected_calendar_ids, calendars, status, synced_at, sync_error "
    "FROM technician_google_calendars"
)


def _list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    try:
        parsed = json.loads(value or "[]")
    except (TypeError, ValueError):
        return []
    return parsed if isinstance(parsed, list) else []


def _row(row: Any) -> dict[str, Any] | None:
    if not row:
        return None
    record = dict(row)
    record["calendars"] = [item for item in _list(record.get("calendars")) if isinstance(item, dict)]
    record["selected_calendar_ids"] = [str(item) for item in _list(record.get("selected_calendar_ids"))]
    return record


async def get(user_id: int) -> dict[str, Any] | None:
    return _row(await db.fetch_one(_SELECT + " WHERE user_id = %s", (user_id,)))


async def list_all() -> list[dict[str, Any]]:
    rows = await db.fetch_all(_SELECT + " ORDER BY user_id")
    return [record for record in (_row(row) for row in rows) if record]


async def save_connection(user_id: int, *, google_email: str | None, refresh_token_enc: str,
                          calendars: list[dict[str, Any]], selected_calendar_ids: list[str]) -> None:
    """Store a new or renewed connection, starting it as connected with no sync yet."""

    params = (google_email, refresh_token_enc, json.dumps(calendars), json.dumps(selected_calendar_ids), user_id)
    updated = await db.execute_rowcount(
        "UPDATE technician_google_calendars SET google_email = %s, refresh_token = %s, calendars = %s, "
        "selected_calendar_ids = %s, status = 'connected', sync_error = NULL WHERE user_id = %s",
        params,
    )
    if not updated:
        await db.execute(
            "INSERT INTO technician_google_calendars (google_email, refresh_token, calendars, selected_calendar_ids, "
            "user_id) VALUES (%s, %s, %s, %s, %s)",
            params,
        )


async def set_selected(user_id: int, calendar_ids: list[str]) -> None:
    await db.execute("UPDATE technician_google_calendars SET selected_calendar_ids = %s WHERE user_id = %s",
                     (json.dumps(list(calendar_ids)), user_id))


async def set_status(user_id: int, status: str, *, error: str | None = None) -> None:
    await db.execute("UPDATE technician_google_calendars SET status = %s, sync_error = %s WHERE user_id = %s",
                     (status, (error or "")[:500] or None, user_id))


async def record_sync(user_id: int, *, synced_at: datetime, error: str | None) -> None:
    await db.execute("UPDATE technician_google_calendars SET synced_at = %s, sync_error = %s WHERE user_id = %s",
                     (synced_at, (error or "")[:500] or None, user_id))


async def delete(user_id: int) -> None:
    await db.execute("DELETE FROM technician_google_calendars WHERE user_id = %s", (user_id,))
