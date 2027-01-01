"""Backup History repository.

CRUD helpers for ``backup_jobs`` (one row per company-defined job) and
``backup_job_events`` (one row per job per calendar day, recording the
most-recent reported status for that day).
"""
from __future__ import annotations

import secrets
from datetime import date, datetime, timezone
from typing import Any, Iterable, Sequence

from app.core.database import db


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def generate_job_token() -> str:
    """Return a cryptographically random URL-safe token used by webhook URLs."""
    return secrets.token_urlsafe(32)


def _normalise_job(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if not row:
        return None
    job = dict(row)
    if job.get("id") is not None:
        job["id"] = int(job["id"])
    if job.get("company_id") is not None:
        job["company_id"] = int(job["company_id"])
    job["is_active"] = bool(int(job.get("is_active") or 0))
    job["pass_protection"] = bool(int(job.get("pass_protection") or 0))
    # Where the RMM agent found the job, or None for one that only its script reports.
    source = {key[7:]: job.pop(key) for key in [key for key in job if key.startswith("source_")]}
    job["source"] = source if source.get("product") else None
    return job


def _normalise_event(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if not row:
        return None
    event = dict(row)
    if event.get("id") is not None:
        event["id"] = int(event["id"])
    if event.get("backup_job_id") is not None:
        event["backup_job_id"] = int(event["backup_job_id"])
    return event


# ---------------------------------------------------------------------------
# Job CRUD
# ---------------------------------------------------------------------------


async def list_jobs(
    *,
    company_id: int | None = None,
    include_inactive: bool = True,
    include_archived: bool = False,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if company_id is not None:
        clauses.append("j.company_id = %s")
        params.append(int(company_id))
    if not include_inactive:
        clauses.append("j.is_active = 1")
    if not include_archived:
        clauses.append("j.archived_at IS NULL")
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = await db.fetch_all(
        f"""
        SELECT j.id, j.company_id, j.name, j.description, j.token, j.is_active,
               j.created_by, j.created_at, j.updated_at,
               j.alert_no_success_days, j.alert_fail_days, j.alert_unknown_days,
               j.pass_protection, j.archived_at,
               s.product AS source_product, s.job_name AS source_job_name,
               s.job_type AS source_job_type, s.agent_id AS source_agent_id,
               a.id AS source_asset_id,
               COALESCE(a.name, s.device_name) AS source_device,
               s.is_enabled AS source_is_enabled, s.is_running AS source_is_running,
               s.awaiting_enable AS source_awaiting_enable, s.problem AS source_problem,
               s.last_run_at AS source_last_run_at, s.last_result AS source_last_result,
               s.last_message AS source_last_message,
               s.last_success_at AS source_last_success_at,
               s.watched_since AS source_watched_since, s.last_seen_at AS source_last_seen_at,
               s.missing_since AS source_missing_since, s.stored_on AS source_stored_on
        FROM backup_jobs j
        LEFT JOIN backup_job_sources s ON s.backup_job_id = j.id
        LEFT JOIN assets a ON a.id = s.asset_id AND a.company_id = j.company_id
        {where}
        ORDER BY j.company_id, j.name
        """,  # nosec B608
        tuple(params),
    )
    return [job for job in (_normalise_job(row) for row in rows) if job]


async def get_job(job_id: int) -> dict[str, Any] | None:
    row = await db.fetch_one(
        """
        SELECT j.id, j.company_id, j.name, j.description, j.token, j.is_active,
               j.created_by, j.created_at, j.updated_at,
               j.alert_no_success_days, j.alert_fail_days, j.alert_unknown_days,
               j.pass_protection, j.archived_at,
               s.product AS source_product, s.job_name AS source_job_name,
               s.job_type AS source_job_type, s.agent_id AS source_agent_id,
               a.id AS source_asset_id,
               COALESCE(a.name, s.device_name) AS source_device,
               s.is_enabled AS source_is_enabled, s.is_running AS source_is_running,
               s.awaiting_enable AS source_awaiting_enable, s.problem AS source_problem,
               s.last_run_at AS source_last_run_at, s.last_result AS source_last_result,
               s.last_message AS source_last_message,
               s.last_success_at AS source_last_success_at,
               s.watched_since AS source_watched_since, s.last_seen_at AS source_last_seen_at,
               s.missing_since AS source_missing_since, s.stored_on AS source_stored_on
        FROM backup_jobs j
        LEFT JOIN backup_job_sources s ON s.backup_job_id = j.id
        LEFT JOIN assets a ON a.id = s.asset_id AND a.company_id = j.company_id
        WHERE j.id = %s
        """,
        (int(job_id),),
    )
    return _normalise_job(row)


async def get_job_by_token(token: str) -> dict[str, Any] | None:
    if not token:
        return None
    row = await db.fetch_one(
        """
        SELECT j.id, j.company_id, j.name, j.description, j.token, j.is_active,
               j.created_by, j.created_at, j.updated_at,
               j.alert_no_success_days, j.alert_fail_days, j.alert_unknown_days,
               j.pass_protection, j.archived_at,
               s.product AS source_product, s.job_name AS source_job_name,
               s.job_type AS source_job_type, s.agent_id AS source_agent_id,
               a.id AS source_asset_id,
               COALESCE(a.name, s.device_name) AS source_device,
               s.is_enabled AS source_is_enabled, s.is_running AS source_is_running,
               s.awaiting_enable AS source_awaiting_enable, s.problem AS source_problem,
               s.last_run_at AS source_last_run_at, s.last_result AS source_last_result,
               s.last_message AS source_last_message,
               s.last_success_at AS source_last_success_at,
               s.watched_since AS source_watched_since, s.last_seen_at AS source_last_seen_at,
               s.missing_since AS source_missing_since, s.stored_on AS source_stored_on
        FROM backup_jobs j
        LEFT JOIN backup_job_sources s ON s.backup_job_id = j.id
        LEFT JOIN assets a ON a.id = s.asset_id AND a.company_id = j.company_id
        WHERE j.token = %s
        """,
        (token,),
    )
    return _normalise_job(row)


async def create_job(
    *,
    company_id: int,
    name: str,
    description: str | None,
    token: str,
    is_active: bool = True,
    created_by: int | None = None,
    alert_no_success_days: int | None = None,
    alert_fail_days: int | None = None,
    alert_unknown_days: int | None = None,
    pass_protection: bool = False,
) -> dict[str, Any]:
    new_id = await db.execute_returning_lastrowid(
        """
        INSERT INTO backup_jobs
            (company_id, name, description, token, is_active, created_by,
             alert_no_success_days, alert_fail_days, alert_unknown_days,
             pass_protection)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            int(company_id),
            name,
            description,
            token,
            1 if is_active else 0,
            int(created_by) if created_by else None,
            int(alert_no_success_days) if alert_no_success_days else None,
            int(alert_fail_days) if alert_fail_days else None,
            int(alert_unknown_days) if alert_unknown_days else None,
            1 if pass_protection else 0,
        ),
    )
    job = await get_job(int(new_id))
    if job is None:  # pragma: no cover - defensive
        raise RuntimeError("Failed to load newly created backup job")
    return job


async def update_job(
    job_id: int,
    *,
    name: str | None = None,
    description: str | None = None,
    company_id: int | None = None,
    is_active: bool | None = None,
    token: str | None = None,
    alert_no_success_days: int | None = None,
    alert_fail_days: int | None = None,
    alert_unknown_days: int | None = None,
    clear_alert_no_success_days: bool = False,
    clear_alert_fail_days: bool = False,
    clear_alert_unknown_days: bool = False,
    pass_protection: bool | None = None,
) -> dict[str, Any] | None:
    sets: list[str] = []
    params: list[Any] = []
    if name is not None:
        sets.append("name = %s")
        params.append(name)
    if description is not None:
        sets.append("description = %s")
        params.append(description)
    if company_id is not None:
        sets.append("company_id = %s")
        params.append(int(company_id))
    if is_active is not None:
        sets.append("is_active = %s")
        params.append(1 if is_active else 0)
    if token is not None:
        sets.append("token = %s")
        params.append(token)
    if alert_no_success_days is not None:
        sets.append("alert_no_success_days = %s")
        params.append(int(alert_no_success_days))
    elif clear_alert_no_success_days:
        sets.append("alert_no_success_days = NULL")
    if alert_fail_days is not None:
        sets.append("alert_fail_days = %s")
        params.append(int(alert_fail_days))
    elif clear_alert_fail_days:
        sets.append("alert_fail_days = NULL")
    if alert_unknown_days is not None:
        sets.append("alert_unknown_days = %s")
        params.append(int(alert_unknown_days))
    elif clear_alert_unknown_days:
        sets.append("alert_unknown_days = NULL")
    if pass_protection is not None:
        sets.append("pass_protection = %s")
        params.append(1 if pass_protection else 0)
    if not sets:
        return await get_job(job_id)
    if is_active:
        # Days without a success are counted from when the job was turned back on.
        await db.execute(
            "UPDATE backup_job_sources SET awaiting_enable = 0, watched_since = %s WHERE backup_job_id = %s "
            "AND EXISTS (SELECT 1 FROM backup_jobs j WHERE j.id = %s AND j.is_active = 0)",
            (datetime.now(timezone.utc).replace(tzinfo=None), int(job_id), int(job_id)),
        )
    params.append(int(job_id))
    # The SET fragment is assembled only from fixed function arguments above; values remain bound.
    await db.execute(  # nosec B608
        f"UPDATE backup_jobs SET {', '.join(sets)} WHERE id = %s",  # nosec B608
        tuple(params),
    )
    return await get_job(job_id)


async def archive_job(job_id: int, *, now: datetime) -> None:
    # MySQL applies these in order, so is_active is copied before it changes.
    await db.execute(
        "UPDATE backup_jobs SET archived_at = %s, active_before_archive = is_active, is_active = 0 "
        "WHERE id = %s AND archived_at IS NULL",
        (now, int(job_id)),
    )


async def restore_job(job_id: int, *, now: datetime) -> None:
    """Bring an archived job back, monitored again if it was when it was archived."""
    # Days without a success are counted from now, as when a job is turned back on.
    await db.execute(
        "UPDATE backup_job_sources SET watched_since = %s WHERE backup_job_id = %s "
        "AND EXISTS (SELECT 1 FROM backup_jobs j WHERE j.id = %s AND j.archived_at IS NOT NULL)",
        (now, int(job_id), int(job_id)),
    )
    await db.execute(
        "UPDATE backup_jobs SET is_active = COALESCE(active_before_archive, 1), active_before_archive = NULL, "
        "archived_at = NULL WHERE id = %s AND archived_at IS NOT NULL",
        (int(job_id),),
    )


async def delete_job(job_id: int) -> None:
    await db.execute("DELETE FROM backup_jobs WHERE id = %s", (int(job_id),))


# ---------------------------------------------------------------------------
# Event CRUD
# ---------------------------------------------------------------------------


async def get_event(job_id: int, event_date: date) -> dict[str, Any] | None:
    row = await db.fetch_one(
        """
        SELECT id, backup_job_id, event_date, status, status_message,
               reported_at, source, created_at, updated_at
        FROM backup_job_events
        WHERE backup_job_id = %s AND event_date = %s
        """,
        (int(job_id), event_date),
    )
    return _normalise_event(row)


async def upsert_event(
    job_id: int,
    event_date: date,
    *,
    status: str,
    status_message: str | None = None,
    reported_at: datetime | None = None,
    source: str | None = None,
) -> dict[str, Any]:
    """Insert or update the event for ``(job_id, event_date)``.

    The ``UNIQUE`` constraint on ``(backup_job_id, event_date)`` keeps this
    idempotent: subsequent reports for the same calendar day overwrite the
    previous status (which is desirable — the latest report wins).
    """
    if db.is_sqlite():
        await db.execute(
            """
            INSERT INTO backup_job_events
                (backup_job_id, event_date, status, status_message,
                 reported_at, source)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(backup_job_id, event_date) DO UPDATE SET
                status = excluded.status,
                status_message = excluded.status_message,
                reported_at = excluded.reported_at,
                source = excluded.source,
                updated_at = CURRENT_TIMESTAMP
            """,
            (
                int(job_id),
                event_date,
                status,
                status_message,
                reported_at,
                source,
            ),
        )
    else:
        await db.execute(
            """
            INSERT INTO backup_job_events
                (backup_job_id, event_date, status, status_message,
                 reported_at, source)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON DUPLICATE KEY UPDATE
                status = VALUES(status),
                status_message = VALUES(status_message),
                reported_at = VALUES(reported_at),
                source = VALUES(source),
                updated_at = CURRENT_TIMESTAMP
            """,
            (
                int(job_id),
                event_date,
                status,
                status_message,
                reported_at,
                source,
            ),
        )
    event = await get_event(job_id, event_date)
    if event is None:  # pragma: no cover - defensive
        raise RuntimeError("Failed to load backup job event after upsert")
    return event


async def seed_unknown_event(job_id: int, event_date: date) -> bool:
    """Create an ``unknown`` event for the given day if none exists.

    Returns ``True`` when a new row was inserted, ``False`` when an event
    was already present (in which case the existing status is preserved).
    """
    existing = await get_event(job_id, event_date)
    if existing is not None:
        return False
    if db.is_sqlite():
        await db.execute(
            """
            INSERT OR IGNORE INTO backup_job_events
                (backup_job_id, event_date, status, source)
            VALUES (?, ?, 'unknown', 'scheduler')
            """,
            (int(job_id), event_date),
        )
    else:
        await db.execute(
            """
            INSERT IGNORE INTO backup_job_events
                (backup_job_id, event_date, status, source)
            VALUES (%s, %s, 'unknown', 'scheduler')
            """,
            (int(job_id), event_date),
        )
    return True


async def list_events_in_range(
    *,
    job_ids: Sequence[int] | None = None,
    start_date: date,
    end_date: date,
) -> list[dict[str, Any]]:
    """Return events between ``start_date`` and ``end_date`` inclusive."""
    clauses: list[str] = ["event_date >= %s", "event_date <= %s"]
    params: list[Any] = [start_date, end_date]
    if job_ids is not None:
        ids = [int(value) for value in job_ids]
        if not ids:
            return []
        placeholders = ", ".join(["%s"] * len(ids))
        clauses.append(f"backup_job_id IN ({placeholders})")
        params.extend(ids)
    where = "WHERE " + " AND ".join(clauses)
    rows = await db.fetch_all(
        f"""
        SELECT id, backup_job_id, event_date, status, status_message,
               reported_at, source, created_at, updated_at
        FROM backup_job_events
        {where}
        ORDER BY backup_job_id, event_date
        """,  # nosec B608
        tuple(params),
    )
    return [event for event in (_normalise_event(row) for row in rows) if event]


async def latest_event_per_job(
    job_ids: Iterable[int],
) -> dict[int, dict[str, Any]]:
    """Return the most-recent event for each given job id."""
    ids = [int(value) for value in job_ids]
    if not ids:
        return {}
    placeholders = ", ".join(["%s"] * len(ids))
    rows = await db.fetch_all(
        f"""
        SELECT e.id, e.backup_job_id, e.event_date, e.status, e.status_message,
               e.reported_at, e.source, e.created_at, e.updated_at
        FROM backup_job_events e
        INNER JOIN (
            SELECT backup_job_id, MAX(event_date) AS max_date
            FROM backup_job_events
            WHERE backup_job_id IN ({placeholders})
            GROUP BY backup_job_id
        ) latest
          ON e.backup_job_id = latest.backup_job_id
         AND e.event_date = latest.max_date
        """,  # nosec B608
        tuple(ids),
    )
    out: dict[int, dict[str, Any]] = {}
    for row in rows:
        normalised = _normalise_event(row)
        if normalised is None:
            continue
        out[int(normalised["backup_job_id"])] = normalised
    return out


async def list_active_job_ids() -> list[int]:
    rows = await db.fetch_all(
        "SELECT id FROM backup_jobs WHERE is_active = 1 AND archived_at IS NULL",
    )
    return [int(row["id"]) for row in rows if row.get("id") is not None]


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


__all__ = [
    "archive_job",
    "create_job",
    "delete_job",
    "generate_job_token",
    "get_event",
    "get_job",
    "get_job_by_token",
    "latest_event_per_job",
    "list_active_job_ids",
    "list_events_in_range",
    "list_jobs",
    "restore_job",
    "seed_unknown_event",
    "update_job",
    "upsert_event",
    "utc_now",
]
