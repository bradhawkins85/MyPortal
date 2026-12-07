"""Ticket attachments a Custom LLM Prompt action has already sent to the AI."""
from __future__ import annotations

from typing import Iterable

from app.core.database import db


async def list_processed_attachment_ids(prompt_key: str, ticket_id: int) -> set[int]:
    rows = await db.fetch_all(
        "SELECT attachment_id FROM ai_prompt_processed_attachments "
        "WHERE prompt_key = ? AND ticket_id = ?",
        (prompt_key, ticket_id),
    )
    return {int(row["attachment_id"]) for row in rows}


async def mark_processed(
    prompt_key: str, ticket_id: int, attachment_ids: Iterable[int]
) -> None:
    insert = "INSERT OR IGNORE" if db.is_sqlite() else "INSERT IGNORE"
    query = (
        insert
        + " INTO ai_prompt_processed_attachments (prompt_key, ticket_id, attachment_id) "
        "VALUES (?, ?, ?)"
    )
    for attachment_id in dict.fromkeys(int(value) for value in attachment_ids):
        await db.execute(query, (prompt_key, ticket_id, attachment_id))
