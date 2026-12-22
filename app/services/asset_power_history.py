"""The asset page's power and sign-in chart (like MeshCentral's 7-day view)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta, timezone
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
) -> dict[str, Any]:
    """Sessions (UTC ISO strings, oldest first) and a summary for the chart.

    The latest session reaches "now" when the device checked in within the
    session gap, so the bar of a device that is on runs to the present.
    """
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    since = current - timedelta(days=days)
    sessions: list[dict[str, Any]] = []
    for row in rows:
        start, end = as_utc(row.get("started_at")), as_utc(row.get("ended_at"))
        if not start or not end or end < start:
            continue
        sessions.append({"start": start, "end": end, "user": str(row.get("console_user") or "")})
    sessions.sort(key=lambda item: item["start"])
    online = bool(sessions) and current - sessions[-1]["end"] <= asset_power_repo.SESSION_GAP
    if online:
        sessions[-1]["end"] = max(sessions[-1]["end"], current)
        sessions[-1]["ongoing"] = True

    on_seconds = 0.0
    signed_in_seconds = 0.0
    users: list[str] = []
    for item in sessions:
        clipped = (min(item["end"], current) - max(item["start"], since)).total_seconds()
        if clipped > 0:
            on_seconds += clipped
            if item["user"]:
                signed_in_seconds += clipped
        if item["user"] and item["end"] >= since and item["user"] not in users:
            users.append(item["user"])

    return {
        "days": days,
        "now": _iso(current),
        "since": _iso(since),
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
            if item["end"] >= since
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


async def asset_context(asset_id: int, requested_days: Any = None) -> dict[str, Any]:
    """The chart context for ``asset_id``; empty history if the lookup fails."""
    now = datetime.now(timezone.utc)
    retention = asset_power_repo.retention_days()
    choices = range_choices(retention)
    days = chosen_range(requested_days, choices)
    try:
        rows = await asset_power_repo.list_sessions(asset_id, days=days, now=now)
    except Exception as exc:  # noqa: BLE001 - history must never break the asset page
        log_warning("Could not load asset power history", asset_id=asset_id, error=str(exc))
        rows = []
    context = build_context(rows, now=now, days=days)
    context["ranges"] = choices
    context["retention_days"] = retention
    return context
