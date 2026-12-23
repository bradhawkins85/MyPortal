"""Stored AI notes about a ticket's older replies and its attached files."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from app.core.database import db


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


async def get_history(ticket_id: int) -> dict[str, Any] | None:
    row = await db.fetch_one(
        "SELECT ticket_id, notes, up_to_reply_id, covers_hash FROM ticket_history_notes WHERE ticket_id = ?", (ticket_id,)
    )
    return dict(row) if row else None


async def save_history(ticket_id: int, *, notes: str, up_to_reply_id: int, covers_hash: str) -> None:
    if await db.fetch_one("SELECT ticket_id FROM ticket_history_notes WHERE ticket_id = ?", (ticket_id,)):
        await db.execute(
            "UPDATE ticket_history_notes SET notes = ?, up_to_reply_id = ?, covers_hash = ?, updated_at = ? WHERE ticket_id = ?",
            (notes, up_to_reply_id, covers_hash, _now(), ticket_id),
        )
    else:
        await db.execute(
            "INSERT INTO ticket_history_notes (ticket_id, notes, up_to_reply_id, covers_hash, updated_at) VALUES (?, ?, ?, ?, ?)",
            (ticket_id, notes, up_to_reply_id, covers_hash, _now()),
        )


async def list_files(ticket_id: int) -> dict[int, str]:
    """What was read in each attachment; an empty text means nothing readable."""

    rows = await db.fetch_all("SELECT attachment_id, notes FROM ticket_attachment_notes WHERE ticket_id = ?", (ticket_id,))
    return {int(row["attachment_id"]): str(row["notes"] or "") for row in rows}


async def save_file(ticket_id: int, attachment_id: int, notes: str) -> None:
    if await db.fetch_one("SELECT attachment_id FROM ticket_attachment_notes WHERE attachment_id = ?", (attachment_id,)):
        await db.execute(
            "UPDATE ticket_attachment_notes SET ticket_id = ?, notes = ?, created_at = ? WHERE attachment_id = ?",
            (ticket_id, notes, _now(), attachment_id),
        )
    else:
        await db.execute(
            "INSERT INTO ticket_attachment_notes (attachment_id, ticket_id, notes, created_at) VALUES (?, ?, ?, ?)",
            (attachment_id, ticket_id, notes, _now()),
        )
