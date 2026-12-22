from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

from app.services import holidays


def _christmas(**overrides):
    record = {"id": 1, "name": "Christmas 2026", "starts_on": date(2026, 12, 18), "ends_on": date(2027, 1, 11)}
    record.update(overrides)
    return record


@pytest.fixture(autouse=True)
def _reset_cache():
    holidays.set_cache([])
    yield
    holidays.set_cache([])


def test_active_on_inclusive_bounds():
    holidays.set_cache([_christmas()])
    assert holidays.active_holidays(date(2026, 12, 18))
    assert holidays.active_holidays(date(2027, 1, 11))
    assert not holidays.active_holidays(date(2026, 12, 17))
    assert not holidays.active_holidays(date(2027, 1, 12))


def test_today_uses_default_timezone(monkeypatch):
    monkeypatch.setattr(holidays.business_hours, "default_timezone_name", lambda: "Australia/Brisbane")
    monkeypatch.setattr(holidays, "_utcnow", lambda: datetime(2026, 12, 17, 20, 0, tzinfo=timezone.utc))
    assert holidays.today() == date(2026, 12, 18)


def test_tokens_when_inactive_are_empty():
    holidays.set_cache([_christmas()])
    tokens = holidays.holiday_tokens(date(2026, 12, 1))
    assert tokens == {
        "holiday": "",
        "holiday.name": "",
        "holiday.names": "",
        "holiday.starts": "",
        "holiday.ends": "",
        "holiday.reopens": "",
    }


def test_tokens_reopens_day_after():
    holidays.set_cache([_christmas()])
    tokens = holidays.holiday_tokens(date(2026, 12, 25))
    assert tokens["holiday"] == "true"
    assert tokens["holiday.name"] == "Christmas 2026"
    assert tokens["holiday.starts"] == "Friday 18 December 2026"
    assert tokens["holiday.ends"] == "Monday 11 January 2027"
    assert tokens["holiday.reopens"] == "Tuesday 12 January 2027"


def test_overlap_name_matches_any():
    holidays.set_cache([
        _christmas(),
        {"id": 2, "name": "Staff Day", "starts_on": date(2026, 12, 24), "ends_on": date(2026, 12, 24)},
    ])
    day = date(2026, 12, 24)
    assert holidays.name_is_active("  christmas 2026 ", day)
    assert holidays.name_is_active("STAFF DAY", day)
    assert not holidays.name_is_active("Easter", day)
    assert holidays.holiday_tokens(day)["holiday.name"] == "Christmas 2026"
    assert holidays.holiday_tokens(day)["holiday.names"] == "Christmas 2026, Staff Day"


def test_holiday_dates_expands_every_day():
    holidays.set_cache([_christmas()])
    days = holidays.holiday_dates()
    assert len(days) == 25
    assert date(2026, 12, 18) in days and date(2027, 1, 11) in days


@pytest.mark.parametrize(
    ("name", "starts", "ends", "expected"),
    [
        ("Christmas", date(2026, 12, 18), date(2026, 12, 17), "The last closed day must be on or after the first."),
        ("Long", date(2026, 1, 1), date(2027, 1, 3), "A holiday can be at most 366 days long."),
        ("   ", date(2026, 1, 1), date(2026, 1, 1), "Enter a name for the holiday."),
        ("Christmas", None, date(2026, 1, 1), "Enter the first closed day."),
        ("Christmas", date(2026, 1, 1), None, "Enter the last closed day."),
        ("x" * 151, date(2026, 1, 1), date(2026, 1, 1), "Keep the name to 150 characters or fewer."),
        ("Christmas", date(2026, 12, 18), date(2027, 1, 11), None),
    ],
)
def test_validate(name, starts, ends, expected):
    assert holidays.validate(name, starts, ends) == expected
