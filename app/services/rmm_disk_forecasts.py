"""Disk space forecasts: when each drive on a device with an RMM agent fills up.

Every agent sends a hardware snapshot a day (:mod:`app.services.rmm_inventory`).
:func:`record_snapshot` keeps each drive's free space from it, one reading a
day, and works out the forecast (:mod:`app.services.rmm_disk_trend`). Once a
day :func:`tick` fills in days without a reading from the optional stats
database, so devices that already have a disk space check start with history.

Forecasts are shown on ``/rmm/disk-space`` and the asset page's Hardware
section, can fail a disk space check (:mod:`app.services.rmm_checks`) and feed
the findings (:mod:`app.services.rmm_findings`).
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable, Mapping

from app.core.logging import log_info, log_warning
from app.core.stats_database import stats_db
from app.repositories import rmm_disk_forecasts as repo
from app.services import rmm_disk_trend as trend
from app.services import singleton_jobs

SOON_DAYS = 14
KEEP_DAYS = 60
LEASE_NAME = "rmm_disk_history"
LEASE_SECONDS = 1800
_MAX_DRIVE = 128
_VARIANTS = {"steady": "success", "varies": "neutral", "learning": "info"}

_filled_on: date | None = None
_running: set[asyncio.Task[None]] = set()


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


# --------------------------------------------------------------------------- #
# Readings
# --------------------------------------------------------------------------- #


async def record_snapshot(agent_id: int, disks: Iterable[Mapping[str, Any]], collected_at: datetime) -> None:
    """Keep a snapshot's free space and update the device's forecasts."""

    drives = {}
    for disk in disks:
        name = trend.normalise_drive(disk.get("name"))
        total = int(disk.get("size_bytes") or 0)
        if name and len(name) <= _MAX_DRIVE and total > 0:
            drives[name] = (total, min(total, int(disk.get("free_bytes") or 0)))
    # A snapshot that could not read the disks must not clear the forecasts.
    if not drives:
        return
    await repo.save_days(agent_id, collected_at.date(), drives)
    await update_forecasts(agent_id, only=set(drives))


async def update_forecasts(agent_id: int, *, only: set[str] | None = None) -> None:
    """Work out a device's forecasts from its readings, for ``only`` the drives it still has."""

    now = _utcnow()
    today = now.date()
    by_drive: dict[str, list[trend.Reading]] = defaultdict(list)
    for row in await repo.list_days(agent_id, today - timedelta(days=trend.HISTORY_DAYS)):
        if only is None or row["drive"] in only:
            by_drive[str(row["drive"])].append(
                trend.Reading(trend.as_date(row["day"]), int(row["total_bytes"]), int(row["free_bytes"])))
    forecasts = []
    for drive, readings in by_drive.items():
        found = trend.find_trend(readings, today)
        latest = readings[-1]
        forecasts.append({
            "drive": drive, "total_bytes": latest.total, "free_bytes": latest.free, "status": found.status,
            "readings": found.readings, "daily_loss_bytes": found.daily_loss, "full_on": found.full_on,
            "read_on": latest.day,
        })
    await repo.save_forecasts(agent_id, forecasts, now)


def _days_from_stats(rows: Iterable[Mapping[str, Any]], known: Mapping[str, int]) -> dict[tuple[str, date], tuple[int, int]]:
    """``(total, free)`` by drive and day, from daily averages of free bytes and percent."""

    values: dict[tuple[str, date], dict[str, float]] = defaultdict(dict)
    for row in rows:
        drive = trend.normalise_drive(row["instance"])
        if drive and len(drive) <= _MAX_DRIVE:
            values[(drive, trend.as_date(row["day"]))][str(row["metric"])] = float(row["value"])
    days = {}
    for key, metrics in values.items():
        free, percent = metrics.get("disk_free_bytes"), metrics.get("disk_free_percent") or 0
        if free is None:
            continue
        total = free / percent * 100 if percent else 0
        current = known.get(key[0])
        # The percentage is rounded, so a size close to the known one is the same drive size.
        if current and (percent < 1 or abs(total - current) <= current * 0.05):
            total = current
        if total >= free and total > 0:
            days[key] = (round(total), round(free))
    return days


async def fill_from_stats() -> int:
    """Add past days that have no reading from the stats database. Returns how many."""

    if not await stats_db.ensure_connected():
        return 0
    today = _utcnow().date()
    midnight = datetime(today.year, today.month, today.day)
    reporting = await repo.stats_agents(midnight - timedelta(days=2))
    added = 0
    for agent_id, days in (await repo.count_days()).items():
        if agent_id not in reporting:
            continue
        try:
            # A device with little history gets everything there is, others only the last few days.
            back = trend.HISTORY_DAYS if days < trend.MIN_READINGS else 3
            stored = await repo.list_days(agent_id, today - timedelta(days=back))
            have = {(str(row["drive"]), trend.as_date(row["day"])) for row in stored}
            known = {str(row["drive"]): int(row["total_bytes"]) for row in stored}
            found = _days_from_stats(
                await repo.stats_days(agent_id, midnight - timedelta(days=back), midnight), known)
            # Without a snapshot yet, every drive counts; after one, only the drives it listed.
            missing = {key: value for key, value in found.items()
                       if key not in have and (not known or key[0] in known)}
            for (drive, day), (total, free) in missing.items():
                await repo.add_day(agent_id, drive, day, total, free)
            if missing:
                added += len(missing)
                await update_forecasts(agent_id, only=set(known) or None)
        except Exception as exc:  # noqa: BLE001 - one device must not stop the others
            log_warning("Could not fill in disk space history", agent_id=agent_id, error=str(exc))
    return added


async def _daily() -> None:
    global _filled_on
    today = _utcnow().date()
    try:
        if not await singleton_jobs.acquire(LEASE_NAME, LEASE_SECONDS):
            return
        added = await fill_from_stats()
        await repo.prune(today - timedelta(days=KEEP_DAYS))
        _filled_on = today
        if added:
            log_info("Disk space history filled in from device stats", readings=added)
    except Exception as exc:  # noqa: BLE001 - tried again on the next tick
        log_warning("Disk space history could not be updated", error=str(exc))


async def tick() -> None:
    """Start the daily job, in the background so other jobs on the tick don't wait."""

    if _filled_on == _utcnow().date() or _running:
        return
    task = asyncio.create_task(_daily())
    _running.add(task)
    task.add_done_callback(_running.discard)


# --------------------------------------------------------------------------- #
# Display
# --------------------------------------------------------------------------- #


def present(forecast: Mapping[str, Any], today: date) -> dict[str, Any]:
    """A forecast in the words the pages use."""

    total, free = int(forecast["total_bytes"]), int(forecast["free_bytes"])
    days = trend.days_left(forecast, today)
    read_on = trend.as_date(forecast["read_on"])
    status = str(forecast["status"])
    stale = (today - read_on).days > trend.STALE_DAYS
    if days is not None:
        label, variant = trend.when_label(days), "danger" if days <= SOON_DAYS else "warning"
    elif stale:
        label, variant = "No recent reading", "neutral"
    else:
        # A filling drive always has a date here, so only the other statuses are left.
        label, variant = trend.STATUSES.get(status, status), _VARIANTS.get(status, "neutral")
    loss = forecast.get("daily_loss_bytes")
    return {
        "drive": forecast["drive"],
        "asset_id": forecast.get("asset_id"),
        "device": forecast.get("asset_name") or forecast.get("hostname") or f"Agent {forecast.get('agent_id')}",
        "status": "stale" if stale else status,
        "label": label,
        "variant": variant,
        "days_left": days,
        "full_on": trend.as_date(forecast.get("full_on")) if days is not None else None,
        "full_on_label": trend.date_label(trend.as_date(forecast["full_on"])) if days is not None else None,
        "learning": f"{int(forecast['readings'])} of {trend.MIN_READINGS} days read"
        if status == "learning" and not stale and int(forecast["readings"]) < trend.MIN_READINGS else None,
        "total_bytes": total,
        "free_bytes": free,
        "used_percent": round(100 * (total - free) / total) if total else 0,
        "free_label": trend.size_label(free),
        "total_label": trend.size_label(total),
        "daily_loss_bytes": int(loss) if loss is not None and not stale else None,
        "daily_loss_label": f"{trend.size_label(loss)} a day" if loss and not stale else None,
        "read_on": read_on,
    }


async def company_report(company_id: int) -> dict[str, Any]:
    """A company's drives, the soonest to fill first, then the fullest."""

    today = _utcnow().date()
    drives = [present(row, today) for row in await repo.list_for_company(company_id)]
    drives.sort(key=lambda item: (item["days_left"] is None, item["days_left"] or 0, -item["used_percent"],
                                  str(item["device"]).casefold(), str(item["drive"])))
    dated = [item["days_left"] for item in drives if item["days_left"] is not None]
    return {
        "drives": drives,
        "soon": sum(1 for days in dated if days <= SOON_DAYS),
        "filling": len(dated),
        "learning": sum(1 for item in drives if item["status"] == "learning"),
        "soon_days": SOON_DAYS,
        "horizon_days": trend.HORIZON_DAYS,
        "min_readings": trend.MIN_READINGS,
    }


async def for_device(agent_id: int) -> dict[str, dict[str, Any]]:
    """A device's forecasts by drive, for its asset page."""

    today = _utcnow().date()
    return {str(row["drive"]): present(row, today) for row in await repo.list_for_agent(agent_id)}


async def filling_soon() -> list[dict[str, Any]]:
    """Drives on any company's devices that fill up within :data:`SOON_DAYS`."""

    today = _utcnow().date()
    rows = await repo.list_filling(today + timedelta(days=SOON_DAYS))
    return [{**row, "text": trend.describe(row, today)} for row in rows if trend.days_left(row, today) is not None]
