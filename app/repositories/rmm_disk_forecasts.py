"""Storage for disk space forecasts (:mod:`app.services.rmm_disk_forecasts`)."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Mapping, Sequence

from app.core.database import db
from app.core.stats_database import SAMPLES_TABLE, stats_db


async def save_days(agent_id: int, day: date, drives: Mapping[str, tuple[int, int]]) -> None:
    """Keep each drive's ``(total, free)`` for a day; a later reading that day replaces it."""

    rows = await db.fetch_all(
        "SELECT id, drive FROM rmm_disk_days WHERE agent_id = %s AND day = %s", (int(agent_id), day)
    )
    existing = {str(row["drive"]): int(row["id"]) for row in rows}
    for drive, (total, free) in drives.items():
        if drive in existing:
            await db.execute(
                "UPDATE rmm_disk_days SET total_bytes = %s, free_bytes = %s WHERE id = %s",
                (int(total), int(free), existing[drive]),
            )
        else:
            await add_day(agent_id, drive, day, total, free)


async def add_day(agent_id: int, drive: str, day: date, total: int, free: int) -> None:
    await db.execute(
        "INSERT INTO rmm_disk_days (agent_id, drive, day, total_bytes, free_bytes) VALUES (%s, %s, %s, %s, %s)",
        (int(agent_id), drive, day, int(total), int(free)),
    )


async def list_days(agent_id: int, since: date) -> list[dict[str, Any]]:
    return await db.fetch_all(
        "SELECT drive, day, total_bytes, free_bytes FROM rmm_disk_days "
        "WHERE agent_id = %s AND day >= %s ORDER BY drive, day",
        (int(agent_id), since),
    )


async def save_forecasts(agent_id: int, forecasts: Sequence[Mapping[str, Any]], now: datetime) -> None:
    """Replace a device's forecasts; drives it no longer has are dropped."""

    existing = {str(row["drive"]): int(row["id"]) for row in await list_for_agent(agent_id)}
    for item in forecasts:
        values = (item["total_bytes"], item["free_bytes"], item["status"], item["readings"], item["daily_loss_bytes"],
                  item["full_on"], item["read_on"], now)
        forecast_id = existing.pop(str(item["drive"]), None)
        if forecast_id is not None:
            await db.execute(
                "UPDATE rmm_disk_forecasts SET total_bytes = %s, free_bytes = %s, status = %s, readings = %s, "
                "daily_loss_bytes = %s, full_on = %s, read_on = %s, updated_at = %s WHERE id = %s",
                (*values, forecast_id),
            )
        else:
            await db.execute(
                "INSERT INTO rmm_disk_forecasts (total_bytes, free_bytes, status, readings, daily_loss_bytes, "
                "full_on, read_on, updated_at, agent_id, drive) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (*values, int(agent_id), item["drive"]),
            )
    for forecast_id in existing.values():
        await db.execute("DELETE FROM rmm_disk_forecasts WHERE id = %s", (forecast_id,))


async def list_for_agent(agent_id: int) -> list[dict[str, Any]]:
    return await db.fetch_all(
        "SELECT id, agent_id, drive, total_bytes, free_bytes, status, readings, daily_loss_bytes, full_on, read_on "
        "FROM rmm_disk_forecasts WHERE agent_id = %s ORDER BY drive",
        (int(agent_id),),
    )


async def list_for_company(company_id: int) -> list[dict[str, Any]]:
    """Every drive on a company's active devices, with the device's name."""

    return await db.fetch_all(
        "SELECT f.id, f.agent_id, f.drive, f.total_bytes, f.free_bytes, f.status, f.readings, f.daily_loss_bytes, "
        "f.full_on, f.read_on, a.asset_id, a.hostname, s.name AS asset_name "
        "FROM rmm_disk_forecasts f JOIN rmm_agents a ON a.id = f.agent_id "
        "LEFT JOIN assets s ON s.id = a.asset_id "
        "WHERE a.company_id = %s AND a.status = 'active' ORDER BY f.id",
        (int(company_id),),
    )


async def list_filling(full_by: date) -> list[dict[str, Any]]:
    """Drives on every company's active devices that fill up by a date."""

    return await db.fetch_all(
        "SELECT f.agent_id, f.drive, f.free_bytes, f.status, f.daily_loss_bytes, f.full_on, f.read_on "
        "FROM rmm_disk_forecasts f JOIN rmm_agents a ON a.id = f.agent_id "
        "WHERE a.status = 'active' AND f.status = 'filling' AND f.full_on <= %s ORDER BY f.full_on, f.id",
        (full_by,),
    )


async def count_days() -> dict[int, int]:
    """How many days each active device has readings for."""

    rows = await db.fetch_all(
        "SELECT a.id AS agent_id, COUNT(DISTINCT d.day) AS days FROM rmm_agents a "
        "LEFT JOIN rmm_disk_days d ON d.agent_id = a.id WHERE a.status = 'active' GROUP BY a.id"
    )
    return {int(row["agent_id"]): int(row["days"] or 0) for row in rows}


async def prune(before: date) -> int:
    return await db.execute_rowcount("DELETE FROM rmm_disk_days WHERE day < %s", (before,))


# --------------------------------------------------------------------------- #
# Device stats (stats database)
# --------------------------------------------------------------------------- #


async def stats_agents(since: datetime) -> set[int]:
    """Devices that reported disk space to the stats database since a time."""

    rows = await stats_db.fetch_all(
        "SELECT DISTINCT agent_id FROM " + SAMPLES_TABLE + " "  # nosec B608 - fixed table name
        "WHERE sampled_at >= %s AND metric = 'disk_free_bytes'",
        (since,),
    )
    return {int(row["agent_id"]) for row in rows}


async def stats_days(agent_id: int, since: datetime, until: datetime) -> list[dict[str, Any]]:
    """A device's average free space per drive and day, in bytes and percent."""

    return await stats_db.fetch_all(
        "SELECT instance, metric, DATE(sampled_at) AS day, AVG(value) AS value FROM " + SAMPLES_TABLE + " "  # nosec B608
        "WHERE agent_id = %s AND metric IN ('disk_free_bytes', 'disk_free_percent') "
        "AND sampled_at >= %s AND sampled_at < %s GROUP BY instance, metric, DATE(sampled_at)",
        (int(agent_id), since, until),
    )
