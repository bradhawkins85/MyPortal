"""Start times customers can book with a technician.

Customers are offered a start every 15 minutes inside MyPortal's own (global)
business hours, skipping closure days such as public holidays. A start is
offered only when the whole chosen length fits inside one open stretch of the
day and overlaps none of the technician's scheduled appointments or the busy
time imported from their calendars. Everything here works in naive UTC; the
booking page formats the results in the scheduling time zone.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date, datetime, time, timedelta, timezone
from typing import TYPE_CHECKING

from app.repositories import appointments as repo
from app.services import business_hours

if TYPE_CHECKING:  # pragma: no cover
    from app.services.scheduling import Settings

STEP = timedelta(minutes=15)


def _round_up(moment: datetime, step: timedelta) -> datetime:
    floor = datetime.min + ((moment - datetime.min) // step) * step
    return floor if floor == moment else floor + step


def available_starts(
    open_intervals: Iterable[tuple[datetime, datetime]],
    busy: Iterable[tuple[datetime, datetime]],
    *,
    duration: timedelta,
    earliest: datetime,
    latest: datetime,
    step: timedelta = STEP,
) -> list[datetime]:
    """Starts on the ``step`` grid where ``duration`` fits an open interval clear of ``busy`` (half-open)."""

    taken = sorted(busy)
    found: set[datetime] = set()
    for open_start, open_end in open_intervals:
        start = _round_up(max(open_start, earliest), step)
        while start + duration <= open_end and start <= latest:
            end = start + duration
            if not any(start < busy_end and end > busy_start for busy_start, busy_end in taken):
                found.add(start)
            start += step
    return sorted(found)


def _naive(value: datetime) -> datetime:
    return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value


async def open_intervals(start: datetime, end: datetime, settings: "Settings") -> list[tuple[datetime, datetime]]:
    """Open stretches between ``start`` and ``end`` (naive UTC), clipped to that window.

    Uses the global business-hours schedule (the primary company's hours and
    closures). Without one, the scheduling settings' working day applies,
    Monday to Friday.
    """

    schedule = await business_hours.get_schedule(None)
    intervals: list[tuple[datetime, datetime]] = []
    if schedule is not None and schedule.has_open_time():
        aware_start = start.replace(tzinfo=timezone.utc)
        for interval_start, interval_end in business_hours.iter_open_intervals(schedule, aware_start):
            interval_start, interval_end = _naive(interval_start), _naive(interval_end)
            if interval_start >= end:
                break
            intervals.append((max(interval_start, start), min(interval_end, end)))
        return intervals
    from app.services import holidays

    await holidays.ensure_cache_current()
    closed_days = holidays.holiday_dates()
    zone = settings.zone
    day = start.replace(tzinfo=timezone.utc).astimezone(zone).date() - timedelta(days=1)
    last = end.replace(tzinfo=timezone.utc).astimezone(zone).date()
    while day <= last:
        if day.weekday() < 5 and day not in closed_days:
            local_start = datetime.combine(day, time(settings.day_start_hour), tzinfo=zone)
            local_end = (datetime.combine(day + timedelta(days=1), time.min, tzinfo=zone)
                         if settings.day_end_hour >= 24 else datetime.combine(day, time(settings.day_end_hour), tzinfo=zone))
            interval_start, interval_end = max(_naive(local_start), start), min(_naive(local_end), end)
            if interval_end > interval_start:
                intervals.append((interval_start, interval_end))
        day += timedelta(days=1)
    return intervals


async def technician_slots(
    technician_user_id: int,
    day_from: date,
    days: int,
    duration_minutes: int,
    settings: "Settings",
    *,
    now: datetime | None = None,
    exclude_appointment_id: int | None = None,
) -> dict[date, list[datetime]]:
    """Bookable starts for ``days`` local days from ``day_from``, keyed by local date (scheduling time zone)."""

    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    zone = settings.zone
    window_start = _naive(datetime.combine(day_from, time.min, tzinfo=zone))
    window_end = _naive(datetime.combine(day_from + timedelta(days=days), time.min, tzinfo=zone))
    duration = timedelta(minutes=duration_minutes)
    # A start late on the last day may run past midnight: look that far ahead for open and busy
    # time, so one day checked on its own offers exactly what the same day shows in a week.
    reach_end = window_end + duration
    earliest = now + timedelta(minutes=settings.booking_min_notice_minutes)
    latest = now + timedelta(days=settings.booking_horizon_days)
    appointments = await repo.list_between(window_start, reach_end, technician_user_id=technician_user_id)
    busy = [(item["starts_at"], item["ends_at"]) for item in appointments
            if item.get("status") == "scheduled" and item.get("id") != exclude_appointment_id]
    busy += [(item["starts_at"], item["ends_at"]) for item in
             await repo.list_busy_between(window_start, reach_end, technician_user_id=technician_user_id)]
    starts = available_starts(await open_intervals(window_start, reach_end, settings), busy,
                              duration=duration, earliest=earliest, latest=latest)
    grouped: dict[date, list[datetime]] = {day_from + timedelta(days=offset): [] for offset in range(days)}
    for start in starts:
        local_day = start.replace(tzinfo=timezone.utc).astimezone(zone).date()
        if local_day in grouped:
            grouped[local_day].append(start)
    return grouped
