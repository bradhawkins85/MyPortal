from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import CroniterBadCronError, CroniterBadDateError, croniter

from app.services.cron_expression import for_croniter

_MAX_EVENTS = 1000
# A task that runs more often than this in one day is drawn once, as a
# repeating task, instead of filling the calendar with identical runs.
REPEATING_RUNS_PER_DAY = 6
_MAX_GROUPED_DAYS = 31


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _resolve_timezone(timezone_name: str | None) -> tzinfo:
    if not timezone_name:
        return timezone.utc
    try:
        return ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError:
        return timezone.utc


def calculate_next_run(
    task: dict[str, Any],
    *,
    reference: datetime | None = None,
    timezone_name: str | None = None,
) -> datetime | None:
    """Return the next UTC datetime for a cron-based scheduled task.

    Cron expressions are interpreted in the configured scheduler timezone so
    the admin table mirrors when the background scheduler will fire tasks.
    Invalid or empty cron expressions return ``None`` instead of raising.
    """

    cron_expression = str(task.get("cron") or "").strip()
    if not cron_expression:
        return None

    schedule_timezone = _resolve_timezone(timezone_name)
    reference_utc = _as_utc(reference or datetime.now(timezone.utc))
    try:
        iterator = croniter(for_croniter(cron_expression), reference_utc.astimezone(schedule_timezone))
        return _as_utc(iterator.get_next(datetime))
    except (CroniterBadCronError, CroniterBadDateError, ValueError, KeyError):
        return None


def _calendar_event(task: dict[str, Any], run_at: datetime, *, repeating: bool = False) -> dict[str, Any]:
    return {
        "id": f"task-{task.get('id')}-{run_at.isoformat()}",
        "task_id": int(task.get("id") or 0),
        "title": str(task.get("name") or task.get("command") or "Scheduled task"),
        "command": str(task.get("command") or ""),
        "cron": str(task.get("cron") or "").strip(),
        "company_id": task.get("company_id"),
        "company_name": task.get("company_name") or "All companies",
        "active": bool(task.get("active")),
        "start": run_at.isoformat(),
        "url": f"/admin/scheduled-tasks?taskId={task.get('id')}",
        "last_status": task.get("last_status"),
        "repeating": repeating,
    }


def _iter_runs(
    cron_expression: str, start_utc: datetime, schedule_timezone: tzinfo
) -> Iterator[datetime]:
    """Yield UTC run times after ``start_utc``; stop quietly on a bad expression."""

    try:
        iterator = croniter(for_croniter(cron_expression), start_utc.astimezone(schedule_timezone))
        while True:
            yield _as_utc(iterator.get_next(datetime))
    except (CroniterBadCronError, CroniterBadDateError, ValueError, KeyError):
        return


def build_grouped_calendar_events(
    tasks: list[dict[str, Any]],
    *,
    start: datetime,
    end: datetime,
    timezone_name: str | None = None,
) -> list[dict[str, Any]]:
    """Expand tasks day by day, collapsing frequent ones to a single entry.

    ``start`` is the viewer's local midnight. Each 24-hour window yields every
    run of an occasional task, or one ``repeating`` event for a task that runs
    more than ``REPEATING_RUNS_PER_DAY`` times, so a task that runs every
    minute can neither hide the others nor swamp the page.
    """

    schedule_timezone = _resolve_timezone(timezone_name)
    start_utc = _as_utc(start)
    end_utc = min(_as_utc(end), start_utc + timedelta(days=_MAX_GROUPED_DAYS))
    events: list[dict[str, Any]] = []
    for task in tasks:
        cron_expression = str(task.get("cron") or "").strip()
        if not cron_expression:
            continue
        window_start = start_utc
        while window_start < end_utc:
            window_end = min(window_start + timedelta(days=1), end_utc)
            runs: list[datetime] = []
            next_run: datetime | None = None
            # A run exactly at the start of the window belongs to it.
            for run_at in _iter_runs(
                cron_expression, window_start - timedelta(seconds=1), schedule_timezone
            ):
                next_run = run_at
                if run_at >= window_end or len(runs) > REPEATING_RUNS_PER_DAY:
                    break
                runs.append(run_at)
            if len(runs) > REPEATING_RUNS_PER_DAY:
                events.append(_calendar_event(task, runs[0], repeating=True))
            else:
                events.extend(_calendar_event(task, run_at) for run_at in runs)
            if next_run is None:
                break
            window_start = window_end
            # Skip straight to the day of the next run for rare schedules.
            while window_start < end_utc and next_run >= window_start + timedelta(days=1):
                window_start += timedelta(days=1)
    events.sort(key=lambda event: (event["start"], event["title"]))
    return events


def build_calendar_events(
    tasks: list[dict[str, Any]],
    *,
    start: datetime,
    end: datetime,
    limit: int = _MAX_EVENTS,
    timezone_name: str | None = None,
) -> list[dict[str, Any]]:
    """Expand cron-based scheduled tasks into UTC calendar event instances.

    Cron expressions are interpreted in the configured scheduler timezone, while
    returned event timestamps remain UTC ISO-8601 values for browser display.
    """

    schedule_timezone = _resolve_timezone(timezone_name)
    start_utc = _as_utc(start)
    end_utc = _as_utc(end)
    if end_utc <= start_utc:
        return []

    capped_limit = max(1, min(limit, _MAX_EVENTS))
    events: list[dict[str, Any]] = []
    for task in tasks:
        cron_expression = str(task.get("cron") or "").strip()
        if not cron_expression:
            continue
        for run_at in _iter_runs(cron_expression, start_utc, schedule_timezone):
            if run_at >= end_utc or len(events) >= capped_limit:
                break
            events.append(_calendar_event(task, run_at))
        if len(events) >= capped_limit:
            break
    events.sort(key=lambda event: (event["start"], event["title"]))
    return events
