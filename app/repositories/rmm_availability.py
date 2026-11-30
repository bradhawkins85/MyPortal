"""RMM device availability (:mod:`app.services.rmm_availability`)."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Iterable

from app.core.database import db

_BATCH = 500


async def claim_slot(slot: datetime) -> bool:
    """Record ``slot`` as sampled; False when it (or a later one) already was."""

    claimed = await db.execute_rowcount(
        "UPDATE rmm_availability_sampler SET last_sampled_at = %s "
        "WHERE id = 1 AND (last_sampled_at IS NULL OR last_sampled_at < %s)",
        (slot, slot),
    )
    if claimed:
        return True
    if await db.fetch_one("SELECT id FROM rmm_availability_sampler WHERE id = 1"):
        return False
    try:
        await db.execute("INSERT INTO rmm_availability_sampler (id, last_sampled_at) VALUES (1, %s)", (slot,))
    except Exception:  # noqa: BLE001 - another instance created the row first
        return False
    return True


def _batches(values: list[int]) -> Iterable[list[int]]:
    for start in range(0, len(values), _BATCH):
        yield values[start:start + _BATCH]


async def add_minutes(day: date, agents: list[dict[str, Any]], online_ids: set[int], minutes: int) -> None:
    """Add ``minutes`` observed to each agent's day, and online for ``online_ids``."""

    by_id = {int(agent["id"]): agent for agent in agents}
    ids = sorted(by_id)
    existing: set[int] = set()
    for batch in _batches(ids):
        placeholders = ", ".join(["%s"] * len(batch))
        rows = await db.fetch_all(
            "SELECT agent_id FROM rmm_agent_availability WHERE day = %s "
            "AND agent_id IN (" + placeholders + ")",  # nosec B608 - placeholders only
            (day, *batch),
        )
        existing.update(int(row["agent_id"]) for row in rows or [])
    for agent_id in ids:
        if agent_id in existing:
            continue
        agent = by_id[agent_id]
        await db.execute(
            "INSERT INTO rmm_agent_availability (agent_id, day, company_id, asset_id, observed_minutes, "
            "online_minutes) VALUES (%s, %s, %s, %s, %s, %s)",
            (agent_id, day, int(agent["company_id"]), agent.get("asset_id"), minutes,
             minutes if agent_id in online_ids else 0),
        )
    known = [agent_id for agent_id in ids if agent_id in existing]
    for batch in _batches(known):
        placeholders = ", ".join(["%s"] * len(batch))
        await db.execute(
            "UPDATE rmm_agent_availability SET observed_minutes = observed_minutes + %s "
            "WHERE day = %s AND agent_id IN (" + placeholders + ")",  # nosec B608 - placeholders only
            (minutes, day, *batch),
        )
    online = [agent_id for agent_id in known if agent_id in online_ids]
    for batch in _batches(online):
        placeholders = ", ".join(["%s"] * len(batch))
        await db.execute(
            "UPDATE rmm_agent_availability SET online_minutes = online_minutes + %s "
            "WHERE day = %s AND agent_id IN (" + placeholders + ")",  # nosec B608 - placeholders only
            (minutes, day, *batch),
        )


async def device_totals(company_id: int, start: date, end: date) -> list[dict[str, Any]]:
    """Each device's observed and online minutes from ``start`` up to (not including) ``end``."""

    rows = await db.fetch_all(
        "SELECT v.agent_id, MAX(v.asset_id) AS asset_id, SUM(v.observed_minutes) AS observed_minutes, "
        "SUM(v.online_minutes) AS online_minutes, MAX(g.hostname) AS hostname, MAX(g.os) AS os, "
        "MAX(g.status) AS agent_status, MAX(g.last_seen_utc) AS last_seen_utc, MAX(a.name) AS asset_name "
        "FROM rmm_agent_availability v "
        "LEFT JOIN rmm_agents g ON g.id = v.agent_id LEFT JOIN assets a ON a.id = v.asset_id "
        "WHERE v.company_id = %s AND v.day >= %s AND v.day < %s GROUP BY v.agent_id",
        (company_id, start, end),
    )
    return [dict(row) for row in rows or []]


async def daily_totals(company_id: int, start: date, end: date) -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        "SELECT day, SUM(observed_minutes) AS observed_minutes, SUM(online_minutes) AS online_minutes "
        "FROM rmm_agent_availability WHERE company_id = %s AND day >= %s AND day < %s GROUP BY day ORDER BY day",
        (company_id, start, end),
    )
    return [dict(row) for row in rows or []]


async def update_scans(company_id: int) -> list[dict[str, Any]]:
    """Each active agent's latest Windows update scan."""

    rows = await db.fetch_all(
        "SELECT s.agent_id, s.missing_count, s.reboot_pending, s.received_at "
        "FROM rmm_windows_update_scans s JOIN rmm_agents g ON g.id = s.agent_id "
        "WHERE g.company_id = %s AND g.status = 'active'",
        (company_id,),
    )
    return [dict(row) for row in rows or []]


async def failing_checks(company_id: int) -> int:
    row = await db.fetch_one(
        "SELECT COUNT(*) AS total FROM rmm_check_states s JOIN rmm_agents g ON g.id = s.agent_id "
        "WHERE g.company_id = %s AND g.status = 'active' AND s.status = 'failing'",
        (company_id,),
    )
    return int((row or {}).get("total") or 0)


async def prune(before: date) -> None:
    await db.execute("DELETE FROM rmm_agent_availability WHERE day < %s", (before,))
