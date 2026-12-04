"""Ticket booking link tokens (``tickets.booking_token_hash`` / ``booking_token_enc``)."""

from __future__ import annotations

from typing import Any

from app.core.database import db


async def get_token_row(ticket_id: int) -> dict[str, Any] | None:
    row = await db.fetch_one(
        "SELECT booking_token_hash, booking_token_enc FROM tickets WHERE id = %s", (ticket_id,)
    )
    return dict(row) if row else None


async def set_token(ticket_id: int, token_hash: str, token_enc: str) -> None:
    await db.execute(
        "UPDATE tickets SET booking_token_hash = %s, booking_token_enc = %s WHERE id = %s",
        (token_hash, token_enc, ticket_id),
    )


async def set_token_if_missing(ticket_id: int, token_hash: str, token_enc: str) -> None:
    """Store a first token without replacing one another request stored meanwhile."""

    await db.execute(
        "UPDATE tickets SET booking_token_hash = %s, booking_token_enc = %s "
        "WHERE id = %s AND booking_token_hash IS NULL",
        (token_hash, token_enc, ticket_id),
    )


async def ticket_for_hash(token_hash: str) -> dict[str, Any] | None:
    row = await db.fetch_one(
        "SELECT id, ticket_number, subject, status, company_id, requester_id, requester_staff_id, assigned_user_id "
        "FROM tickets WHERE booking_token_hash = %s",
        (token_hash,),
    )
    return dict(row) if row else None
