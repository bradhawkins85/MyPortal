"""Open tickets, their public conversation and cached customer sentiment for
the at-risk tickets queue."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Sequence

from app.core.database import db

MAX_OPEN_TICKETS = 300


async def list_open_tickets(limit: int = MAX_OPEN_TICKETS) -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        "SELECT t.id, t.ticket_number, t.subject, t.status, t.priority, t.company_id, t.requester_id, "
        "t.assigned_user_id, t.created_at, t.updated_at, c.name AS company_name "
        "FROM tickets t LEFT JOIN companies c ON c.id = t.company_id "
        "WHERE t.closed_at IS NULL AND LOWER(COALESCE(t.status, '')) NOT IN ('closed', 'resolved') "
        "ORDER BY t.updated_at DESC LIMIT ?",
        (int(limit),),
    )
    return [dict(row) for row in rows]


async def list_public_replies(ticket_ids: Sequence[int]) -> list[dict[str, Any]]:
    """Public replies for the tickets, oldest first."""

    ids = sorted({int(ticket_id) for ticket_id in ticket_ids})
    if not ids:
        return []
    placeholders = ", ".join(["?"] * len(ids))
    # Only "?" placeholders are joined into the SQL; the ticket IDs are bound.
    rows = await db.fetch_all(
        "SELECT id, ticket_id, author_id, body, created_at FROM ticket_replies "
        "WHERE is_internal = 0 AND ticket_id IN (" + placeholders + ") "  # nosec B608
        "ORDER BY ticket_id, created_at, id",
        tuple(ids),
    )
    return [dict(row) for row in rows]


async def list_sentiment(ticket_ids: Sequence[int]) -> dict[int, dict[str, Any]]:
    ids = sorted({int(ticket_id) for ticket_id in ticket_ids})
    if not ids:
        return {}
    placeholders = ", ".join(["?"] * len(ids))
    rows = await db.fetch_all(
        "SELECT ticket_id, reply_id, sentiment, reason, created_at FROM ticket_sentiment "
        "WHERE ticket_id IN (" + placeholders + ")",  # nosec B608
        tuple(ids),
    )
    return {int(row["ticket_id"]): dict(row) for row in rows}


async def save_sentiment(ticket_id: int, reply_id: int, sentiment: str, reason: str | None) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    if await db.fetch_one("SELECT ticket_id FROM ticket_sentiment WHERE ticket_id = ?", (ticket_id,)):
        await db.execute(
            "UPDATE ticket_sentiment SET reply_id = ?, sentiment = ?, reason = ?, created_at = ? WHERE ticket_id = ?",
            (reply_id, sentiment, reason, stamp, ticket_id),
        )
    else:
        await db.execute(
            "INSERT INTO ticket_sentiment (reply_id, sentiment, reason, created_at, ticket_id) VALUES (?, ?, ?, ?, ?)",
            (reply_id, sentiment, reason, stamp, ticket_id),
        )
