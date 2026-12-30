"""When a drive fills up, from one free-space reading a day."""

from datetime import date, datetime, timedelta

import pytest

from app.services import rmm_disk_trend as trend

TODAY = date(2026, 12, 30)
GB = 1024 ** 3


def readings(free_gb, total_gb=500, end=TODAY):
    """Readings for consecutive days ending on ``end``; None is a day without one."""
    start = end - timedelta(days=len(free_gb) - 1)
    return [trend.Reading(start + timedelta(days=index), total_gb * GB, round(free * GB))
            for index, free in enumerate(free_gb) if free is not None]


def find(free_gb, **kwargs):
    return trend.find_trend(readings(free_gb, **kwargs), TODAY)


def test_steady_loss_gives_a_date():
    found = find([100 - 4 * day for day in range(20)])  # 24 GB left, 4 GB a day
    assert (found.status, found.full_on) == ("filling", TODAY + timedelta(days=6))
    assert found.daily_loss == 4 * GB


def test_one_large_copy_is_not_a_trend():
    assert find([200] * 15 + [120] * 15).status == "steady"
    assert find([200] * 29 + [120]).status == "steady"
    assert find([200] + [120] * 29).status == "steady"


def test_a_drive_that_starts_filling_fast_uses_the_recent_rate():
    found = find([200] * 23 + [200 - 10 * day for day in range(7)])
    assert found.status == "filling" and found.daily_loss == 10 * GB
    assert found.full_on == TODAY + timedelta(days=14)


def test_a_weekly_backup_counts_but_not_from_one_week():
    weekly = [300 - 40 * (day // 7) for day in range(28)]
    assert find(weekly).status == "filling"
    assert find(weekly[-10:]).status == "steady"


def test_filling_that_stopped_is_steady():
    assert find([200 - 5 * day for day in range(15)] + [130] * 15).status == "steady"


def test_noise_is_not_a_trend():
    wobble = [100.0, 101.5, 99.0, 100.7, 99.5, 101.0, 100.1, 98.9, 100.4, 99.8] * 3
    assert find(wobble).status == "steady"


def test_one_odd_reading_does_not_move_the_rate():
    free = [200 - 2 * day for day in range(30)]
    free[20] = 150
    assert find(free).daily_loss == pytest.approx(2 * GB, rel=0.02)


def test_freed_space_starts_again():
    before = [100 - 5 * day for day in range(15)]
    assert find(before + [300, 299]).status == "learning"
    after = find(before + [300 - 10 * day for day in range(10)])
    assert after.status == "filling" and after.full_on == TODAY + timedelta(days=21)


def test_a_drive_cleared_every_week_has_no_date():
    assert find([100 - 10 * (day % 7) for day in range(28)]).status == "varies"


def test_a_resized_drive_starts_again():
    small = readings([100 - 5 * day for day in range(15)], end=TODAY - timedelta(days=3))
    large = readings([500, 495, 490], total_gb=1000)
    assert trend.find_trend(small + large, TODAY) == trend.Trend("learning", 3)


def test_learning_needs_a_week_of_readings():
    assert find([100 - 5 * day for day in range(6)]) == trend.Trend("learning", 6)
    assert find([100 - 5 * day for day in range(7)]).status == "filling"
    gaps = [100, None, None, 85, None, None, 70, None, None, 55]
    assert find(gaps).status == "learning"


def test_missed_days_are_allowed_for():
    free = [100 - 3 * day for day in range(20)]
    for day in (2, 3, 9, 15):
        free[day] = None
    found = find(free)
    assert found.daily_loss == 3 * GB and found.full_on == TODAY + timedelta(days=14)


def test_far_away_dates_are_not_given():
    found = find([400 - day * 0.5 for day in range(30)])
    assert (found.status, found.full_on) == ("steady", None)


def test_full_growing_and_unread_drives():
    assert find([6, 5, 4, 3, 2, 1, 0], total_gb=100).full_on == TODAY
    assert find([0] * 30).status == "steady"  # a mounted disc image is always full
    assert find([100 + day for day in range(30)]).status == "steady"
    assert find([100 - 5 * day for day in range(10)], end=TODAY - timedelta(days=8)) == trend.Trend("learning", 0)
    assert trend.find_trend([], TODAY) == trend.Trend("learning", 0)
    assert trend.find_trend([trend.Reading(TODAY, 0, 0)], TODAY) == trend.Trend("learning", 0)


def stored(**values):
    return {"drive": "C:", "status": "filling", "full_on": TODAY + timedelta(days=12), "read_on": TODAY,
            "daily_loss_bytes": round(4.1 * GB), "free_bytes": 50 * GB, **values}


def test_words():
    assert trend.describe(stored(), TODAY) == "C: fills up in about 12 days, losing 4.1 GB a day (50 GB free)"
    assert "in about 1 day," in trend.describe(stored(full_on=TODAY + timedelta(days=1)), TODAY)
    assert "any time now" in trend.describe(stored(full_on=TODAY - timedelta(days=2)), TODAY)
    assert trend.describe(stored(status="varies"), TODAY).startswith("C: is cleared regularly")
    assert trend.describe(stored(status="steady"), TODAY) == "C: is not filling up within 90 days"
    assert trend.describe(stored(status="learning"), TODAY) == "C: needs 7 days of readings for a forecast"


def test_days_left_counts_down_and_expires():
    assert trend.days_left(stored(), TODAY) == 12
    assert trend.days_left(stored(), TODAY + timedelta(days=5)) == 7
    assert trend.days_left(stored(), TODAY + timedelta(days=8)) is None  # not read for a week
    assert trend.days_left(stored(status="steady"), TODAY) is None
    assert trend.days_left(stored(full_on="2027-01-11", read_on="2026-12-30"), TODAY) == 12


def test_names_dates_and_sizes():
    assert [trend.normalise_drive(name) for name in ("c", "C:\\", "/var/", "/", "", None)] == [
        "C:", "C:", "/var", "/", "", ""]
    assert trend.as_date(datetime(2026, 12, 30, 5)) == trend.as_date("2026-12-30 05:00:00") == TODAY
    assert trend.as_date(None) is None
    assert [trend.size_label(size) for size in (0, 700 * 1024 ** 2, 4 * GB, 1.8 * 1024 * GB)] == [
        "0 MB", "700 MB", "4 GB", "1.8 TB"]
    assert trend.date_label(TODAY) == "30 Dec 2026"
