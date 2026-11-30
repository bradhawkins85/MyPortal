"""Time logged on tickets, for the utilisation and profitability report
(:mod:`app.services.utilisation`)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from app.core.database import db


async def time_entries(start: datetime, end: datetime) -> list[dict[str, Any]]:
    """Every ticket time entry from ``start`` up to ``end`` (UTC), with who logged it and its rate."""

    rows = await db.fetch_all(
        "SELECT tr.id, tr.author_id, tr.minutes_spent, tr.is_billable, tr.labour_type_id, tr.created_at, "
        "t.company_id, c.name AS company_name, lt.rate AS labour_rate "
        "FROM ticket_replies tr JOIN tickets t ON t.id = tr.ticket_id "
        "LEFT JOIN companies c ON c.id = t.company_id "
        "LEFT JOIN ticket_labour_types lt ON lt.id = tr.labour_type_id "
        "WHERE tr.minutes_spent IS NOT NULL AND tr.minutes_spent > 0 AND tr.created_at >= %s AND tr.created_at < %s",
        (start, end),
    )
    return [dict(row) for row in rows or []]
