"""AI work waiting to run (``ai_pending_work``) and runs that never finished."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from app.core.database import db

_TIMESTAMP_FORMAT = "%Y-%m-%d %H:%M:%S"


def _stamp(value: datetime) -> str:
    return value.strftime(_TIMESTAMP_FORMAT)


async def remember(kind: str, ticket_id: int, due_at: datetime) -> None:
    changed = await db.execute_rowcount(
        "UPDATE ai_pending_work SET due_at = ? WHERE kind = ? AND ticket_id = ?",
        (_stamp(due_at), kind, ticket_id),
    )
    if changed:
        return
    await db.execute(
        """INSERT INTO ai_pending_work (kind, ticket_id, due_at)
        SELECT ?, ?, ? FROM (SELECT 1 AS one) AS source
        WHERE NOT EXISTS (SELECT 1 FROM ai_pending_work WHERE kind = ? AND ticket_id = ?)""",
        (kind, ticket_id, _stamp(due_at), kind, ticket_id),
    )


async def forget(kind: str, ticket_id: int) -> None:
    await db.execute("DELETE FROM ai_pending_work WHERE kind = ? AND ticket_id = ?", (kind, ticket_id))


async def list_due(before: datetime, *, limit: int) -> list[dict[str, Any]]:
    return await db.fetch_all(
        "SELECT id, kind, ticket_id, due_at FROM ai_pending_work WHERE due_at < ? ORDER BY due_at, id LIMIT ?",
        (_stamp(before), limit),
    )


async def claim(row_id: int, before: datetime) -> bool:
    """Take a due row; only one worker gets it."""

    return bool(
        await db.execute_rowcount("DELETE FROM ai_pending_work WHERE id = ? AND due_at < ?", (row_id, _stamp(before)))
    )


async def tickets_with_unfinished_insights(before: datetime, *, limit: int) -> list[int]:
    rows = await db.fetch_all(
        """SELECT id FROM tickets
        WHERE (ai_summary_status = 'queued' AND ai_summary_updated_at < ?)
           OR (ai_tags_status = 'queued' AND ai_tags_updated_at < ?)
        ORDER BY id DESC LIMIT ?""",
        (_stamp(before), _stamp(before), limit),
    )
    return [int(row["id"]) for row in rows]


async def tickets_with_unfinished_steps(before: datetime, *, limit: int) -> list[int]:
    rows = await db.fetch_all(
        """SELECT id FROM tickets
        WHERE resolution_steps_status = 'queued' AND resolution_steps_updated_at < ?
        ORDER BY id DESC LIMIT ?""",
        (_stamp(before), limit),
    )
    return [int(row["id"]) for row in rows]
