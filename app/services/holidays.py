"""Holiday periods: when the provider is closed.

Holidays are kept in a small in-process cache so the (synchronous) template
renderer can ask "is today a holiday?" without touching the database. "Today"
is the local date in the portal's default time zone; a holiday covers its
first and last closed day inclusive.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from time import monotonic
from typing import Any

from loguru import logger

from app.repositories import holidays as holidays_repo
from app.services import business_hours

MAX_NAME_LENGTH = 150
MAX_SPAN_DAYS = 366
_CACHE_SECONDS = 60.0

_cache: list[dict[str, Any]] = []
_loaded_at: float | None = None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def today() -> date:
    """The current local date in the portal's default time zone."""

    zone = business_hours.resolve_zone(business_hours.default_timezone_name())
    return _utcnow().astimezone(zone).date()


def validate(name: str | None, starts_on: date | None, ends_on: date | None) -> str | None:
    """Return a plain-English problem with the holiday, or ``None`` when it is valid."""

    cleaned = str(name or "").strip()
    if not cleaned:
        return "Enter a name for the holiday."
    if len(cleaned) > MAX_NAME_LENGTH:
        return f"Keep the name to {MAX_NAME_LENGTH} characters or fewer."
    if starts_on is None:
        return "Enter the first closed day."
    if ends_on is None:
        return "Enter the last closed day."
    if ends_on < starts_on:
        return "The last closed day must be on or after the first."
    if (ends_on - starts_on).days + 1 > MAX_SPAN_DAYS:
        return f"A holiday can be at most {MAX_SPAN_DAYS} days long."
    return None


def set_cache(records: list[dict[str, Any]]) -> None:
    global _cache, _loaded_at
    _cache = [
        dict(record)
        for record in records
        if record.get("starts_on") and record.get("ends_on")
    ]
    _loaded_at = monotonic()


def invalidate() -> None:
    global _loaded_at
    _loaded_at = None


async def refresh_cache() -> None:
    try:
        records = await holidays_repo.list_holidays()
    except Exception as exc:  # pragma: no cover - holidays must never break rendering
        logger.warning("Failed to load holidays", error=str(exc))
        return
    set_cache(records)


async def ensure_cache_current() -> None:
    if _loaded_at is None or monotonic() - _loaded_at >= _CACHE_SECONDS:
        await refresh_cache()


async def after_change() -> None:
    """Reload holidays and drop cached business-hours schedules that include them."""

    await refresh_cache()
    business_hours.invalidate_cache()


def cached_holidays() -> list[dict[str, Any]]:
    return [dict(record) for record in _cache]


def active_holidays(on: date | None = None) -> list[dict[str, Any]]:
    day = on or today()
    active = [
        dict(record)
        for record in _cache
        if record["starts_on"] <= day <= record["ends_on"]
    ]
    active.sort(key=lambda record: (record["starts_on"], int(record.get("id") or 0)))
    return active


def name_is_active(name: str, on: date | None = None) -> bool:
    wanted = str(name or "").strip().casefold()
    if not wanted:
        return False
    return any(
        str(record.get("name") or "").strip().casefold() == wanted
        for record in active_holidays(on)
    )


def format_long_day(value: date) -> str:
    """A day as customers read it, e.g. ``Tuesday 12 January 2027``."""

    return f"{value:%A} {value.day} {value:%B %Y}"


def holiday_tokens(on: date | None = None) -> dict[str, str]:
    active = active_holidays(on)
    if not active:
        return {
            "holiday": "",
            "holiday.name": "",
            "holiday.names": "",
            "holiday.starts": "",
            "holiday.ends": "",
            "holiday.reopens": "",
        }
    first = active[0]
    return {
        "holiday": "true",
        "holiday.name": str(first.get("name") or ""),
        "holiday.names": ", ".join(str(record.get("name") or "") for record in active),
        "holiday.starts": format_long_day(first["starts_on"]),
        "holiday.ends": format_long_day(first["ends_on"]),
        "holiday.reopens": format_long_day(first["ends_on"] + timedelta(days=1)),
    }


def holiday_dates() -> frozenset[date]:
    days: set[date] = set()
    for record in _cache:
        day = record["starts_on"]
        while day <= record["ends_on"]:
            days.add(day)
            day += timedelta(days=1)
    return frozenset(days)
