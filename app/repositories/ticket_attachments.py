"""Repository for ticket attachments data access."""
from __future__ import annotations

from typing import Any, Iterable, Sequence

from app.core.database import db
from app.core.logging import log_debug


async def create_attachment(
    ticket_id: int,
    filename: str,
    original_filename: str,
    file_size: int,
    mime_type: str | None,
    access_level: str,
    uploaded_by_user_id: int | None,
    reply_id: int | None = None,
) -> dict[str, Any]:
    """Create a new ticket attachment record."""
    query = """
        INSERT INTO ticket_attachments 
        (ticket_id, filename, original_filename, file_size, mime_type, access_level, uploaded_by_user_id, reply_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """
    params = (ticket_id, filename, original_filename, file_size, mime_type, access_level, uploaded_by_user_id, reply_id)
    attachment_id = await db.execute_returning_lastrowid(query, params)
    
    log_debug(f"Created attachment {attachment_id} for ticket {ticket_id}")
    
    return await get_attachment(attachment_id)


async def get_attachment(attachment_id: int) -> dict[str, Any] | None:
    """Get an attachment by ID."""
    query = """
        SELECT id, ticket_id, filename, original_filename, file_size, 
               mime_type, access_level, uploaded_by_user_id, uploaded_at, reply_id
        FROM ticket_attachments
        WHERE id = ?
    """
    row = await db.fetch_one(query, (attachment_id,))
    return dict(row) if row else None


async def get_attachment_by_filename(ticket_id: int, filename: str) -> dict[str, Any] | None:
    """Get an attachment by ticket ID and filename."""
    query = """
        SELECT id, ticket_id, filename, original_filename, file_size, 
               mime_type, access_level, uploaded_by_user_id, uploaded_at, reply_id
        FROM ticket_attachments
        WHERE ticket_id = ? AND filename = ?
    """
    row = await db.fetch_one(query, (ticket_id, filename))
    return dict(row) if row else None


async def list_attachments(
    ticket_id: int, *, access_levels: Iterable[str] | None = None
) -> list[dict[str, Any]]:
    """List all attachments for a ticket.

    When `access_levels` is provided, results are filtered to the allowed values.
    """
    # When empty, no filtering is applied; when populated, restrict to these levels.
    allowed_access_levels = tuple(access_levels) if access_levels else ()
    query = """
        SELECT id, ticket_id, filename, original_filename, file_size, 
               mime_type, access_level, uploaded_by_user_id, uploaded_at, reply_id
        FROM ticket_attachments
        WHERE ticket_id = ?
    """
    params: list[Any] = [ticket_id]
    if allowed_access_levels:
        placeholders = ",".join("?" for _ in allowed_access_levels)
        query += f" AND access_level IN ({placeholders})"
        params.extend(allowed_access_levels)

    # Keep the most recently added files first everywhere attachments are used.
    # The id provides deterministic ordering when multiple rows share a timestamp.
    query += " ORDER BY uploaded_at DESC, id DESC"

    rows = await db.fetch_all(query, tuple(params))
    return [dict(row) for row in rows]


async def link_to_reply(attachment_ids: Sequence[int], reply_id: int) -> None:
    """Attach existing files to a ticket reply."""
    ids = tuple(int(attachment_id) for attachment_id in attachment_ids)
    if not ids:
        return
    placeholders = ", ".join("?" for _ in ids)
    await db.execute(
        "UPDATE ticket_attachments SET reply_id = ? WHERE id IN (" + placeholders + ")",
        (int(reply_id), *ids),
    )


async def list_reply_attachments(reply_id: int) -> list[dict[str, Any]]:
    """List the files attached to one reply, oldest first."""
    rows = await db.fetch_all(
        """SELECT id, ticket_id, filename, original_filename, file_size,
                  mime_type, access_level, uploaded_by_user_id, uploaded_at, reply_id
           FROM ticket_attachments WHERE reply_id = ? ORDER BY id ASC""",
        (reply_id,),
    )
    return [dict(row) for row in rows]


async def update_attachment(attachment_id: int, **fields) -> None:
    """Update an attachment's fields."""
    if not fields:
        return
    
    set_clauses = [f"{key} = ?" for key in fields.keys()]
    values = list(fields.values())
    values.append(attachment_id)
    
    query = f"""
        UPDATE ticket_attachments
        SET {', '.join(set_clauses)}
        WHERE id = ?
    """  # nosec B608
    
    await db.execute(query, tuple(values))
    log_debug(f"Updated attachment {attachment_id}")


async def delete_attachment(attachment_id: int) -> None:
    """Delete an attachment."""
    query = "DELETE FROM ticket_attachments WHERE id = ?"
    await db.execute(query, (attachment_id,))
    log_debug(f"Deleted attachment {attachment_id}")


async def count_attachments(ticket_id: int) -> int:
    """Count attachments for a ticket."""
    query = "SELECT COUNT(*) as count FROM ticket_attachments WHERE ticket_id = ?"
    row = await db.fetch_one(query, (ticket_id,))
    return row["count"] if row else 0


async def list_all_attachments() -> list[dict[str, Any]]:
    """List attachment records across tickets for super-admin storage cleanup."""
    rows = await db.fetch_all(
        """SELECT id, ticket_id, filename, original_filename, file_size,
                  mime_type, access_level, uploaded_by_user_id, uploaded_at, reply_id
           FROM ticket_attachments ORDER BY id"""
    )
    return [dict(row) for row in rows]
