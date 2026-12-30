"""When a drive fills up, worked out from one free-space reading a day.

Pure rules, with no storage: :mod:`app.services.rmm_disk_forecasts` keeps the
readings. The aim is to stay quiet unless a drive is really filling: one large
copy is not a trend, and a drive that is cleared every week never fills.
"""

from __future__ import annotations

import re
import statistics
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Mapping, Sequence

HISTORY_DAYS = 30
# The periods tried, longest first; the first with a steady loss is used.
PERIODS = (30, 14, 7)
MIN_READINGS = 7
MIN_SPAN_DAYS = 6
HORIZON_DAYS = 90
STALE_DAYS = 7
# Shares of the drive's size.
RESIZED = 0.02
CLEARED = 0.05
MIN_LOSS = 0.01
# The smaller half of a period must lose at least this share of the larger.
STEADY = 1 / 3

STATUSES = {
    "filling": "Filling up",
    "steady": "Not filling up",
    "varies": "Cleared regularly",
    "learning": "Learning",
}

_DRIVE_LETTER = re.compile(r"^([A-Za-z]):?\\?$")


@dataclass(frozen=True)
class Reading:
    day: date
    total: int
    free: int


@dataclass(frozen=True)
class Trend:
    status: str
    readings: int
    daily_loss: int | None = None
    full_on: date | None = None


def normalise_drive(value: Any) -> str:
    """``c``, ``C:`` and ``C:\\`` are all drive ``C:``; mount points stay as given."""

    text = str(value or "").strip()
    match = _DRIVE_LETTER.match(text)
    if match:
        return match.group(1).upper() + ":"
    if len(text) > 1:
        text = text.rstrip("/") or "/"
    return text


def as_date(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, date):
        return value if type(value) is date else value.date()  # datetime is a date too
    return date.fromisoformat(str(value)[:10])


def _daily_loss(readings: Sequence[Reading]) -> float:
    """Bytes lost a day: the median slope between every pair of days."""

    return statistics.median(
        (first.free - second.free) / (second.day - first.day).days
        for index, first in enumerate(readings) for second in readings[index + 1:]
    )


def _steady_loss(readings: Sequence[Reading]) -> float | None:
    if len(readings) < MIN_READINGS or (readings[-1].day - readings[0].day).days < MIN_SPAN_DAYS:
        return None
    middle = readings[0].day + (readings[-1].day - readings[0].day) / 2
    half = min(readings, key=lambda item: abs((item.day - middle).days))
    losses = sorted((readings[0].free - half.free, half.free - readings[-1].free))
    if losses[0] <= 0 or losses[0] < losses[1] * STEADY:
        return None
    if sum(losses) < readings[-1].total * MIN_LOSS:
        return None
    rate = _daily_loss(readings)
    return rate if rate > 0 else None


def find_trend(readings: Sequence[Reading], today: date) -> Trend:
    """The trend of one drive's readings, which are oldest first, one a day."""

    recent = [item for item in readings if (today - item.day).days <= HISTORY_DAYS and item.total > 0]
    if not recent or (today - recent[-1].day).days > STALE_DAYS:
        return Trend("learning", 0)
    start, cleared = 0, 0
    for index in range(1, len(recent)):
        before, after = recent[index - 1], recent[index]
        if abs(after.total - before.total) > before.total * RESIZED:
            start, cleared = index, 0
        elif after.free - before.free > after.total * CLEARED:
            start, cleared = index, cleared + 1
    if cleared > 1:
        return Trend("varies", len(recent))
    recent = recent[start:]
    latest = recent[-1]
    for period in PERIODS:
        rate = _steady_loss([item for item in recent if (latest.day - item.day).days < period])
        if rate is None:
            continue
        days = int(latest.free / rate)
        if days > HORIZON_DAYS:
            return Trend("steady", len(recent), daily_loss=round(rate))
        return Trend("filling", len(recent), daily_loss=round(rate), full_on=latest.day + timedelta(days=days))
    if len(recent) < MIN_READINGS or (latest.day - recent[0].day).days < MIN_SPAN_DAYS:
        return Trend("learning", len(recent))
    return Trend("steady", len(recent))


def days_left(forecast: Mapping[str, Any], today: date) -> int | None:
    """Days until a stored forecast's drive is full, or None without a date."""

    full_on = as_date(forecast.get("full_on"))
    read_on = as_date(forecast.get("read_on"))
    if forecast.get("status") != "filling" or full_on is None:
        return None
    if read_on is None or (today - read_on).days > STALE_DAYS:
        return None
    return max(0, (full_on - today).days)


def size_label(value: float) -> str:
    """A size in the unit people say it in: ``850 MB``, ``4.1 GB`` or ``1.8 TB``."""

    size = max(0.0, float(value))
    for unit, step in (("TB", 1024 ** 4), ("GB", 1024 ** 3)):
        if size >= step:
            return f"{size / step:.1f}".rstrip("0").rstrip(".") + f" {unit}"
    return f"{size / 1024 ** 2:.0f} MB"


def date_label(value: date) -> str:
    return f"{value.day} {value:%b %Y}"


def when_label(days: int) -> str:
    if days == 0:
        return "Any time now"
    return f"In about {days} day{'s' if days != 1 else ''}"


def describe(forecast: Mapping[str, Any], today: date) -> str:
    """One drive's forecast as a check result."""

    drive = str(forecast.get("drive") or "")
    days = days_left(forecast, today)
    if days is not None:
        when = "any time now" if days == 0 else f"in about {days} day{'s' if days != 1 else ''}"
        return (f"{drive} fills up {when}, losing {size_label(forecast.get('daily_loss_bytes') or 0)} a day "
                f"({size_label(forecast.get('free_bytes') or 0)} free)")
    status = forecast.get("status")
    if status == "varies":
        return f"{drive} is cleared regularly, so it has no forecast"
    if status == "steady":
        return f"{drive} is not filling up within {HORIZON_DAYS} days"
    return f"{drive} needs {MIN_READINGS} days of readings for a forecast"
