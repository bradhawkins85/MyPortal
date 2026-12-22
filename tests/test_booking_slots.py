"""Start times customers can book: every 15 minutes inside business hours, clear of busy time."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from app.repositories import appointments as repo
from app.services import booking_slots, business_hours, scheduling
from app.services.booking_slots import available_starts


def T(hour, minute=0, day=1):
    return datetime(2026, 12, day, hour, minute)


def M(minutes):
    return timedelta(minutes=minutes)


def test_starts_every_15_minutes_within_hours():
    starts = available_starts([(T(9), T(10))], [], duration=M(30), earliest=T(0), latest=T(23))
    assert starts == [T(9), T(9, 15), T(9, 30)]


def test_duration_must_fit_before_close():
    assert available_starts([(T(9), T(10))], [], duration=M(60), earliest=T(0), latest=T(23)) == [T(9)]
    assert available_starts([(T(9), T(10))], [], duration=M(90), earliest=T(0), latest=T(23)) == []


def test_busy_block_excludes_overlaps():
    starts = available_starts([(T(9), T(12))], [(T(10), T(10, 30))], duration=M(30), earliest=T(0), latest=T(23))
    assert T(9, 30) in starts and T(9, 45) not in starts and T(10) not in starts
    assert T(10, 15) not in starts and T(10, 30) in starts


def test_longer_duration_offers_fewer_starts_before_busy_time():
    short = available_starts([(T(9), T(12))], [(T(10), T(10, 30))], duration=M(15), earliest=T(0), latest=T(23))
    long = available_starts([(T(9), T(12))], [(T(10), T(10, 30))], duration=M(60), earliest=T(0), latest=T(23))
    assert T(9, 45) in short and T(9, 30) not in long and long[0] == T(9)


def test_back_to_back_allowed():
    starts = available_starts([(T(9), T(11))], [(T(9), T(10))], duration=M(60), earliest=T(0), latest=T(23))
    assert starts == [T(10)]


def test_min_notice_and_horizon():
    starts = available_starts([(T(9), T(17))], [], duration=M(60), earliest=T(13, 5), latest=T(14))
    assert starts == [T(13, 15), T(13, 30), T(13, 45), T(14)]


def test_never_spans_lunch_break():
    starts = available_starts([(T(9), T(12)), (T(13), T(17))], [], duration=M(120), earliest=T(0), latest=T(23))
    assert T(10) in starts and T(10, 15) not in starts and T(11) not in starts and T(13) in starts


def test_odd_interval_start_rounds_up():
    assert available_starts([(T(8, 40), T(9, 30))], [], duration=M(30), earliest=T(0),
                            latest=T(23))[0] == T(8, 45)


def test_sorted_and_unique_across_touching_intervals():
    starts = available_starts([(T(9), T(10)), (T(9, 30), T(10, 30))], [], duration=M(15), earliest=T(0), latest=T(23))
    assert starts == sorted(set(starts))


WEEKDAYS_9_TO_5 = {"weekly_hours": {key: ([{"start": "09:00", "end": "17:00"}] if index < 5 else [])
                                    for index, key in enumerate(business_hours.WEEKDAY_KEYS)}}


@pytest.mark.asyncio
async def test_open_intervals_use_global_business_hours(monkeypatch):
    schedule = business_hours.build_schedule({**WEEKDAYS_9_TO_5, "timezone": "UTC"})
    get_schedule = AsyncMock(return_value=schedule)
    monkeypatch.setattr(business_hours, "get_schedule", get_schedule)
    # Fri 4 Dec 2026 to Mon 7 Dec 2026
    intervals = await booking_slots.open_intervals(T(0, day=4), T(0, day=8), scheduling.Settings(timezone="UTC"))
    assert get_schedule.await_args.args == (None,)
    assert intervals == [(T(9, day=4), T(17, day=4)), (T(9, day=7), T(17, day=7))]


@pytest.mark.asyncio
async def test_open_intervals_exclude_global_closure(monkeypatch):
    schedule = business_hours.build_schedule({**WEEKDAYS_9_TO_5, "timezone": "UTC"}, {date(2026, 12, 4)})
    monkeypatch.setattr(business_hours, "get_schedule", AsyncMock(return_value=schedule))
    intervals = await booking_slots.open_intervals(T(0, day=4), T(0, day=8), scheduling.Settings(timezone="UTC"))
    assert intervals == [(T(9, day=7), T(17, day=7))]


@pytest.mark.asyncio
async def test_open_intervals_fall_back_to_settings_hours_on_weekdays(monkeypatch):
    monkeypatch.setattr(business_hours, "get_schedule", AsyncMock(return_value=None))
    settings = scheduling.Settings(timezone="Australia/Brisbane", day_start_hour=8, day_end_hour=18)
    intervals = await booking_slots.open_intervals(T(0, day=4), T(0, day=8), settings)
    # Brisbane is UTC+10. Weekdays 08:00-18:00 local, clipped to the UTC window 4 Dec 00:00 - 8 Dec 00:00:
    # Fri 4 (Thu 22:00 - Fri 08:00 UTC), Mon 7 (Sun 22:00 - Mon 08:00), Tue 8 (Mon 22:00 - ...).
    assert intervals == [(T(0, day=4), T(8, day=4)), (T(22, day=6), T(8, day=7)), (T(22, day=7), T(0, day=8))]


@pytest.mark.asyncio
async def test_open_intervals_clipped_to_window(monkeypatch):
    schedule = business_hours.build_schedule({**WEEKDAYS_9_TO_5, "timezone": "UTC"})
    monkeypatch.setattr(business_hours, "get_schedule", AsyncMock(return_value=schedule))
    intervals = await booking_slots.open_intervals(T(12, day=4), T(10, day=7), scheduling.Settings(timezone="UTC"))
    assert intervals == [(T(12, day=4), T(17, day=4)), (T(9, day=7), T(10, day=7))]


def test_dst_day_has_no_duplicate_or_missing_starts():
    # Sydney clocks go forward on Sun 4 Oct 2026 at 02:00 -> 03:00. Business hours 08:00-10:00 local
    # are 21:00-23:00 UTC on Sat 3 Oct.
    schedule = business_hours.build_schedule({"weekly_hours": {key: [{"start": "08:00", "end": "10:00"}]
                                                               for key in business_hours.WEEKDAY_KEYS},
                                              "timezone": "Australia/Sydney"})
    intervals = [(start.replace(tzinfo=None), end.replace(tzinfo=None)) for start, end in
                 business_hours.iter_open_intervals(schedule, datetime(2026, 10, 3, 12, 0), max_days=1)][:1]
    starts = available_starts(intervals, [], duration=M(60), earliest=datetime(2026, 10, 1), latest=datetime(2026, 11, 1))
    assert len(starts) == len(set(starts)) == 5


@pytest.mark.asyncio
async def test_technician_slots_group_by_local_day_and_exclude_busy(monkeypatch):
    schedule = business_hours.build_schedule({**WEEKDAYS_9_TO_5, "timezone": "UTC"})
    monkeypatch.setattr(business_hours, "get_schedule", AsyncMock(return_value=schedule))
    monkeypatch.setattr(repo, "list_between", AsyncMock(return_value=[
        {"id": 5, "status": "scheduled", "starts_at": T(9, day=7), "ends_at": T(16, day=7)},
        {"id": 6, "status": "cancelled", "starts_at": T(16, day=7), "ends_at": T(17, day=7)}]))
    monkeypatch.setattr(repo, "list_busy_between", AsyncMock(return_value=[
        {"starts_at": T(9, day=8), "ends_at": T(17, day=8)}]))
    settings = scheduling.Settings(timezone="UTC", booking_min_notice_minutes=0, booking_horizon_days=30)
    slots = await booking_slots.technician_slots(3, date(2026, 12, 7), 3, 60, settings, now=T(0, day=7))
    assert slots[date(2026, 12, 7)] == [T(16, day=7)]
    assert slots[date(2026, 12, 8)] == []
    assert slots[date(2026, 12, 9)][0] == T(9, day=9) and len(slots[date(2026, 12, 9)]) == 29
    again = await booking_slots.technician_slots(3, date(2026, 12, 7), 1, 60, settings, now=T(0, day=7),
                                                 exclude_appointment_id=5)
    assert again[date(2026, 12, 7)][0] == T(9, day=7)


@pytest.mark.asyncio
async def test_technician_slots_respect_min_notice(monkeypatch):
    schedule = business_hours.build_schedule({**WEEKDAYS_9_TO_5, "timezone": "UTC"})
    monkeypatch.setattr(business_hours, "get_schedule", AsyncMock(return_value=schedule))
    monkeypatch.setattr(repo, "list_between", AsyncMock(return_value=[]))
    monkeypatch.setattr(repo, "list_busy_between", AsyncMock(return_value=[]))
    settings = scheduling.Settings(timezone="UTC", booking_min_notice_minutes=120, booking_horizon_days=30)
    slots = await booking_slots.technician_slots(3, date(2026, 12, 7), 1, 30, settings, now=T(10, 5, day=7))
    assert slots[date(2026, 12, 7)][0] == T(12, 15, day=7)


ALL_DAY = {"weekly_hours": {key: [{"start": "00:00", "end": "24:00"}] for key in business_hours.WEEKDAY_KEYS},
           "timezone": "UTC"}


@pytest.mark.asyncio
async def test_a_start_late_in_the_day_is_offered_and_accepted_alike(monkeypatch):
    """A start whose length runs past local midnight is offered in the week view and accepted when the
    single day is checked again on confirm; busy time just after midnight blocks it in both."""

    monkeypatch.setattr(business_hours, "get_schedule", AsyncMock(return_value=business_hours.build_schedule(ALL_DAY)))
    monkeypatch.setattr(repo, "list_between", AsyncMock(return_value=[]))
    busy = AsyncMock(return_value=[])
    monkeypatch.setattr(repo, "list_busy_between", busy)
    settings = scheduling.Settings(timezone="UTC", booking_min_notice_minutes=0, booking_horizon_days=30)
    late = T(23, 30, day=7)
    week = await booking_slots.technician_slots(3, date(2026, 12, 7), 7, 60, settings, now=T(0, day=7))
    day = await booking_slots.technician_slots(3, date(2026, 12, 7), 1, 60, settings, now=T(0, day=7))
    assert late in week[date(2026, 12, 7)] and late in day[date(2026, 12, 7)]

    async def busy_after_midnight(start, end, **_):
        block = {"starts_at": T(0, 15, day=8), "ends_at": T(1, day=8)}
        return [block] if start < block["ends_at"] and end > block["starts_at"] else []

    monkeypatch.setattr(repo, "list_busy_between", busy_after_midnight)
    week = await booking_slots.technician_slots(3, date(2026, 12, 7), 7, 60, settings, now=T(0, day=7))
    day = await booking_slots.technician_slots(3, date(2026, 12, 7), 1, 60, settings, now=T(0, day=7))
    assert late not in week[date(2026, 12, 7)] and late not in day[date(2026, 12, 7)]


SYDNEY_EARLY = {"weekly_hours": {key: [{"start": "00:00", "end": "06:00"}] for key in business_hours.WEEKDAY_KEYS},
                "timezone": "Australia/Sydney"}


@pytest.mark.asyncio
@pytest.mark.parametrize("day, first_utc, last_utc, count", [
    # Clocks go forward 02:00 -> 03:00: 00:00-06:00 local is five real hours.
    (date(2026, 10, 4), datetime(2026, 10, 3, 14), datetime(2026, 10, 3, 18), 17),
    # Clocks go back 03:00 -> 02:00: 00:00-06:00 local is seven real hours.
    (date(2026, 4, 5), datetime(2026, 4, 4, 13), datetime(2026, 4, 4, 19), 25),
])
async def test_starts_across_a_daylight_saving_change(monkeypatch, day, first_utc, last_utc, count):
    monkeypatch.setattr(business_hours, "get_schedule",
                        AsyncMock(return_value=business_hours.build_schedule(SYDNEY_EARLY)))
    monkeypatch.setattr(repo, "list_between", AsyncMock(return_value=[]))
    monkeypatch.setattr(repo, "list_busy_between", AsyncMock(return_value=[]))
    settings = scheduling.Settings(timezone="Australia/Sydney", booking_min_notice_minutes=0, booking_horizon_days=60)
    slots = await booking_slots.technician_slots(3, day - timedelta(days=1), 3, 60, settings,
                                                 now=datetime(day.year, day.month, 1) - timedelta(days=7))
    starts = slots[day]
    assert (starts[0], starts[-1], len(starts)) == (first_utc, last_utc, count)
    assert len(set(starts)) == len(starts) and all(b - a == M(15) for a, b in zip(starts, starts[1:]))
    # every start belongs to that local day, and none is listed under the days around it
    assert all(scheduling.to_local(start, settings.zone).date() == day for start in starts)
    assert not set(starts) & (set(slots[day - timedelta(days=1)]) | set(slots[day + timedelta(days=1)]))


@pytest.mark.asyncio
async def test_open_intervals_fallback_skips_holiday_days(monkeypatch):
    from app.services import holidays

    monkeypatch.setattr(business_hours, "get_schedule", AsyncMock(return_value=None))
    monkeypatch.setattr(holidays, "ensure_cache_current", AsyncMock())
    holidays.set_cache([{"id": 1, "name": "Staff Day", "starts_on": date(2026, 12, 7), "ends_on": date(2026, 12, 7)}])
    try:
        intervals = await booking_slots.open_intervals(
            T(0, day=4), T(0, day=8), scheduling.Settings(timezone="UTC", day_start_hour=9, day_end_hour=17)
        )
    finally:
        holidays.set_cache([])
    # Fri 4 open; Mon 7 is a holiday.
    assert intervals == [(T(9, day=4), T(17, day=4))]
