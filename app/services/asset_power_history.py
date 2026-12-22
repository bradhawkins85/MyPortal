"""The asset page's power and sign-in chart (like MeshCentral's 7-day view)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import date, datetime, timedelta, timezone
from typing import Any

from app.core.logging import log_warning
from app.repositories import asset_power as asset_power_repo
from app.services.asset_presence import as_utc


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def format_duration(seconds: float) -> str:
    """``2 h 05 min`` style; under a minute reads ``under 1 min``."""
    minutes = int(seconds // 60)
    if minutes < 1:
        return "under 1 min"
    days, minutes = divmod(minutes, 24 * 60)
    hours, minutes = divmod(minutes, 60)
    parts = []
    if days:
        parts.append(f"{days} d")
    if hours or days:
        parts.append(f"{hours} h")
    parts.append(f"{minutes:02d} min" if hours or days else f"{minutes} min")
    return " ".join(parts)


def build_context(
    rows: Iterable[Mapping[str, Any]],
    *,
    now: datetime | None = None,
    days: int = asset_power_repo.HISTORY_DAYS,
    since: datetime | None = None,
    until: datetime | None = None,
) -> dict[str, Any]:
    """Sessions (UTC ISO strings, oldest first) and a summary for the chart.

    The window is the ``days`` up to now, or ``since``–``until`` for a chosen
    date range. The latest session reaches "now" when the device checked in
    within the session gap, so the bar of a device that is on runs to the
    present.
    """
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    end = min(until.astimezone(timezone.utc), current) if until else current
    since = since.astimezone(timezone.utc) if since else end - timedelta(days=days)
    sessions: list[dict[str, Any]] = []
    for row in rows:
        started, ended = as_utc(row.get("started_at")), as_utc(row.get("ended_at"))
        if not started or not ended or ended < started:
            continue
        sessions.append({"start": started, "end": ended, "user": str(row.get("console_user") or "")})
    sessions.sort(key=lambda item: item["start"])
    online = bool(sessions) and current - sessions[-1]["end"] <= asset_power_repo.SESSION_GAP
    if online:
        sessions[-1]["end"] = max(sessions[-1]["end"], current)
        sessions[-1]["ongoing"] = True

    on_seconds = 0.0
    signed_in_seconds = 0.0
    users: list[str] = []
    for item in sessions:
        clipped = (min(item["end"], end) - max(item["start"], since)).total_seconds()
        if clipped > 0:
            on_seconds += clipped
            if item["user"]:
                signed_in_seconds += clipped
        if item["user"] and item["end"] >= since and item["start"] <= end and item["user"] not in users:
            users.append(item["user"])

    return {
        "days": days,
        "now": _iso(current),
        "since": _iso(since),
        "until": _iso(end),
        "online": online,
        "sessions": [
            {
                "start": _iso(item["start"]),
                "end": _iso(item["end"]),
                "user": item["user"],
                "ongoing": bool(item.get("ongoing")),
            }
            for item in sessions
        ],
        "recent": [
            {
                "start": _iso(item["start"]),
                "end": _iso(item["end"]),
                "user": item["user"],
                "ongoing": bool(item.get("ongoing")),
                "duration": format_duration((item["end"] - item["start"]).total_seconds()),
            }
            for item in reversed(sessions)
            if item["end"] >= since and item["start"] <= end
        ],
        "on_time": format_duration(on_seconds),
        "signed_in_time": format_duration(signed_in_seconds),
        "users": users,
    }


RANGE_CHOICES = (7, 14, 30, 60, 90, 180, 365)


def range_choices(retention: int) -> list[int]:
    """Day ranges the chart offers: the standard ones within ``retention``, and
    ``retention`` itself, so all the kept history can be shown. Every standard
    range is offered when history is kept forever (``retention`` 0)."""
    if retention <= 0:
        return list(RANGE_CHOICES)
    choices = [days for days in RANGE_CHOICES if days < retention]
    choices.append(retention)
    return choices


def chosen_range(requested: Any, choices: list[int]) -> int:
    """The requested range when offered, else 7 days (or the shortest choice)."""
    try:
        days = int(str(requested or "").strip())
    except ValueError:
        days = 0
    if days in choices:
        return days
    default = asset_power_repo.HISTORY_DAYS
    return default if default in choices else choices[0]


# The longest date range the chart draws, one row per day.
MAX_CUSTOM_DAYS = 366


class RangeError(ValueError):
    """A chosen date range that cannot be shown; the message is for the user."""


def _parse_date(value: Any, label: str) -> date:
    text = str(value or "").strip()
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise RangeError(f"Enter a valid {label} date.") from exc


def _tz_offset(value: Any) -> int:
    """``Date.getTimezoneOffset`` minutes (behind UTC), within ±14 hours; else 0."""
    try:
        offset = int(str(value or "0").strip() or 0)
    except ValueError:
        return 0
    return offset if -14 * 60 <= offset <= 14 * 60 else 0


def _format_date(value: date) -> str:
    return f"{value.day} {value.strftime('%b %Y')}"


def custom_range(
    start_value: Any,
    end_value: Any,
    tz_value: Any,
    *,
    now: datetime,
    retention: int,
) -> dict[str, Any]:
    """The UTC window for the viewer's local dates ``start``–``end`` (inclusive).

    Raises :class:`RangeError` for a range that is invalid, in the future,
    older than the history kept or longer than :data:`MAX_CUSTOM_DAYS`.
    """
    first = _parse_date(start_value, "start")
    last = _parse_date(end_value, "end")
    if last < first:
        raise RangeError("The end date must be on or after the start date.")
    offset = _tz_offset(tz_value)
    local_today = (now - timedelta(minutes=offset)).date()
    if first > local_today:
        raise RangeError("The start date cannot be in the future.")
    last = min(last, local_today)
    days = (last - first).days + 1
    if days > MAX_CUSTOM_DAYS:
        raise RangeError(f"Choose a range of {MAX_CUSTOM_DAYS} days or fewer.")
    if retention > 0 and first < local_today - timedelta(days=retention):
        raise RangeError(f"History is kept for {retention} days, so choose a start date within that.")

    def _utc_midnight(day: date) -> datetime:
        return datetime(day.year, day.month, day.day, tzinfo=timezone.utc) + timedelta(minutes=offset)

    return {
        "start": first.isoformat(),
        "end": last.isoformat(),
        "tz": offset,
        "days": days,
        "since": _utc_midnight(first),
        "until": _utc_midnight(last + timedelta(days=1)),
        "label": _format_date(first) if days == 1 else f"{_format_date(first)} to {_format_date(last)}",
    }


async def asset_context(
    asset_id: int,
    requested_days: Any = None,
    *,
    requested_from: Any = None,
    requested_to: Any = None,
    requested_tz: Any = None,
) -> dict[str, Any]:
    """The chart context for ``asset_id``; empty history if the lookup fails.

    ``requested_from``/``requested_to`` (local ``YYYY-MM-DD`` dates, with the
    viewer's ``Date.getTimezoneOffset`` in ``requested_tz``) choose a date
    range in place of the fixed day ranges.
    """
    now = datetime.now(timezone.utc)
    retention = asset_power_repo.retention_days()
    choices = range_choices(retention)
    days = chosen_range(requested_days, choices)
    custom = None
    range_error = ""
    if str(requested_from or "").strip() or str(requested_to or "").strip():
        try:
            custom = custom_range(
                requested_from, requested_to, requested_tz, now=now, retention=retention
            )
        except RangeError as exc:
            range_error = str(exc)
    if custom:
        since, until, days = custom["since"], custom["until"], custom["days"]
    else:
        until = now
        since = now - timedelta(days=days)
    try:
        rows = await asset_power_repo.list_sessions(
            asset_id, since=since - timedelta(days=1), until=until
        )
    except Exception as exc:  # noqa: BLE001 - history must never break the asset page
        log_warning("Could not load asset power history", asset_id=asset_id, error=str(exc))
        rows = []
    context = build_context(rows, now=now, days=days, since=since, until=until)
    context["ranges"] = choices
    context["retention_days"] = retention
    context["custom"] = (
        {key: custom[key] for key in ("start", "end", "tz", "label")} if custom else None
    )
    context["range_error"] = range_error
    context["form"] = {
        "start": custom["start"] if custom else str(requested_from or "").strip()[:10],
        "end": custom["end"] if custom else str(requested_to or "").strip()[:10],
        "max": now.date().isoformat(),
        "min": (now.date() - timedelta(days=retention)).isoformat() if retention > 0 else "",
    }
    return context
