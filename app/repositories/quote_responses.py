"""Customers' answers to quotes, and the emailed codes that confirm an acceptance.

Every time is naive UTC. Claims that must happen once (taking a try at a code,
using it, accepting the quote) are single statements whose row count says who won.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from app.core.database import db

ACCEPTED = "accepted"
DECLINED = "declined"


async def lock_price(row_id: int, price: Decimal) -> None:
    """Keep the price of a quote line that was saved without one."""
    await db.execute(
        "UPDATE shop_quotes SET unit_price = %s WHERE id = %s AND unit_price IS NULL", (price, row_id)
    )


async def get_response(company_id: int, quote_number: str) -> dict[str, Any] | None:
    row = await db.fetch_one(
        "SELECT * FROM shop_quote_responses WHERE company_id = %s AND quote_number = %s",
        (company_id, quote_number),
    )
    return dict(row) if row else None


async def list_responses(company_id: int) -> dict[str, dict[str, Any]]:
    """A company's answers by quote number."""
    rows = await db.fetch_all("SELECT * FROM shop_quote_responses WHERE company_id = %s", (company_id,))
    return {str(row["quote_number"]): dict(row) for row in rows}


async def claim_accepted(values: dict[str, Any]) -> bool:
    """Record the acceptance. ``False`` when the quote was already accepted."""
    details = (
        values["name"], values["email"], values["staff_id"], values["user_id"], values["po_number"],
        values["total"], values["ip_address"], values["responded_at"],
    )
    quote = (values["company_id"], values["quote_number"])
    changed = await db.execute_rowcount(
        "INSERT IGNORE INTO shop_quote_responses "
        "(response, name, email, staff_id, user_id, po_number, total, ip_address, responded_at, "
        "company_id, quote_number) VALUES ('accepted', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (*details, *quote),
    )
    if changed != 1:
        changed = await db.execute_rowcount(
            "UPDATE shop_quote_responses SET response = 'accepted', name = %s, email = %s, staff_id = %s, "
            "user_id = %s, po_number = %s, total = %s, ip_address = %s, responded_at = %s, reason = NULL "
            "WHERE company_id = %s AND quote_number = %s AND response = 'declined'",
            (*details, *quote),
        )
    if changed != 1:
        return False
    await db.execute(
        "UPDATE shop_quotes SET status = 'accepted', po_number = COALESCE(%s, po_number) "
        "WHERE company_id = %s AND quote_number = %s",
        (values["po_number"], *quote),
    )
    return True


async def record_declined(values: dict[str, Any]) -> bool:
    """Record that the customer declined. ``False`` when they had already answered."""
    quote = (values["company_id"], values["quote_number"])
    changed = await db.execute_rowcount(
        "INSERT IGNORE INTO shop_quote_responses "
        "(response, name, reason, ip_address, responded_at, company_id, quote_number) "
        "VALUES ('declined', %s, %s, %s, %s, %s, %s)",
        (values["name"], values["reason"], values["ip_address"], values["responded_at"], *quote),
    )
    if changed != 1:
        return False
    # An acceptance that lands in between has already set its own status.
    await db.execute(
        "UPDATE shop_quotes SET status = 'declined' "
        "WHERE company_id = %s AND quote_number = %s AND status <> 'accepted'",
        quote,
    )
    return True


async def set_order_number(company_id: int, quote_number: str, order_number: str) -> None:
    await db.execute(
        "UPDATE shop_quote_responses SET order_number = %s WHERE company_id = %s AND quote_number = %s",
        (order_number, company_id, quote_number),
    )


async def count_recent_codes(company_id: int, quote_number: str, since: datetime) -> int:
    row = await db.fetch_one(
        "SELECT COUNT(*) AS total FROM shop_quote_codes "
        "WHERE company_id = %s AND quote_number = %s AND created_at >= %s",
        (company_id, quote_number, since),
    )
    return int((row or {}).get("total") or 0)


async def create_code(values: dict[str, Any]) -> None:
    await db.execute(
        "INSERT INTO shop_quote_codes "
        "(reference, company_id, quote_number, code_hash, eligible, name, email, staff_id, user_id, po_number, "
        "shipping_json, total, created_at, expires_at) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (
            values["reference"], values["company_id"], values["quote_number"], values["code_hash"],
            1 if values["eligible"] else 0, values["name"], values["email"], values["staff_id"],
            values["user_id"], values["po_number"], values["shipping_json"], values["total"],
            values["created_at"], values["expires_at"],
        ),
    )


async def get_code(company_id: int, quote_number: str, reference: str) -> dict[str, Any] | None:
    row = await db.fetch_one(
        "SELECT * FROM shop_quote_codes WHERE reference = %s AND company_id = %s AND quote_number = %s",
        (reference, company_id, quote_number),
    )
    return dict(row) if row else None


async def take_attempt(code_id: int, *, limit: int, now: datetime) -> bool:
    """Count one try at a code. ``False`` once it is used, expired or out of tries."""
    return await db.execute_rowcount(
        "UPDATE shop_quote_codes SET attempts = attempts + 1 "
        "WHERE id = %s AND attempts < %s AND used_at IS NULL AND expires_at > %s",
        (code_id, limit, now),
    ) == 1


async def set_code_total(code_id: int, total: Decimal) -> None:
    await db.execute("UPDATE shop_quote_codes SET total = %s WHERE id = %s", (total, code_id))


async def mark_used(code_id: int, now: datetime) -> bool:
    return await db.execute_rowcount(
        "UPDATE shop_quote_codes SET used_at = %s WHERE id = %s AND used_at IS NULL", (now, code_id)
    ) == 1


async def purge_codes(before: datetime) -> None:
    """Forget codes, and the details typed with them, that expired before this time."""
    await db.execute("DELETE FROM shop_quote_codes WHERE expires_at < %s", (before,))


async def delete_for_quote(company_id: int, quote_number: str) -> None:
    await db.execute(
        "DELETE FROM shop_quote_codes WHERE company_id = %s AND quote_number = %s", (company_id, quote_number)
    )
    await db.execute(
        "DELETE FROM shop_quote_responses WHERE company_id = %s AND quote_number = %s", (company_id, quote_number)
    )
