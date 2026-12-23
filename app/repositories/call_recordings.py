from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from app.core.database import db
from app.core.phone_utils import normalize_to_e164
from app.repositories import phone_contacts
from app.services.transcript_redaction import contains_redactions, redact_sensitive_text


async def _get_default_labour_type_id() -> int | None:
    row = await db.fetch_one(
        """
        SELECT id
        FROM ticket_labour_types
        WHERE is_default = 1
        LIMIT 1
        """,
        (),
    )
    if not row:
        return None
    try:
        return int(row.get("id"))
    except (AttributeError, TypeError, ValueError):
        return None


def _ensure_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _coerce_datetime(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return _ensure_utc(value).replace(tzinfo=None)
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        for fmt in ("%Y-%m-%d", "%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"):
            try:
                parsed = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
        else:
            return None
    return _ensure_utc(parsed).replace(tzinfo=None)


def _parse_ai_summary(value: Any) -> dict[str, Any] | None:
    """Decode the stored AI summary JSON; anything unreadable is treated as missing."""
    if isinstance(value, dict):
        return value
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", errors="replace")
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = json.loads(value)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _parse_participant_names(value: Any) -> list[dict[str, str]] | None:
    """Decode the stored participant names JSON; anything unreadable is treated as missing."""
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", errors="replace")
    if isinstance(value, str):
        if not value.strip():
            return None
        try:
            value = json.loads(value)
        except ValueError:
            return None
    if not isinstance(value, list):
        return None
    return [
        {
            "name": str(item.get("name") or ""),
            "role": str(item.get("role") or "unknown"),
            "organisation": str(item.get("organisation") or ""),
        }
        for item in value
        if isinstance(item, dict) and item.get("name")
    ]


def _map_recording_row(row: dict[str, Any]) -> dict[str, Any]:
    """Map database row to recording dict with proper type conversions."""
    mapped = dict(row)

    # Redact on read too, so a transcript shown anywhere (ticket page, Call
    # Recordings, API) never exposes details saved before redaction existed.
    for field in ("transcription", "ai_summary", "ai_match_reason", "ai_should_create_ticket_reason"):
        if isinstance(mapped.get(field), str):
            mapped[field] = redact_sensitive_text(mapped[field])
    if "transcription" in mapped:
        mapped["transcription_redacted"] = bool(mapped.get("transcription_redacted")) or contains_redactions(
            mapped["transcription"]
        )

    # Convert datetime fields
    if "call_date" in mapped and mapped["call_date"]:
        mapped["call_date"] = _coerce_datetime(mapped["call_date"])
    if "created_at" in mapped and mapped["created_at"]:
        mapped["created_at"] = _coerce_datetime(mapped["created_at"])
    if "updated_at" in mapped and mapped["updated_at"]:
        mapped["updated_at"] = _coerce_datetime(mapped["updated_at"])
    if mapped.get("ai_matched_at"):
        mapped["ai_matched_at"] = _coerce_datetime(mapped["ai_matched_at"])
    if mapped.get("ai_summary_updated_at"):
        mapped["ai_summary_updated_at"] = _coerce_datetime(mapped["ai_summary_updated_at"])
    if mapped.get("ai_should_create_ticket_at"):
        mapped["ai_should_create_ticket_at"] = _coerce_datetime(mapped["ai_should_create_ticket_at"])
    if mapped.get("ai_participant_names_at"):
        mapped["ai_participant_names_at"] = _coerce_datetime(mapped["ai_participant_names_at"])
    if "ai_participant_names" in mapped:
        mapped["ai_participant_names"] = _parse_participant_names(mapped["ai_participant_names"])
    if mapped.get("ai_should_create_ticket") is not None:
        mapped["ai_should_create_ticket"] = bool(int(mapped["ai_should_create_ticket"]))
    if "ai_summary" in mapped:
        mapped["ai_summary"] = _parse_ai_summary(mapped["ai_summary"])
    
    # Convert int fields
    for field in ["id", "caller_staff_id", "callee_staff_id", "duration_seconds", "linked_ticket_id", "ai_matched_ticket_id", "minutes_spent", "labour_type_id"]:
        if field in mapped and mapped[field] is not None:
            mapped[field] = int(mapped[field])
    
    # Convert boolean fields
    if "is_billable" in mapped:
        mapped["is_billable"] = bool(mapped["is_billable"])
    if "transcription_redacted" in mapped:
        mapped["transcription_redacted"] = bool(mapped["transcription_redacted"])
    
    return mapped


async def list_call_recordings(
    *,
    limit: int = 100,
    offset: int = 0,
    search: str | None = None,
    transcription_status: str | None = None,
    linked_ticket_id: int | None = None,
    should_create_ticket: bool | None = None,
) -> list[dict[str, Any]]:
    """List call recordings with optional filtering."""
    conditions: list[str] = []
    params: list[Any] = []
    
    if search:
        conditions.append(
            "(cr.file_name LIKE %s OR cr.phone_number LIKE %s "
            "OR cs.first_name LIKE %s OR cs.last_name LIKE %s "
            "OR ce.first_name LIKE %s OR ce.last_name LIKE %s "
            "OR cr.ai_participant_names LIKE %s)"
        )
        search_pattern = f"%{search}%"
        params.extend([search_pattern] * 7)
    
    if transcription_status:
        conditions.append("cr.transcription_status = %s")
        params.append(transcription_status)
    
    if linked_ticket_id is not None:
        if linked_ticket_id == 0:
            conditions.append("cr.linked_ticket_id IS NULL")
        else:
            conditions.append("cr.linked_ticket_id = %s")
            params.append(linked_ticket_id)

    if should_create_ticket is not None:
        if should_create_ticket:
            conditions.append("cr.linked_ticket_id IS NULL AND cr.ai_should_create_ticket = 1")
        else:
            conditions.append("cr.ai_should_create_ticket = 0")
    
    where_clause = " AND ".join(conditions) if conditions else "1=1"
    
    sql = f"""
        SELECT 
            cr.*,
            cs.first_name AS caller_first_name,
            cs.last_name AS caller_last_name,
            cs.email AS caller_email,
            ce.first_name AS callee_first_name,
            ce.last_name AS callee_last_name,
            ce.email AS callee_email,
            COALESCE(t.ticket_number, t.id) AS linked_ticket_number,
            t.subject AS linked_ticket_subject,
            COALESCE(amt.ticket_number, amt.id) AS ai_matched_ticket_number,
            lt.name AS labour_type_name,
            lt.code AS labour_type_code
        FROM call_recordings cr
        LEFT JOIN staff cs ON cr.caller_staff_id = cs.id
        LEFT JOIN staff ce ON cr.callee_staff_id = ce.id
        LEFT JOIN tickets t ON cr.linked_ticket_id = t.id
        LEFT JOIN tickets amt ON cr.ai_matched_ticket_id = amt.id
        LEFT JOIN ticket_labour_types lt ON cr.labour_type_id = lt.id
        WHERE {where_clause}
        ORDER BY cr.call_date DESC
        LIMIT %s OFFSET %s
    """  # nosec B608
    
    params.extend([limit, offset])
    rows = await db.fetch_all(sql, tuple(params))
    return [_map_recording_row(row) for row in rows]


async def count_call_recordings(
    *,
    search: str | None = None,
    transcription_status: str | None = None,
    linked_ticket_id: int | None = None,
    should_create_ticket: bool | None = None,
) -> int:
    """Count call recordings with optional filtering."""
    conditions: list[str] = []
    params: list[Any] = []
    
    if search:
        conditions.append(
            "(cr.file_name LIKE %s OR cr.phone_number LIKE %s "
            "OR cs.first_name LIKE %s OR cs.last_name LIKE %s "
            "OR ce.first_name LIKE %s OR ce.last_name LIKE %s "
            "OR cr.ai_participant_names LIKE %s)"
        )
        search_pattern = f"%{search}%"
        params.extend([search_pattern] * 7)
    
    if transcription_status:
        conditions.append("cr.transcription_status = %s")
        params.append(transcription_status)
    
    if linked_ticket_id is not None:
        if linked_ticket_id == 0:
            conditions.append("cr.linked_ticket_id IS NULL")
        else:
            conditions.append("cr.linked_ticket_id = %s")
            params.append(linked_ticket_id)

    if should_create_ticket is not None:
        if should_create_ticket:
            conditions.append("cr.linked_ticket_id IS NULL AND cr.ai_should_create_ticket = 1")
        else:
            conditions.append("cr.ai_should_create_ticket = 0")
    
    where_clause = " AND ".join(conditions) if conditions else "1=1"
    
    sql = f"""
        SELECT COUNT(*) AS count
        FROM call_recordings cr
        LEFT JOIN staff cs ON cr.caller_staff_id = cs.id
        LEFT JOIN staff ce ON cr.callee_staff_id = ce.id
        WHERE {where_clause}
    """  # nosec B608
    
    row = await db.fetch_one(sql, tuple(params))
    return int(row["count"]) if row else 0


async def summarize_transcription_statuses(
    *,
    search: str | None = None,
    linked_ticket_id: int | None = None,
) -> dict[str, int]:
    """Return a breakdown of call recordings by transcription status."""

    conditions: list[str] = []
    params: list[Any] = []

    if search:
        conditions.append(
            "(cr.file_name LIKE %s OR cr.phone_number LIKE %s "
            "OR cs.first_name LIKE %s OR cs.last_name LIKE %s "
            "OR ce.first_name LIKE %s OR ce.last_name LIKE %s "
            "OR cr.ai_participant_names LIKE %s)"
        )
        search_pattern = f"%{search}%"
        params.extend([search_pattern] * 7)

    if linked_ticket_id is not None:
        if linked_ticket_id == 0:
            conditions.append("cr.linked_ticket_id IS NULL")
        else:
            conditions.append("cr.linked_ticket_id = %s")
            params.append(linked_ticket_id)

    where_clause = " AND ".join(conditions) if conditions else "1=1"

    sql = f"""
        SELECT
            COALESCE(NULLIF(TRIM(cr.transcription_status), ''), 'unknown') AS status,
            COUNT(*) AS count
        FROM call_recordings cr
        LEFT JOIN staff cs ON cr.caller_staff_id = cs.id
        LEFT JOIN staff ce ON cr.callee_staff_id = ce.id
        WHERE {where_clause}
        GROUP BY COALESCE(NULLIF(TRIM(cr.transcription_status), ''), 'unknown')
    """  # nosec B608

    rows = await db.fetch_all(sql, tuple(params))

    summary: dict[str, int] = {
        "pending": 0,
        "processing": 0,
        "completed": 0,
        "failed": 0,
        "unknown": 0,
    }

    for row in rows:
        status = (row.get("status") or "unknown").strip().lower()
        count = int(row.get("count", 0))
        key = status if status in summary else "unknown"
        summary[key] += count

    total = sum(summary.values())
    summary["total"] = total
    return summary


async def get_call_recording_by_id(recording_id: int) -> dict[str, Any] | None:
    """Get a single call recording by ID."""
    sql = """
        SELECT
            cr.*,
            cs.first_name AS caller_first_name,
            cs.last_name AS caller_last_name,
            cs.email AS caller_email,
            ce.first_name AS callee_first_name,
            ce.last_name AS callee_last_name,
            ce.email AS callee_email,
            COALESCE(t.ticket_number, t.id) AS linked_ticket_number,
            t.subject AS linked_ticket_subject,
            COALESCE(amt.ticket_number, amt.id) AS ai_matched_ticket_number,
            lt.name AS labour_type_name,
            lt.code AS labour_type_code
        FROM call_recordings cr
        LEFT JOIN staff cs ON cr.caller_staff_id = cs.id
        LEFT JOIN staff ce ON cr.callee_staff_id = ce.id
        LEFT JOIN tickets t ON cr.linked_ticket_id = t.id
        LEFT JOIN tickets amt ON cr.ai_matched_ticket_id = amt.id
        LEFT JOIN ticket_labour_types lt ON cr.labour_type_id = lt.id
        WHERE cr.id = %s
    """
    row = await db.fetch_one(sql, (recording_id,))
    return _map_recording_row(row) if row else None


async def get_call_recording_by_file_path(file_path: str) -> dict[str, Any] | None:
    """Return the call recording matching a file path, if it exists."""
    sql = """
        SELECT
            cr.*,
            cs.first_name AS caller_first_name,
            cs.last_name AS caller_last_name,
            cs.email AS caller_email,
            ce.first_name AS callee_first_name,
            ce.last_name AS callee_last_name,
            ce.email AS callee_email,
            COALESCE(t.ticket_number, t.id) AS linked_ticket_number,
            t.subject AS linked_ticket_subject,
            COALESCE(amt.ticket_number, amt.id) AS ai_matched_ticket_number,
            lt.name AS labour_type_name,
            lt.code AS labour_type_code
        FROM call_recordings cr
        LEFT JOIN staff cs ON cr.caller_staff_id = cs.id
        LEFT JOIN staff ce ON cr.callee_staff_id = ce.id
        LEFT JOIN tickets t ON cr.linked_ticket_id = t.id
        LEFT JOIN tickets amt ON cr.ai_matched_ticket_id = amt.id
        LEFT JOIN ticket_labour_types lt ON cr.labour_type_id = lt.id
        WHERE cr.file_path = %s
        LIMIT 1
    """
    row = await db.fetch_one(sql, (file_path,))
    return _map_recording_row(row) if row else None


async def create_call_recording(
    *,
    file_path: str,
    file_name: str,
    phone_number: str | None = None,
    caller_number: str | None = None,  # Deprecated, for backward compatibility
    callee_number: str | None = None,  # Deprecated, for backward compatibility
    call_date: datetime,
    duration_seconds: int | None = None,
    transcription: str | None = None,
    transcription_status: str = "pending",
) -> dict[str, Any]:
    """Create a new call recording."""
    # Use phone_number if provided, otherwise fall back to caller_number for backward compatibility
    if phone_number is None:
        phone_number = caller_number or callee_number
    
    # Lookup staff by phone number
    staff_id = None
    if phone_number:
        staff_id = await _lookup_staff_by_phone(phone_number)
    
    redacted_transcription = redact_sensitive_text(transcription)
    recording_id = await db.execute_returning_lastrowid(
        """
        INSERT INTO call_recordings (
            file_path, file_name, phone_number,
            caller_staff_id, callee_staff_id, call_date, duration_seconds,
            transcription, transcription_status, transcription_redacted
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            file_path,
            file_name,
            phone_number,
            staff_id,  # Use as caller_staff_id for now
            None,  # callee_staff_id deprecated
            _coerce_datetime(call_date),
            duration_seconds,
            redacted_transcription,
            transcription_status,
            1 if contains_redactions(redacted_transcription) else 0,
        ),
    )
    if not recording_id:
        raise RuntimeError("Failed to create call recording")
    created = await db.fetch_one("SELECT * FROM call_recordings WHERE id = %s", (recording_id,))
    if not created:
        raise RuntimeError("Failed to retrieve created call recording")
    return _map_recording_row(created)


async def update_call_recording(
    recording_id: int,
    *,
    transcription: str | None = None,
    transcription_status: str | None = None,
    linked_ticket_id: int | None = None,
    minutes_spent: int | None = None,
    is_billable: bool | None = None,
    labour_type_id: int | None = None,
) -> dict[str, Any]:
    """Update an existing call recording."""
    updates: list[str] = []
    params: list[Any] = []
    
    if transcription is not None:
        redacted_transcription = redact_sensitive_text(transcription)
        updates.append("transcription = %s")
        params.append(redacted_transcription)
        updates.append("transcription_redacted = %s")
        params.append(1 if contains_redactions(redacted_transcription) else 0)
    
    if transcription_status is not None:
        updates.append("transcription_status = %s")
        params.append(transcription_status)
    
    if linked_ticket_id is not None:
        updates.append("linked_ticket_id = %s")
        params.append(linked_ticket_id)
    
    if minutes_spent is not None:
        updates.append("minutes_spent = %s")
        params.append(minutes_spent)
    
    if is_billable is not None:
        updates.append("is_billable = %s")
        params.append(1 if is_billable else 0)
    
    if labour_type_id is not None:
        updates.append("labour_type_id = %s")
        params.append(labour_type_id)
    elif minutes_spent is not None and minutes_spent > 0:
        default_labour_type_id = await _get_default_labour_type_id()
        if default_labour_type_id is not None:
            updates.append("labour_type_id = %s")
            params.append(default_labour_type_id)
    
    if not updates:
        # No updates to perform
        return await get_call_recording_by_id(recording_id)
    
    params.append(recording_id)
    sql = f"UPDATE call_recordings SET {', '.join(updates)} WHERE id = %s"  # nosec B608
    await db.execute(sql, tuple(params))
    
    updated = await get_call_recording_by_id(recording_id)
    if not updated:
        raise ValueError("Call recording not found after update")
    return updated


async def force_update_call_recording(
    recording_id: int,
    *,
    file_name: str | None = None,
    phone_number: str | None = None,
    caller_staff_id: int | None = None,
    call_date: datetime | None = None,
    duration_seconds: int | None = None,
    transcription: str | None = None,
    transcription_status: str | None = None,
) -> dict[str, Any]:
    """
    Force update call recording metadata from filesystem.
    This updates file-related fields while preserving ticket linkages and labour fields.
    """
    updates: list[str] = []
    params: list[Any] = []
    
    if file_name is not None:
        updates.append("file_name = %s")
        params.append(file_name)
    
    if phone_number is not None:
        updates.append("phone_number = %s")
        params.append(phone_number)
    
    if caller_staff_id is not None:
        updates.append("caller_staff_id = %s")
        params.append(caller_staff_id)
    
    if call_date is not None:
        updates.append("call_date = %s")
        params.append(_coerce_datetime(call_date))
    
    if duration_seconds is not None:
        updates.append("duration_seconds = %s")
        params.append(duration_seconds)
    
    if transcription is not None:
        redacted_transcription = redact_sensitive_text(transcription)
        updates.append("transcription = %s")
        params.append(redacted_transcription)
        updates.append("transcription_redacted = %s")
        params.append(1 if contains_redactions(redacted_transcription) else 0)
    
    if transcription_status is not None:
        updates.append("transcription_status = %s")
        params.append(transcription_status)
    
    if not updates:
        # No updates to perform
        return await get_call_recording_by_id(recording_id)
    
    params.append(recording_id)
    sql = f"UPDATE call_recordings SET {', '.join(updates)} WHERE id = %s"  # nosec B608
    await db.execute(sql, tuple(params))
    
    updated = await get_call_recording_by_id(recording_id)
    if not updated:
        raise ValueError("Call recording not found after update")
    return updated


async def delete_call_recording(recording_id: int) -> None:
    """Delete a call recording."""
    await db.execute("DELETE FROM call_recordings WHERE id = %s", (recording_id,))


async def link_recording_to_ticket(recording_id: int, ticket_id: int) -> dict[str, Any]:
    """Link a call recording to a ticket."""
    return await update_call_recording(recording_id, linked_ticket_id=ticket_id)


async def remove_recording_from_ticket(recording_id: int, ticket_id: int) -> bool:
    """Remove a history entry while preserving the underlying recording."""
    affected = await db.execute_rowcount(
        "UPDATE call_recordings SET linked_ticket_id = NULL "
        "WHERE id = %s AND linked_ticket_id = %s",
        (recording_id, ticket_id),
    )
    return bool(affected)


async def unlink_recording_from_ticket(recording_id: int) -> dict[str, Any]:
    """Unlink a call recording from its ticket."""
    await db.execute(
        "UPDATE call_recordings SET linked_ticket_id = NULL WHERE id = %s",
        (recording_id,)
    )
    updated = await get_call_recording_by_id(recording_id)
    if not updated:
        raise ValueError("Call recording not found after unlink")
    return updated


async def list_ticket_call_recordings(ticket_id: int) -> list[dict[str, Any]]:
    """List all call recordings linked to a specific ticket."""
    sql = """
        SELECT
            cr.*,
            cs.first_name AS caller_first_name,
            cs.last_name AS caller_last_name,
            cs.email AS caller_email,
            ce.first_name AS callee_first_name,
            ce.last_name AS callee_last_name,
            ce.email AS callee_email,
            lt.name AS labour_type_name,
            lt.code AS labour_type_code
        FROM call_recordings cr
        LEFT JOIN staff cs ON cr.caller_staff_id = cs.id
        LEFT JOIN staff ce ON cr.callee_staff_id = ce.id
        LEFT JOIN ticket_labour_types lt ON cr.labour_type_id = lt.id
        WHERE cr.linked_ticket_id = %s
        ORDER BY cr.call_date ASC
    """
    rows = await db.fetch_all(sql, (ticket_id,))
    return [_map_recording_row(row) for row in rows]


async def lookup_staff_by_phone(phone_number: str) -> int | None:
    """
    Look up staff member by phone number.
    
    Normalizes the phone number to E.164 format before attempting to match.
    Falls back to partial matching if E.164 normalization fails.
    """
    # Normalize to E.164 format first
    e164_number = normalize_to_e164(phone_number)
    
    # Try exact match with E.164 format
    if e164_number:
        row = await db.fetch_one(
            "SELECT id FROM staff WHERE mobile_phone = %s LIMIT 1",
            (e164_number,)
        )
        if row:
            return int(row["id"])
    
    # Try exact match with original format
    row = await db.fetch_one(
        "SELECT id FROM staff WHERE mobile_phone = %s LIMIT 1",
        (phone_number,)
    )
    if row:
        return int(row["id"])
    
    # Fallback: normalize by removing common separators
    normalized = "".join(c for c in phone_number if c.isdigit() or c == "+")
    
    # Try normalized match
    if normalized != phone_number:
        row = await db.fetch_one(
            "SELECT id FROM staff WHERE mobile_phone = %s LIMIT 1",
            (normalized,)
        )
        if row:
            return int(row["id"])
    
    # Compare on digits alone so +61400000000 matches 0400 000 000.
    staff = await phone_contacts.find_staff_by_phone(phone_number, include_landline=False)
    if staff:
        return int(staff["id"])

    return None


# Keep the private version for backward compatibility
_lookup_staff_by_phone = lookup_staff_by_phone


async def lookup_staff_contact_by_phone(phone_number: str) -> int | None:
    """Find the staff contact for a caller's number on mobile or landline.

    Tries :func:`lookup_staff_by_phone` first, then exact landline matches,
    then compares digits alone so that ``61407638672``,
    ``+61 407 638 672`` and ``0407 638 672`` all match.
    """
    staff_id = await lookup_staff_by_phone(phone_number)
    if staff_id:
        return staff_id

    candidates = [value for value in (normalize_to_e164(phone_number), phone_number) if value]
    for candidate in candidates:
        row = await db.fetch_one(
            "SELECT id FROM staff WHERE landline_phone = %s ORDER BY id ASC LIMIT 1",
            (candidate,),
        )
        if row:
            return int(row["id"])

    staff = await phone_contacts.find_staff_by_phone(phone_number, include_landline=True)
    return int(staff["id"]) if staff else None


async def set_ai_match_result(
    recording_id: int,
    *,
    status: str,
    reason: str | None = None,
    ticket_id: int | None = None,
) -> None:
    """Record the outcome of automatic AI ticket matching for a recording.

    ``ticket_id`` is kept separately from ``linked_ticket_id`` so the ticket the
    AI filed the call into stays visible after the link is cleared.
    """
    await db.execute(
        "UPDATE call_recordings SET ai_match_status = %s, ai_match_reason = %s, "
        "ai_matched_ticket_id = %s, ai_matched_at = UTC_TIMESTAMP() WHERE id = %s",
        (status, (reason or "")[:500] or None, ticket_id, recording_id),
    )


async def set_ai_summary(
    recording_id: int,
    *,
    status: str | None,
    summary: dict[str, Any] | None = None,
) -> None:
    """Store the AI call summary and its status.

    ``status`` is "completed", "failed" or "skipped"; ``None`` clears the
    summary so the backfill writes it again.
    """
    await db.execute(
        "UPDATE call_recordings SET ai_summary = %s, ai_summary_status = %s, "
        "ai_summary_updated_at = UTC_TIMESTAMP() WHERE id = %s",
        (json.dumps(summary) if summary is not None else None, status, recording_id),
    )


async def list_recordings_needing_ai_summary(limit: int = 1) -> list[dict[str, Any]]:
    """Transcribed recordings that have never been summarised, newest call first."""
    rows = await db.fetch_all(
        "SELECT id FROM call_recordings "
        "WHERE transcription_status = 'completed' AND ai_summary_status IS NULL "
        "AND transcription IS NOT NULL AND transcription <> '' "
        "ORDER BY call_date DESC LIMIT %s",
        (limit,),
    )
    return [{"id": int(row["id"])} for row in rows]


async def set_should_create_ticket(
    recording_id: int,
    *,
    should_create: bool | None,
    reason: str | None = None,
) -> None:
    """Record whether the AI thinks an unlinked call should become a ticket.

    ``None`` records that the call was looked at but no answer could be given
    (for example a party opted out of AI processing), so it is not retried.
    """
    await db.execute(
        "UPDATE call_recordings SET ai_should_create_ticket = %s, "
        "ai_should_create_ticket_reason = %s, ai_should_create_ticket_at = UTC_TIMESTAMP() "
        "WHERE id = %s",
        (
            None if should_create is None else int(bool(should_create)),
            (reason or "")[:500] or None,
            recording_id,
        ),
    )


async def list_recordings_needing_ticket_assessment(limit: int = 1) -> list[dict[str, Any]]:
    """Unlinked transcribed calls the AI could not file and has not assessed, newest first."""
    rows = await db.fetch_all(
        "SELECT id FROM call_recordings "
        "WHERE transcription_status = 'completed' AND linked_ticket_id IS NULL "
        "AND ai_match_status IN ('no_match', 'no_candidates') "
        "AND ai_should_create_ticket_at IS NULL "
        "AND transcription IS NOT NULL AND transcription <> '' "
        "ORDER BY call_date DESC LIMIT %s",
        (limit,),
    )
    return [{"id": int(row["id"])} for row in rows]


async def set_participant_names(
    recording_id: int,
    *,
    status: str | None,
    people: list[dict[str, str]] | None = None,
) -> None:
    """Store the names spoken at the start of a call.

    ``status`` is "completed" or "skipped"; ``None`` clears the names so the
    backfill reads the call again.
    """
    await db.execute(
        "UPDATE call_recordings SET ai_participant_names = %s, ai_participant_names_status = %s, "
        "ai_participant_names_at = UTC_TIMESTAMP() WHERE id = %s",
        (json.dumps(people) if people is not None else None, status, recording_id),
    )


async def list_recordings_needing_participant_names(limit: int = 1) -> list[dict[str, Any]]:
    """Transcribed calls whose opening has not been read for names, newest first."""
    rows = await db.fetch_all(
        "SELECT id FROM call_recordings "
        "WHERE transcription_status = 'completed' AND ai_participant_names_status IS NULL "
        "AND transcription IS NOT NULL AND transcription <> '' "
        "ORDER BY call_date DESC LIMIT %s",
        (limit,),
    )
    return [{"id": int(row["id"])} for row in rows]


async def get_staff_company_id(staff_id: int) -> int | None:
    """Return the company a staff contact belongs to."""
    row = await db.fetch_one("SELECT company_id FROM staff WHERE id = %s", (staff_id,))
    if not row or row.get("company_id") is None:
        return None
    return int(row["company_id"])


async def list_billable_time_entries(
    *,
    company_id: int | None = None,
    limit: int = 1000,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """Return billable call recording time linked to tickets, on billed tickets too."""
    company_filter = ""
    params: list[Any] = []
    if company_id is not None:
        company_filter = " AND t.company_id = %s"
        params.append(int(company_id))
    params.extend([int(max(1, limit)), int(max(0, offset))])
    rows = await db.fetch_all(
        "SELECT cr.id, cr.linked_ticket_id AS ticket_id, cr.minutes_spent, "
        "t.ticket_number, t.subject, lt.name AS labour_type_name, lt.code AS labour_type_code "
        "FROM call_recordings cr "
        "INNER JOIN tickets t ON t.id = cr.linked_ticket_id "
        "LEFT JOIN ticket_labour_types lt ON lt.id = cr.labour_type_id "
        "WHERE cr.is_billable = 1 AND cr.minutes_spent > 0" + company_filter  # nosec B608 - fixed filter, bound value
        + " ORDER BY cr.call_date ASC, cr.id ASC LIMIT %s OFFSET %s",
        tuple(params),
    )
    return [dict(row) for row in rows]


async def mark_recordings_non_billable(recording_ids: list[int]) -> int:
    """Clear the billable flag for the supplied recordings and return affected rows."""
    clean_ids = sorted({int(recording_id) for recording_id in recording_ids if recording_id})
    if not clean_ids:
        return 0
    placeholders = ", ".join(["%s"] * len(clean_ids))
    return await db.execute_rowcount(
        "UPDATE call_recordings SET is_billable = 0 WHERE is_billable = 1 AND id IN ("
        + placeholders  # nosec B608 - placeholders only
        + ")",
        tuple(clean_ids),
    )
