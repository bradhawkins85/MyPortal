"""Out-of-office replies waiting to be sent to Microsoft 365.

Mailbox addresses are stored in lower case and times as naive UTC.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from app.core.database import db

_TIMES = ("start_time", "end_time", "created_at", "next_attempt_at", "applied_at")


def _to_db(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.astimezone(timezone.utc).replace(tzinfo=None, microsecond=0)


def _from_db(value: Any) -> datetime | None:
    if isinstance(value, str) and value:
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _normalise(row: dict[str, Any]) -> dict[str, Any]:
    record = dict(row)
    for key in _TIMES:
        if key in record:
            record[key] = _from_db(record[key])
    if "same_message" in record:
        record["same_message"] = bool(record["same_message"])
    return record


def _reply_values(reply: dict[str, Any]) -> tuple[Any, ...]:
    return (
        _to_db(reply["start_time"]), _to_db(reply["end_time"]), reply["internal_message"],
        reply["external_message"], int(reply["same_message"]), reply["external_audience"],
        reply["scheduled_by"],
    )


async def _add_mailboxes(schedule_id: int, mailboxes: list[str]) -> None:
    await db.execute_many(
        """
        INSERT INTO m365_oof_schedule_mailboxes (schedule_id, mailbox, status, attempts)
        VALUES (%s, %s, 'pending', 0)
        """,
        [(schedule_id, mailbox.lower()) for mailbox in mailboxes],
    )


async def create(company_id: int, reply: dict[str, Any], mailboxes: list[str]) -> int:
    schedule_id = await db.execute_returning_lastrowid(
        """
        INSERT INTO m365_oof_schedules (
            start_time, end_time, internal_message, external_message,
            same_message, external_audience, scheduled_by, company_id
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (*_reply_values(reply), company_id),
    )
    await _add_mailboxes(schedule_id, mailboxes)
    return int(schedule_id)


async def update(company_id: int, schedule_id: int, reply: dict[str, Any], mailboxes: list[str]) -> None:
    """Replace a reply's details and people. Callers check that it exists and has not started."""
    await db.execute(
        """
        UPDATE m365_oof_schedules
        SET start_time = %s, end_time = %s, internal_message = %s, external_message = %s,
            same_message = %s, external_audience = %s, scheduled_by = %s
        WHERE company_id = %s AND id = %s
        """,
        (*_reply_values(reply), company_id, schedule_id),
    )
    await db.execute("DELETE FROM m365_oof_schedule_mailboxes WHERE schedule_id = %s", (schedule_id,))
    await _add_mailboxes(schedule_id, mailboxes)


async def _with_mailboxes(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not rows:
        return []
    schedules = [{**_normalise(row), "mailboxes": []} for row in rows]
    by_id = {schedule["id"]: schedule for schedule in schedules}
    placeholders = ", ".join(["%s"] * len(by_id))
    people = await db.fetch_all(
        "SELECT schedule_id, mailbox, status, attempts, error, next_attempt_at, applied_at "
        "FROM m365_oof_schedule_mailboxes WHERE schedule_id IN (" + placeholders + ") "  # nosec B608
        "ORDER BY mailbox",
        tuple(by_id),
    )
    for person in people:
        record = _normalise(person)
        by_id[record.pop("schedule_id")]["mailboxes"].append(record)
    return schedules


async def get(company_id: int, schedule_id: int) -> dict[str, Any] | None:
    rows = await db.fetch_all(
        """
        SELECT s.*, u.email AS scheduled_by_email
        FROM m365_oof_schedules s
        LEFT JOIN users u ON u.id = s.scheduled_by
        WHERE s.company_id = %s AND s.id = %s
        """,
        (company_id, schedule_id),
    )
    schedules = await _with_mailboxes(rows)
    return schedules[0] if schedules else None


async def list_open(company_id: int) -> list[dict[str, Any]]:
    """Return replies still to be sent, or with people who need attention, soonest first."""
    rows = await db.fetch_all(
        """
        SELECT s.*, u.email AS scheduled_by_email
        FROM m365_oof_schedules s
        LEFT JOIN users u ON u.id = s.scheduled_by
        WHERE s.company_id = %s AND EXISTS (
            SELECT 1 FROM m365_oof_schedule_mailboxes m
            WHERE m.schedule_id = s.id AND m.status IN ('pending', 'failed', 'missed')
        )
        ORDER BY s.start_time, s.id
        """,
        (company_id,),
    )
    return await _with_mailboxes(rows)


async def list_due(now: datetime) -> list[dict[str, Any]]:
    """Return one row per person whose reply should be sent now.

    ``replaced`` is set when a later reply for the same person has also started,
    so sending this one would undo it.
    """
    moment = _to_db(now)
    rows = await db.fetch_all(
        """
        SELECT s.*, m.mailbox, m.attempts, EXISTS (
            SELECT 1
            FROM m365_oof_schedule_mailboxes m2
            INNER JOIN m365_oof_schedules s2 ON s2.id = m2.schedule_id
            WHERE m2.mailbox = m.mailbox
              AND m2.status <> 'cancelled'
              AND s2.company_id = s.company_id
              AND s2.start_time <= %s
              AND (s2.start_time > s.start_time OR (s2.start_time = s.start_time AND s2.id > s.id))
        ) AS replaced
        FROM m365_oof_schedule_mailboxes m
        INNER JOIN m365_oof_schedules s ON s.id = m.schedule_id
        WHERE m.status = 'pending'
          AND s.start_time <= %s
          AND (m.next_attempt_at IS NULL OR m.next_attempt_at <= %s)
        ORDER BY s.start_time, s.id, m.mailbox
        """,
        (moment, moment, moment),
    )
    return [{**_normalise(row), "replaced": bool(row["replaced"])} for row in rows]


async def mark(
    schedule_id: int,
    mailbox: str,
    status: str,
    *,
    attempts: int,
    error: str | None = None,
    next_attempt_at: datetime | None = None,
    applied_at: datetime | None = None,
) -> None:
    await db.execute(
        """
        UPDATE m365_oof_schedule_mailboxes
        SET status = %s, attempts = %s, error = %s, next_attempt_at = %s, applied_at = %s
        WHERE schedule_id = %s AND mailbox = %s
        """,
        (
            status, attempts, error[:500] if error else None, _to_db(next_attempt_at),
            _to_db(applied_at), schedule_id, mailbox,
        ),
    )


async def cancel(schedule_id: int) -> None:
    """Cancel everything in a reply that has not been sent."""
    await db.execute(
        """
        UPDATE m365_oof_schedule_mailboxes
        SET status = 'cancelled', next_attempt_at = NULL
        WHERE schedule_id = %s AND status IN ('pending', 'failed', 'missed')
        """,
        (schedule_id,),
    )


async def retry(schedule_id: int) -> int:
    """Queue the people who failed, or are waiting for another try, to be sent now."""
    return await db.execute_rowcount(
        """
        UPDATE m365_oof_schedule_mailboxes
        SET status = 'pending', attempts = 0, error = NULL, next_attempt_at = NULL
        WHERE schedule_id = %s AND (status = 'failed' OR (status = 'pending' AND attempts > 0))
        """,
        (schedule_id,),
    )


async def supersede_started(company_id: int, mailboxes: list[str], now: datetime) -> None:
    """Drop replies that have started but not been sent for these mailboxes."""
    if not mailboxes:
        return
    placeholders = ", ".join(["%s"] * len(mailboxes))
    await db.execute(
        "UPDATE m365_oof_schedule_mailboxes SET status = 'superseded', next_attempt_at = NULL "
        "WHERE status IN ('pending', 'failed', 'missed') AND schedule_id IN ("
        "SELECT id FROM m365_oof_schedules WHERE company_id = %s AND start_time <= %s"
        ") AND mailbox IN (" + placeholders + ")",  # nosec B608
        (company_id, _to_db(now), *(mailbox.lower() for mailbox in mailboxes)),
    )


async def cancel_for_mailboxes(company_id: int, mailboxes: list[str]) -> int:
    """Cancel every unsent reply for these mailboxes and return how many there were."""
    if not mailboxes:
        return 0
    placeholders = ", ".join(["%s"] * len(mailboxes))
    return await db.execute_rowcount(
        "UPDATE m365_oof_schedule_mailboxes SET status = 'cancelled', next_attempt_at = NULL "
        "WHERE status IN ('pending', 'failed', 'missed') AND schedule_id IN ("
        "SELECT id FROM m365_oof_schedules WHERE company_id = %s"
        ") AND mailbox IN (" + placeholders + ")",  # nosec B608
        (company_id, *(mailbox.lower() for mailbox in mailboxes)),
    )
