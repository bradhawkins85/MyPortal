"""Encrypted SMS message log.

Phone numbers, contact names, message text and errors are encrypted with the
SMS key ring before they reach the database; only the keyed phone fingerprint
is stored for matching. Nothing here writes plaintext.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal

from app.core.database import db
from app.core.phone_utils import phone_match_variants
from app.repositories.phone_contacts import MIN_NUMBER_DIGITS, phone_digits
from app.security.sms_crypto import (
    SMSCryptoNotConfigured,
    decrypt_text,
    encrypt_text,
    phone_fingerprint,
)

Direction = Literal["inbound", "outbound"]
Status = Literal["received", "queued", "sent", "delivered", "failed"]
Source = Literal[
    "sms_gate", "tasker", "automation", "notification", "ticket_reply", "inbox"
]

_SELECT_COLUMNS = (
    "SELECT id, public_id, direction, phone_fingerprint, phone_number_enc, "
    "contact_name_enc, body_enc, media_count, status, error_enc, source, "
    "gateway_message_id, ticket_id, ticket_reply_id, sent_by_user_id, "
    "occurred_at, status_at, created_at, updated_at FROM sms_messages "
)


def _utc_naive(value: datetime | None) -> datetime:
    value = value or datetime.now(timezone.utc)
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


async def create_message(
    *,
    direction: Direction,
    phone_number: str,
    body: str,
    status: Status,
    source: Source,
    contact_name: str | None = None,
    media_count: int = 0,
    gateway_message_id: str | None = None,
    ticket_id: int | None = None,
    ticket_reply_id: int | None = None,
    sent_by_user_id: int | None = None,
    occurred_at: datetime | None = None,
) -> int:
    """Insert an encrypted message and return its row id."""
    if not phone_digits(phone_number):
        raise ValueError("phone_number must contain at least one digit")
    public_id = uuid.uuid4().hex
    fingerprint = phone_fingerprint(phone_number)
    number_enc = encrypt_text(phone_number, purpose="phone_number", record_id=public_id)
    body_enc = encrypt_text(body or "", purpose="body", record_id=public_id)
    name_enc = (
        encrypt_text(contact_name, purpose="contact_name", record_id=public_id)
        if contact_name
        else None
    )
    occurred = _utc_naive(occurred_at)
    now = _utc_naive(None)
    query = (
        "INSERT INTO sms_messages (public_id, direction, phone_fingerprint, "
        "phone_number_enc, contact_name_enc, body_enc, media_count, status, "
        "source, gateway_message_id, ticket_id, ticket_reply_id, "
        "sent_by_user_id, occurred_at, status_at, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
    )
    params = (
        public_id, direction, fingerprint, number_enc, name_enc, body_enc,
        media_count, status, source, gateway_message_id, ticket_id,
        ticket_reply_id, sent_by_user_id, occurred, occurred, now, now,
    )
    return int(await db.execute_returning_lastrowid(query, params))


async def find_by_gateway_message(
    direction: Direction,
    gateway_message_id: str,
    phone_fingerprint: str | None = None,
) -> list[dict[str, Any]]:
    """Rows (still encrypted) for a gateway message id, optionally for one number."""
    query = _SELECT_COLUMNS + "WHERE direction = ? AND gateway_message_id = ?"
    params: tuple[Any, ...] = (direction, gateway_message_id)
    if phone_fingerprint:
        query += " AND phone_fingerprint = ?"
        params += (phone_fingerprint,)
    query += " ORDER BY id ASC"
    rows = await db.fetch_all(query, params)
    return [dict(row) for row in rows]


async def update_status(
    message_id: int,
    *,
    status: Status,
    error: str | None = None,
    gateway_message_id: str | None = None,
    at: datetime | None = None,
) -> None:
    """Record a delivery status change, encrypting any error text."""
    assignments = ["status = ?", "status_at = ?", "updated_at = ?"]
    now = _utc_naive(None)
    params: list[Any] = [status, _utc_naive(at), now]
    if error is not None:
        row = await db.fetch_one(
            "SELECT public_id FROM sms_messages WHERE id = ?", (message_id,)
        )
        if not row:
            return
        assignments.append("error_enc = ?")
        params.append(
            encrypt_text(error, purpose="error", record_id=row["public_id"])
        )
    if gateway_message_id is not None:
        assignments.append("gateway_message_id = ?")
        params.append(gateway_message_id)
    params.append(message_id)
    query = "UPDATE sms_messages SET " + ", ".join(assignments) + " WHERE id = ?"  # nosec B608 - assignments are code literals; values bound
    await db.execute(query, tuple(params))


async def set_media_count(message_id: int, media_count: int) -> None:
    await db.execute(
        "UPDATE sms_messages SET media_count = ? WHERE id = ?",
        (media_count, message_id),
    )


async def link_ticket(
    message_id: int, *, ticket_id: int, ticket_reply_id: int | None
) -> None:
    await db.execute(
        "UPDATE sms_messages SET ticket_id = ?, ticket_reply_id = ? WHERE id = ?",
        (ticket_id, ticket_reply_id, message_id),
    )


def _decrypt_field(row: dict[str, Any], column: str, purpose: str) -> tuple[str | None, bool]:
    token = row.get(column)
    if token is None:
        return None, False
    try:
        return decrypt_text(token, purpose=purpose, record_id=row["public_id"]), False
    except (ValueError, SMSCryptoNotConfigured):
        return None, True


def _decrypt_row(row: dict[str, Any]) -> dict[str, Any]:
    """Decrypt a log row; undecryptable fields become ``None`` with ``decrypt_error``."""
    data = dict(row)
    failed = False
    for column, purpose, key in (
        ("phone_number_enc", "phone_number", "phone_number"),
        ("contact_name_enc", "contact_name", "contact_name"),
        ("body_enc", "body", "body"),
        ("error_enc", "error", "error"),
    ):
        data[key], bad = _decrypt_field(data, column, purpose)
        failed = failed or bad
        data.pop(column, None)
    if failed:
        data["decrypt_error"] = True
    return data


async def get_message(message_id: int) -> dict[str, Any] | None:
    """Fetch one message with decrypted fields.

    A field that cannot be decrypted comes back as ``None`` with
    ``decrypt_error`` set, so rendering a log never fails on one bad row.
    """
    row = await db.fetch_one(_SELECT_COLUMNS + "WHERE id = ?", (message_id,))
    if not row:
        return None
    return _decrypt_row(dict(row))


async def list_ticket_reply_messages(ticket_id: int) -> list[dict[str, Any]]:
    """Outbound messages sent for a ticket's replies, decrypted, oldest first."""
    rows = await db.fetch_all(
        _SELECT_COLUMNS
        + "WHERE direction = ? AND ticket_id = ? AND ticket_reply_id IS NOT NULL "
        "ORDER BY id ASC",
        ("outbound", ticket_id),
    )
    return [_decrypt_row(dict(row)) for row in rows]


SORTS: dict[str, str] = {
    "newest": "occurred_at DESC, id DESC",
    "oldest": "occurred_at ASC, id ASC",
    "status": "status ASC, id DESC",
    "direction": "direction ASC, id DESC",
}
NAME_SCAN_LIMIT = 500
_DIRECTIONS = ("inbound", "outbound")
_STATUSES = ("received", "queued", "sent", "delivered", "failed")


@dataclass(frozen=True)
class MessageFilters:
    direction: Direction | None = None
    status: Status | None = None
    since: datetime | None = None
    until: datetime | None = None
    query: str = ""


@dataclass(frozen=True)
class MessagePage:
    rows: list[dict[str, Any]]
    total: int
    page: int
    page_size: int
    name_scan_capped: bool


def _sort_matches(rows: list[dict[str, Any]], sort: str) -> list[dict[str, Any]]:
    """Order in-memory rows like the matching ``SORTS`` entry."""
    if sort == "oldest":
        return sorted(rows, key=lambda r: (r["occurred_at"], r["id"]))
    if sort == "status":
        by_id = sorted(rows, key=lambda r: r["id"], reverse=True)
        return sorted(by_id, key=lambda r: r["status"])
    if sort == "direction":
        by_id = sorted(rows, key=lambda r: r["id"], reverse=True)
        return sorted(by_id, key=lambda r: r["direction"])
    return sorted(rows, key=lambda r: (r["occurred_at"], r["id"]), reverse=True)


async def list_messages(
    filters: MessageFilters,
    *,
    sort: str = "newest",
    page: int = 1,
    page_size: int = 25,
) -> MessagePage:
    """One page of decrypted messages matching ``filters``.

    A query of digits only (at least six) matches the keyed phone fingerprint.
    Any other query is a case-insensitive contact-name search: the newest
    ``NAME_SCAN_LIMIT`` rows (by ``created_at``, whatever ``sort`` is) that
    match the other filters are decrypted in memory, and the matches are then
    ordered by ``sort``. Encrypted columns are never searched in SQL.
    """
    order_by = SORTS.get(sort, SORTS["newest"])
    page = page if page >= 1 else 1
    page_size = max(1, min(int(page_size), 100))

    clauses: list[str] = []
    params: list[Any] = []
    if filters.direction in _DIRECTIONS:
        clauses.append("direction = ?")
        params.append(filters.direction)
    if filters.status in _STATUSES:
        clauses.append("status = ?")
        params.append(filters.status)
    if filters.since is not None:
        clauses.append("occurred_at >= ?")
        params.append(_utc_naive(filters.since))
    if filters.until is not None:
        clauses.append("occurred_at < ?")
        params.append(_utc_naive(filters.until))

    needle = (filters.query or "").strip()
    name_search = False
    if needle:
        digits = phone_digits(needle)
        if not any(ch.isalpha() for ch in needle) and len(digits) >= MIN_NUMBER_DIGITS:
            fingerprints = sorted({phone_fingerprint(v) for v in phone_match_variants(needle)})
            clauses.append("phone_fingerprint IN (" + ", ".join("?" for _ in fingerprints) + ")")
            params.extend(fingerprints)
        else:
            name_search = True

    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    select = _SELECT_COLUMNS + where + " ORDER BY " + order_by  # nosec B608 - literal fragments and SORTS allowlist; values bound

    if name_search:
        rows = await db.fetch_all(
            _SELECT_COLUMNS + where + " ORDER BY created_at DESC, id DESC LIMIT ?",  # nosec B608 - literal fragments only; values bound
            tuple(params) + (NAME_SCAN_LIMIT,),
        )
        scanned = [dict(row) for row in rows]
        folded = needle.casefold()
        matches = []
        for raw in scanned:
            decoded = _decrypt_row(raw)
            name = decoded.get("contact_name")
            if name and folded in name.casefold():
                matches.append(decoded)
        matches = _sort_matches(matches, sort if sort in SORTS else "newest")
        start = (page - 1) * page_size
        return MessagePage(
            rows=matches[start:start + page_size],
            total=len(matches),
            page=page,
            page_size=page_size,
            name_scan_capped=len(scanned) >= NAME_SCAN_LIMIT,
        )

    count_row = await db.fetch_one(
        "SELECT COUNT(*) AS total FROM sms_messages" + where,  # nosec B608 - WHERE joined from literal fragments; values bound
        tuple(params),
    )
    total = int(count_row["total"]) if count_row else 0
    rows = await db.fetch_all(
        select + " LIMIT ? OFFSET ?",
        tuple(params) + (page_size, (page - 1) * page_size),
    )
    return MessagePage(
        rows=[_decrypt_row(dict(row)) for row in rows],
        total=total,
        page=page,
        page_size=page_size,
        name_scan_capped=False,
    )


CONVERSATION_SCAN_LIMIT = 500
THREAD_LIMIT = 200

_CONVERSATION_SELECT = (
    "SELECT m.id, m.public_id, m.direction, m.phone_fingerprint, m.phone_number_enc, "
    "m.contact_name_enc, m.body_enc, m.media_count, m.status, m.error_enc, m.source, "
    "m.gateway_message_id, m.ticket_id, m.ticket_reply_id, m.sent_by_user_id, "
    "m.occurred_at, m.status_at, m.created_at, m.updated_at FROM sms_messages m "
)


@dataclass(frozen=True)
class ConversationPage:
    rows: list[dict[str, Any]]
    total: int
    page: int
    page_size: int


def fingerprints_for_numbers(numbers: list[str]) -> list[str]:
    """Keyed fingerprints for every spelling of ``numbers`` (sorted, unique)."""
    found: set[str] = set()
    for number in numbers:
        if len(phone_digits(number)) < MIN_NUMBER_DIGITS:
            continue
        found.update(phone_fingerprint(variant) for variant in phone_match_variants(number))
    return sorted(found)


async def list_conversations(
    *,
    fingerprints: list[str] | None = None,
    page: int = 1,
    page_size: int = 50,
) -> ConversationPage:
    """The newest message of each conversation (one per phone number), newest first.

    ``fingerprints`` narrows the list to those numbers; an empty list matches
    nothing. Rows come back decrypted, like ``get_message``.
    """
    page = page if page >= 1 else 1
    page_size = max(1, min(int(page_size), CONVERSATION_SCAN_LIMIT))
    if fingerprints is not None and not fingerprints:
        return ConversationPage(rows=[], total=0, page=page, page_size=page_size)

    params: list[Any] = []
    where = ""
    if fingerprints is not None:
        where = " WHERE phone_fingerprint IN (" + ", ".join("?" for _ in fingerprints) + ")"
        params.extend(fingerprints)

    count_row = await db.fetch_one(
        "SELECT COUNT(DISTINCT phone_fingerprint) AS total FROM sms_messages" + where,  # nosec B608 - literal fragments and generated placeholders; values bound
        tuple(params),
    )
    total = int(count_row["total"]) if count_row else 0
    rows = await db.fetch_all(
        _CONVERSATION_SELECT
        + "JOIN (SELECT MAX(id) AS latest_id FROM sms_messages"  # nosec B608 - literal fragments and generated placeholders; values bound
        + where
        + " GROUP BY phone_fingerprint) latest ON latest.latest_id = m.id "
        "ORDER BY m.occurred_at DESC, m.id DESC LIMIT ? OFFSET ?",
        tuple(params) + (page_size, (page - 1) * page_size),
    )
    return ConversationPage(
        rows=[_decrypt_row(dict(row)) for row in rows],
        total=total,
        page=page,
        page_size=page_size,
    )


async def list_thread(fingerprint: str, *, limit: int = THREAD_LIMIT) -> list[dict[str, Any]]:
    """The latest ``limit`` messages with one phone number, decrypted, oldest first."""
    limit = max(1, min(int(limit), THREAD_LIMIT))
    rows = await db.fetch_all(
        _SELECT_COLUMNS
        + "WHERE phone_fingerprint = ? ORDER BY occurred_at DESC, id DESC LIMIT ?",
        (fingerprint, limit),
    )
    return [_decrypt_row(dict(row)) for row in reversed(list(rows))]
