"""Repository for managing billed time entries in Xero."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from app.core.database import db


async def create_billed_time_entry(
    *,
    ticket_id: int,
    reply_id: int | None = None,
    call_recording_id: int | None = None,
    xero_invoice_number: str,
    minutes_billed: int,
    labour_type_id: int | None = None,
) -> dict[str, Any] | None:
    """Record time on a reply or a call recording as billed to prevent duplicate billing."""
    if (reply_id is None) == (call_recording_id is None):
        raise ValueError("Provide either a reply or a call recording")
    entry_id = await db.execute_returning_lastrowid(
        """
        INSERT INTO ticket_billed_time_entries
            (ticket_id, reply_id, call_recording_id, xero_invoice_number, minutes_billed, labour_type_id)
        VALUES (%s, %s, %s, %s, %s, %s)
        """,
        (ticket_id, reply_id, call_recording_id, xero_invoice_number, minutes_billed, labour_type_id),
    )
    if entry_id:
        row = await db.fetch_one(
            "SELECT * FROM ticket_billed_time_entries WHERE id = %s", (entry_id,)
        )
        if row:
            return dict(row)
    return None


async def get_unbilled_reply_ids(ticket_id: int) -> set[int]:
    """Get unbilled billable reply IDs, including internal ticket notes."""
    rows = await db.fetch_all(
        """
        SELECT tr.id
        FROM ticket_replies tr
        WHERE tr.ticket_id = %s
          AND tr.is_billable = 1
          AND tr.minutes_spent IS NOT NULL
          AND tr.minutes_spent > 0
          AND NOT EXISTS (
              SELECT 1 FROM ticket_billed_time_entries bte
              WHERE bte.reply_id = tr.id
          )
        """,
        (ticket_id,),
    )
    return {int(row["id"]) for row in rows}


async def list_unbilled_call_recordings(ticket_id: int) -> list[dict[str, Any]]:
    """Return a ticket's billable call recording time that is not on an invoice yet.

    An invoiced ticket accepts no more time, so its recordings are left out.
    That also keeps calls on tickets invoiced before recordings were billed from
    appearing on a new invoice. Un-billing the ticket makes them billable again.
    """
    rows = await db.fetch_all(
        """
        SELECT cr.id, cr.minutes_spent, cr.is_billable, cr.labour_type_id,
               lt.name AS labour_type_name, lt.code AS labour_type_code, lt.rate AS labour_type_rate
        FROM call_recordings cr
        INNER JOIN tickets t ON t.id = cr.linked_ticket_id
        LEFT JOIN ticket_labour_types lt ON lt.id = cr.labour_type_id
        WHERE cr.linked_ticket_id = %s
          AND cr.is_billable = 1
          AND cr.minutes_spent > 0
          AND COALESCE(TRIM(t.xero_invoice_number), '') = ''
          AND NOT EXISTS (
              SELECT 1 FROM ticket_billed_time_entries bte
              WHERE bte.call_recording_id = cr.id
          )
        ORDER BY cr.call_date ASC, cr.id ASC
        """,
        (ticket_id,),
    )
    return [dict(row) for row in rows]


async def mark_replies_billed(
    reply_ids: list[int],
    *,
    xero_invoice_number: str,
    billed_at: datetime,
) -> int:
    """Record multiple billable replies as billed and return the inserted count."""
    clean_ids = sorted({int(reply_id) for reply_id in reply_ids if reply_id})
    if not clean_ids:
        return 0
    placeholders = ", ".join(["%s"] * len(clean_ids))
    rows = await db.fetch_all(
        f"""
        SELECT tr.ticket_id, tr.id AS reply_id, tr.minutes_spent, tr.labour_type_id
        FROM ticket_replies tr
        WHERE tr.id IN ({placeholders})
          AND tr.is_billable = 1
          AND tr.minutes_spent IS NOT NULL
          AND tr.minutes_spent > 0
          AND NOT EXISTS (
              SELECT 1 FROM ticket_billed_time_entries bte
              WHERE bte.reply_id = tr.id
          )
        """,  # nosec B608
        tuple(clean_ids),
    )
    inserted = 0
    for row in rows:
        await db.execute(
            """
            INSERT INTO ticket_billed_time_entries
                (ticket_id, reply_id, xero_invoice_number, billed_at, minutes_billed, labour_type_id)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (
                row["ticket_id"],
                row["reply_id"],
                xero_invoice_number,
                billed_at,
                row["minutes_spent"],
                row.get("labour_type_id"),
            ),
        )
        inserted += 1
    return inserted


async def is_reply_billed(reply_id: int) -> bool:
    """Check if a reply has already been billed."""
    row = await db.fetch_one(
        "SELECT id FROM ticket_billed_time_entries WHERE reply_id = %s LIMIT 1",
        (reply_id,),
    )
    return row is not None


async def get_billed_entries_by_ticket(ticket_id: int) -> list[dict[str, Any]]:
    """Get all billed time entries for a ticket."""
    rows = await db.fetch_all(
        """
        SELECT bte.*, tr.minutes_spent, tr.author_id
        FROM ticket_billed_time_entries bte
        LEFT JOIN ticket_replies tr ON tr.id = bte.reply_id
        WHERE bte.ticket_id = %s
        ORDER BY bte.billed_at DESC
        """,
        (ticket_id,),
    )
    return [dict(row) for row in rows]


async def get_billed_entries_by_invoice(xero_invoice_number: str) -> list[dict[str, Any]]:
    """Get all billed time entries for a specific Xero invoice."""
    rows = await db.fetch_all(
        """
        SELECT bte.*, tr.minutes_spent, tr.author_id
        FROM ticket_billed_time_entries bte
        LEFT JOIN ticket_replies tr ON tr.id = bte.reply_id
        WHERE bte.xero_invoice_number = %s
        ORDER BY bte.billed_at DESC
        """,
        (xero_invoice_number,),
    )
    return [dict(row) for row in rows]


async def rename_invoice_number(
    company_id: int,
    old_invoice_number: str,
    new_invoice_number: str,
) -> None:
    """Update billed time entries to reference the new invoice number for one company."""
    await db.execute(
        """
        UPDATE ticket_billed_time_entries bte
        INNER JOIN tickets t ON t.id = bte.ticket_id
        SET bte.xero_invoice_number = %s
        WHERE bte.xero_invoice_number = %s
          AND t.company_id = %s
        """,
        (new_invoice_number, old_invoice_number, company_id),
    )


async def delete_entries_for_tickets(ticket_ids: list[int]) -> int:
    """Delete billed-time markers for the supplied tickets and return affected rows."""
    clean_ids = sorted({int(ticket_id) for ticket_id in ticket_ids if ticket_id})
    if not clean_ids:
        return 0
    placeholders = ", ".join(["%s"] * len(clean_ids))
    return await db.execute_rowcount(
        f"DELETE FROM ticket_billed_time_entries WHERE ticket_id IN ({placeholders})",  # nosec B608
        tuple(clean_ids),
    )


async def delete_entries_for_replies(reply_ids: list[int]) -> int:
    """Delete billed-time markers for the supplied replies and return affected rows."""
    clean_ids = sorted({int(reply_id) for reply_id in reply_ids if reply_id})
    if not clean_ids:
        return 0
    placeholders = ", ".join(["%s"] * len(clean_ids))
    return await db.execute_rowcount(
        f"DELETE FROM ticket_billed_time_entries WHERE reply_id IN ({placeholders})",  # nosec B608
        tuple(clean_ids),
    )


async def delete_entries_for_call_recordings(recording_ids: list[int]) -> int:
    """Delete billed-time markers for the supplied call recordings and return affected rows."""
    clean_ids = sorted({int(recording_id) for recording_id in recording_ids if recording_id})
    if not clean_ids:
        return 0
    placeholders = ", ".join(["%s"] * len(clean_ids))
    return await db.execute_rowcount(
        f"DELETE FROM ticket_billed_time_entries WHERE call_recording_id IN ({placeholders})",  # nosec B608
        tuple(clean_ids),
    )
