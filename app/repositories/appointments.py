"""Technician appointments and scheduling settings (:mod:`app.services.scheduling`)."""

from __future__ import annotations

import json

from datetime import datetime
from typing import Any

from app.core.database import db

_SELECT = (
    "SELECT a.id, a.ticket_id, a.company_id, a.technician_user_id, a.kind, a.starts_at, a.ends_at, a.location, "
    "a.notes, a.status, a.m365_event_id, a.m365_mailbox, a.sync_status, a.sync_error, a.sync_attempts, "
    "a.created_by_user_id, a.created_at, a.updated_at, a.booking_source, a.contact_phone, a.ics_sequence, "
    "t.ticket_number, t.subject AS ticket_subject, t.status AS ticket_status, c.name AS company_name, "
    "u.first_name AS technician_first_name, u.last_name AS technician_last_name, u.email AS technician_email, "
    "lt.name AS labour_type_name, "
    "ru.first_name AS requester_first_name, ru.last_name AS requester_last_name, ru.email AS requester_email "
    "FROM appointments a "
    "LEFT JOIN tickets t ON t.id = a.ticket_id "
    "LEFT JOIN users ru ON ru.id = t.requester_id "
    "LEFT JOIN companies c ON c.id = a.company_id "
    "LEFT JOIN users u ON u.id = a.technician_user_id "
    "LEFT JOIN booking_kinds bk ON bk.kind_key = a.kind "
    "LEFT JOIN ticket_labour_types lt ON lt.id = bk.default_labour_type_id"
)
_COLUMNS = ("ticket_id", "company_id", "technician_user_id", "kind", "starts_at", "ends_at", "location", "notes",
            "status")


def _normalise(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if not row:
        return None
    record = dict(row)
    for key in ("id", "ticket_id", "company_id", "technician_user_id", "created_by_user_id", "sync_attempts"):
        if record.get(key) is not None:
            record[key] = int(record[key])
    return record


def _rows(rows: Any) -> list[dict[str, Any]]:
    return [record for record in (_normalise(row) for row in rows or []) if record]


async def get(appointment_id: int) -> dict[str, Any] | None:
    return _normalise(await db.fetch_one(_SELECT + " WHERE a.id = %s", (appointment_id,)))


async def list_between(start: datetime, end: datetime, *, technician_user_id: int | None = None,
                       include_cancelled: bool = False) -> list[dict[str, Any]]:
    """Appointments overlapping ``start``–``end``."""

    sql = _SELECT + " WHERE a.starts_at < %s AND a.ends_at > %s"
    params: list[Any] = [end, start]
    if technician_user_id is not None:
        sql += " AND a.technician_user_id = %s"
        params.append(technician_user_id)
    if not include_cancelled:
        sql += " AND a.status <> 'cancelled'"
    return _rows(await db.fetch_all(sql + " ORDER BY a.starts_at, a.id", tuple(params)))


async def list_for_ticket(ticket_id: int) -> list[dict[str, Any]]:
    return _rows(await db.fetch_all(_SELECT + " WHERE a.ticket_id = %s ORDER BY a.starts_at DESC, a.id DESC",
                                    (ticket_id,)))


async def list_overlapping(technician_user_id: int, start: datetime, end: datetime,
                           exclude_id: int | None) -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        _SELECT + " WHERE a.technician_user_id = %s AND a.status = 'scheduled' AND a.starts_at < %s "
        "AND a.ends_at > %s AND a.id <> %s ORDER BY a.starts_at",
        (technician_user_id, end, start, exclude_id or 0),
    )
    return _rows(rows)


async def list_sync_due(limit: int = 50) -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        _SELECT + " WHERE a.sync_status IN ('pending', 'failed') AND a.sync_attempts < 5 ORDER BY a.updated_at LIMIT %s",
        (limit,),
    )
    return _rows(rows)


async def create(values: dict[str, Any], *, user_id: int | None, sync_status: str) -> int:
    params = tuple(values.get(column) for column in _COLUMNS) + (
        sync_status, user_id, values.get("booking_source") or "staff", values.get("contact_phone"))
    return int(await db.execute_returning_lastrowid(
        "INSERT INTO appointments (ticket_id, company_id, technician_user_id, kind, starts_at, ends_at, location, "
        "notes, status, sync_status, created_by_user_id, booking_source, contact_phone) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        params,
    ))


async def update(appointment_id: int, values: dict[str, Any], *, sync_status: str) -> None:
    # booking_source never changes after creation; contact_phone is kept unless a new one is given.
    params = tuple(values.get(column) for column in _COLUMNS) + (sync_status, values.get("contact_phone"),
                                                                 appointment_id)
    await db.execute(
        "UPDATE appointments SET ticket_id = %s, company_id = %s, technician_user_id = %s, kind = %s, starts_at = %s, "
        "ends_at = %s, location = %s, notes = %s, status = %s, sync_status = %s, sync_attempts = 0, sync_error = NULL, "
        "contact_phone = COALESCE(%s, contact_phone) WHERE id = %s",
        params,
    )


async def next_ics_sequence(appointment_id: int) -> int:
    """Count one more revision of the appointment's calendar entry and return it."""

    await db.execute("UPDATE appointments SET ics_sequence = ics_sequence + 1 WHERE id = %s", (appointment_id,))
    row = await db.fetch_one("SELECT ics_sequence FROM appointments WHERE id = %s", (appointment_id,))
    return int((row or {}).get("ics_sequence") or 0)


async def set_status(appointment_id: int, status: str, *, sync_status: str) -> None:
    await db.execute(
        "UPDATE appointments SET status = %s, sync_status = %s, sync_attempts = 0, sync_error = NULL WHERE id = %s",
        (status, sync_status, appointment_id),
    )


async def record_sync(appointment_id: int, *, sync_status: str, event_id: str | None, mailbox: str | None,
                      error: str | None) -> None:
    await db.execute(
        "UPDATE appointments SET sync_status = %s, m365_event_id = %s, m365_mailbox = %s, sync_error = %s, "
        "sync_attempts = sync_attempts + 1 WHERE id = %s",
        (sync_status, event_id, mailbox, (error or "")[:500] or None, appointment_id),
    )


async def delete(appointment_id: int) -> None:
    await db.execute("DELETE FROM appointments WHERE id = %s", (appointment_id,))


async def get_settings() -> dict[str, Any]:
    row = await db.fetch_one(
        "SELECT m365_company_id, timezone, day_start_hour, day_end_hour, default_duration_minutes, "
        "booking_mode, booking_min_notice_minutes, booking_horizon_days, booking_emails, google_client_id, "
        "google_client_secret FROM scheduling_settings WHERE id = 1"
    )
    return dict(row) if row else {}


async def get_busy_sync_state() -> dict[str, Any]:
    row = await db.fetch_one("SELECT busy_synced_at, busy_sync_error FROM scheduling_settings WHERE id = 1")
    return dict(row) if row else {}


async def record_busy_sync(*, synced_at: datetime, error: str | None) -> None:
    await db.execute(
        "UPDATE scheduling_settings SET busy_synced_at = %s, busy_sync_error = %s WHERE id = 1",
        (synced_at, (error or "")[:500] or None),
    )


async def _settings_row_exists() -> bool:
    # An UPDATE's row count can't tell "missing" from "unchanged": MySQL counts changed rows only.
    return bool(await db.fetch_one("SELECT id FROM scheduling_settings WHERE id = 1"))


async def save_settings(values: dict[str, Any]) -> None:
    params = (values.get("m365_company_id"), values.get("timezone"), values["day_start_hour"],
              values["day_end_hour"], values["default_duration_minutes"])
    if await _settings_row_exists():
        await db.execute(
            "UPDATE scheduling_settings SET m365_company_id = %s, timezone = %s, day_start_hour = %s, "
            "day_end_hour = %s, default_duration_minutes = %s WHERE id = 1",
            params,
        )
        return
    await db.execute(
        "INSERT INTO scheduling_settings (id, m365_company_id, timezone, day_start_hour, day_end_hour, "
        "default_duration_minutes) VALUES (1, %s, %s, %s, %s, %s)",
        params,
    )


async def save_booking_settings(values: dict[str, Any]) -> None:
    params = (values["booking_mode"], values["booking_min_notice_minutes"], values["booking_horizon_days"],
              1 if values.get("booking_emails") else 0)
    if await _settings_row_exists():
        await db.execute(
            "UPDATE scheduling_settings SET booking_mode = %s, booking_min_notice_minutes = %s, "
            "booking_horizon_days = %s, booking_emails = %s WHERE id = 1",
            params,
        )
        return
    await db.execute(
        "INSERT INTO scheduling_settings (id, booking_mode, booking_min_notice_minutes, booking_horizon_days, "
        "booking_emails) VALUES (1, %s, %s, %s, %s)",
        params,
    )


async def save_google_settings(values: dict[str, Any]) -> None:
    """Save the Google OAuth client. ``google_client_secret`` (already encrypted) is kept when left out."""

    exists = await _settings_row_exists()
    if "google_client_secret" in values:
        params: tuple[Any, ...] = (values.get("google_client_id"), values.get("google_client_secret"))
        if exists:
            await db.execute(
                "UPDATE scheduling_settings SET google_client_id = %s, google_client_secret = %s WHERE id = 1", params)
        else:
            await db.execute("INSERT INTO scheduling_settings (id, google_client_id, google_client_secret) "
                             "VALUES (1, %s, %s)", params)
        return
    params = (values.get("google_client_id"),)
    if exists:
        await db.execute("UPDATE scheduling_settings SET google_client_id = %s WHERE id = 1", params)
    else:
        await db.execute("INSERT INTO scheduling_settings (id, google_client_id) VALUES (1, %s)", params)


async def list_unscheduled_tickets(now: datetime, limit: int = 100) -> list[dict[str, Any]]:
    """Open tickets with no upcoming appointment, most recently updated first."""

    rows = await db.fetch_all(
        "SELECT t.id, t.ticket_number, t.subject, t.priority, t.status, t.company_id, t.assigned_user_id, "
        "c.name AS company_name FROM tickets t LEFT JOIN companies c ON c.id = t.company_id "
        "WHERE t.status NOT IN ('resolved', 'closed') AND t.merged_into_ticket_id IS NULL "
        "AND NOT EXISTS (SELECT 1 FROM appointments a WHERE a.ticket_id = t.id AND a.status = 'scheduled' "
        "AND a.ends_at > %s) ORDER BY t.updated_at DESC, t.id DESC LIMIT %s",
        (now, limit),
    )
    return [dict(row) for row in rows or []]


# --------------------------------------------------------------------------- #
# Booking kinds
# --------------------------------------------------------------------------- #

_KIND_SELECT = (
    "SELECT k.id, k.kind_key, k.label, k.tone, k.sort_order, k.is_default, k.is_archived, "
    "k.customer_bookable, k.duration_options, k.default_duration_minutes, k.default_labour_type_id, "
    "k.requires_phone, k.requires_address, "
    "(SELECT COUNT(*) FROM appointments a WHERE a.kind = k.kind_key) AS appointment_count "
    "FROM booking_kinds k"
)


def _kind(row: Any) -> dict[str, Any] | None:
    if not row:
        return None
    record = dict(row)
    for key in ("id", "sort_order", "appointment_count"):
        record[key] = int(record.get(key) or 0)
    for key in ("is_default", "is_archived", "customer_bookable", "requires_phone", "requires_address"):
        record[key] = bool(record.get(key))
    record["duration_options"] = _duration_options(record.get("duration_options"))
    for key in ("default_duration_minutes", "default_labour_type_id"):
        record[key] = int(record[key]) if record.get(key) else None
    return record


def _duration_options(raw: Any) -> list[int]:
    try:
        values = json.loads(raw) if isinstance(raw, str) else list(raw or [])
        return sorted({int(value) for value in values})
    except (TypeError, ValueError):
        return []


def _rule_params(rules: dict[str, Any] | None) -> tuple[Any, ...]:
    rules = rules or {}
    return (1 if rules.get("customer_bookable") else 0, json.dumps(list(rules.get("duration_options") or [])),
            rules.get("default_duration_minutes"), rules.get("default_labour_type_id"),
            1 if rules.get("requires_phone") else 0, 1 if rules.get("requires_address") else 0)


async def list_kinds() -> list[dict[str, Any]]:
    """Every booking kind, archived ones included, in display order."""

    rows = await db.fetch_all(_KIND_SELECT + " ORDER BY k.sort_order, k.id")
    return [record for record in (_kind(row) for row in rows or []) if record]


async def get_kind(kind_id: int) -> dict[str, Any] | None:
    return _kind(await db.fetch_one(_KIND_SELECT + " WHERE k.id = %s", (kind_id,)))


async def create_kind(*, kind_key: str, label: str, tone: str, is_default: bool,
                      rules: dict[str, Any] | None = None) -> int:
    row = await db.fetch_one("SELECT COALESCE(MAX(sort_order), 0) AS top FROM booking_kinds")
    sort_order = int((row or {}).get("top") or 0) + 10
    kind_id = int(await db.execute_returning_lastrowid(
        "INSERT INTO booking_kinds (kind_key, label, tone, sort_order, is_default, is_archived, customer_bookable, "
        "duration_options, default_duration_minutes, default_labour_type_id, requires_phone, requires_address) "
        "VALUES (%s, %s, %s, %s, 0, 0, %s, %s, %s, %s, %s, %s)",
        (kind_key, label, tone, sort_order, *_rule_params(rules)),
    ))
    if is_default:
        await set_default_kind(kind_id)
    return kind_id


async def update_kind(kind_id: int, *, label: str, tone: str, rules: dict[str, Any] | None = None) -> None:
    await db.execute(
        "UPDATE booking_kinds SET label = %s, tone = %s, is_archived = 0, customer_bookable = %s, duration_options = %s, "
        "default_duration_minutes = %s, default_labour_type_id = %s, requires_phone = %s, requires_address = %s "
        "WHERE id = %s",
        (label, tone, *_rule_params(rules), kind_id),
    )


async def set_default_kind(kind_id: int) -> None:
    await db.execute("UPDATE booking_kinds SET is_default = 0 WHERE id <> %s", (kind_id,))
    await db.execute("UPDATE booking_kinds SET is_default = 1, is_archived = 0 WHERE id = %s", (kind_id,))


async def archive_kind(kind_id: int) -> None:
    await db.execute("UPDATE booking_kinds SET is_archived = 1, is_default = 0 WHERE id = %s", (kind_id,))


async def delete_kind(kind_id: int) -> None:
    await db.execute("DELETE FROM booking_kinds WHERE id = %s", (kind_id,))


# --------------------------------------------------------------------------- #
# Busy time imported from technicians' calendars (no event details are stored)
# --------------------------------------------------------------------------- #


async def replace_busy_times(technician_user_id: int, start: datetime, end: datetime,
                             blocks: list[tuple[datetime, datetime, str]], *, synced_at: datetime,
                             source: str = "m365") -> None:
    """Replace a technician's busy time from ``source`` overlapping ``start``–``end``."""

    await db.execute(
        "DELETE FROM technician_busy_times WHERE technician_user_id = %s AND source = %s "
        "AND starts_at < %s AND ends_at > %s",
        (technician_user_id, source, end, start),
    )
    if blocks:
        await db.execute_many(
            "INSERT INTO technician_busy_times (technician_user_id, starts_at, ends_at, show_as, synced_at, source) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            [(technician_user_id, block_start, block_end, show_as, synced_at, source)
             for block_start, block_end, show_as in blocks],
        )


async def clear_busy_times(*, source: str | None = None, technician_user_id: int | None = None) -> None:
    sql = "DELETE FROM technician_busy_times WHERE 1 = 1"
    params: list[Any] = []
    if source is not None:
        sql += " AND source = %s"
        params.append(source)
    if technician_user_id is not None:
        sql += " AND technician_user_id = %s"
        params.append(technician_user_id)
    await db.execute(sql, tuple(params))


async def list_busy_between(start: datetime, end: datetime, *,
                            technician_user_id: int | None = None) -> list[dict[str, Any]]:
    sql = ("SELECT id, technician_user_id, starts_at, ends_at, show_as, source FROM technician_busy_times "
           "WHERE starts_at < %s AND ends_at > %s")
    params: list[Any] = [end, start]
    if technician_user_id is not None:
        sql += " AND technician_user_id = %s"
        params.append(technician_user_id)
    rows = await db.fetch_all(sql + " ORDER BY starts_at, id", tuple(params))
    return [{**dict(row), "id": int(row["id"]), "technician_user_id": int(row["technician_user_id"])}
            for row in rows or []]
