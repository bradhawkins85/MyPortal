"""Per-agent state for moving RustDesk installs under Chocolatey."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from app.core.database import db


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def seed(now: datetime | None = None) -> None:
    """Add a pending row for every active Windows agent that has RustDesk."""

    if db.is_sqlite():
        await db.execute(
            "INSERT OR IGNORE INTO rmm_rustdesk_conversions (agent_id, status, attempts, next_attempt_at) "
            "SELECT a.id, 'pending', 0, %s FROM rmm_agents a WHERE a.status = 'active' AND LOWER(a.os) = 'windows' "
            "AND (EXISTS (SELECT 1 FROM rmm_device_software s WHERE s.agent_id = a.id AND LOWER(s.name) LIKE 'rustdesk%%') "
            "OR EXISTS (SELECT 1 FROM rmm_remote_sessions r WHERE r.agent_id = a.id AND r.provider = 'rustdesk'))",
            (now or _utcnow(),),
        )
        return
    await db.execute(
        "INSERT IGNORE INTO rmm_rustdesk_conversions (agent_id, status, attempts, next_attempt_at) "
        "SELECT a.id, 'pending', 0, %s FROM rmm_agents a WHERE a.status = 'active' AND LOWER(a.os) = 'windows' "
        "AND (EXISTS (SELECT 1 FROM rmm_device_software s WHERE s.agent_id = a.id AND LOWER(s.name) LIKE 'rustdesk%%') "
        "OR EXISTS (SELECT 1 FROM rmm_remote_sessions r WHERE r.agent_id = a.id AND r.provider = 'rustdesk'))",
        (now or _utcnow(),),
    )


async def list_running() -> list[dict[str, Any]]:
    return list(await db.fetch_all("SELECT * FROM rmm_rustdesk_conversions WHERE status = 'running'", ()))


async def list_due(now: datetime, limit: int) -> list[dict[str, Any]]:
    return list(await db.fetch_all(
        "SELECT * FROM rmm_rustdesk_conversions WHERE status = 'pending' AND next_attempt_at <= %s "
        "ORDER BY next_attempt_at, agent_id LIMIT %s",
        (now, int(limit)),
    ))


async def mark_running(agent_id: int, run_id: int) -> None:
    await db.execute(
        "UPDATE rmm_rustdesk_conversions SET status = 'running', last_run_id = %s, updated_at = %s WHERE agent_id = %s",
        (run_id, _utcnow(), agent_id),
    )


async def mark_done(agent_id: int, outcome: str) -> None:
    await db.execute(
        "UPDATE rmm_rustdesk_conversions SET status = 'done', outcome = %s, last_error = NULL, updated_at = %s "
        "WHERE agent_id = %s",
        (outcome, _utcnow(), agent_id),
    )


async def mark_retry(agent_id: int, *, next_attempt_at: datetime, error: str, count_attempt: bool) -> None:
    await db.execute(
        "UPDATE rmm_rustdesk_conversions SET status = 'pending', attempts = attempts + %s, next_attempt_at = %s, "
        "last_error = %s, updated_at = %s WHERE agent_id = %s",
        (1 if count_attempt else 0, next_attempt_at, error[:1024], _utcnow(), agent_id),
    )


async def agent_has_active_run(agent_id: int) -> bool:
    row = await db.fetch_one(
        "SELECT 1 AS found FROM rmm_script_runs WHERE agent_id = %s AND status IN ('queued', 'dispatched', 'running') LIMIT 1",
        (agent_id,),
    )
    return row is not None


async def asset_has_live_session(asset_id: int, now: datetime | None = None) -> bool:
    """Whether someone is connected, or connecting, to the device through RustDesk."""

    row = await db.fetch_one(
        "SELECT 1 AS found FROM rmm_remote_sessions WHERE asset_id = %s AND provider = 'rustdesk' "
        "AND status IN ('activating', 'ready') AND expires_at > %s LIMIT 1",
        (asset_id, now or _utcnow()),
    )
    return row is not None


async def list_installations() -> list[dict[str, Any]]:
    """Active agents with RustDesk, their reported version and conversion state."""

    return list(await db.fetch_all(
        "SELECT a.id AS agent_id, a.hostname, a.os, a.last_seen_utc, a.asset_id, a.company_id, "
        "s.name AS asset_name, co.name AS company_name, "
        "(SELECT MAX(sw.version) FROM rmm_device_software sw WHERE sw.agent_id = a.id "
        "AND LOWER(sw.name) LIKE 'rustdesk%%') AS version, "
        "c.status AS conversion_status, c.outcome, c.attempts, c.last_error, c.next_attempt_at, "
        "c.updated_at AS conversion_updated_at "
        "FROM rmm_agents a "
        "LEFT JOIN rmm_rustdesk_conversions c ON c.agent_id = a.id "
        "LEFT JOIN assets s ON s.id = a.asset_id "
        "LEFT JOIN companies co ON co.id = a.company_id "
        "WHERE a.status = 'active' AND ("
        "EXISTS (SELECT 1 FROM rmm_device_software sw2 WHERE sw2.agent_id = a.id AND LOWER(sw2.name) LIKE 'rustdesk%%') "
        "OR (c.agent_id IS NOT NULL AND COALESCE(c.outcome, '') <> 'absent')) "
        "ORDER BY co.name, s.name, a.hostname, a.id",
        (),
    ))


async def get_installation(agent_id: int) -> dict[str, Any] | None:
    """One active agent's RustDesk install and conversion state; None when it has no RustDesk."""

    return await db.fetch_one(
        "SELECT a.id AS agent_id, a.hostname, a.os, c.status AS conversion_status, c.outcome, c.last_error "
        "FROM rmm_agents a "
        "LEFT JOIN rmm_rustdesk_conversions c ON c.agent_id = a.id "
        "WHERE a.id = %s AND a.status = 'active' AND ("
        "EXISTS (SELECT 1 FROM rmm_device_software sw WHERE sw.agent_id = a.id AND LOWER(sw.name) LIKE 'rustdesk%%') "
        "OR (c.agent_id IS NOT NULL AND COALESCE(c.outcome, '') <> 'absent'))",
        (int(agent_id),),
    )


async def request_now(agent_ids: list[int], now: datetime | None = None) -> None:
    """Make each agent's conversion due now, starting it afresh unless a run is under way."""

    if not agent_ids:
        return
    now = now or _utcnow()
    for agent_id in agent_ids:
        if db.is_sqlite():
            await db.execute(
                "INSERT OR IGNORE INTO rmm_rustdesk_conversions (agent_id, status, attempts, next_attempt_at) "
                "VALUES (%s, 'pending', 0, %s)",
                (agent_id, now),
            )
        else:
            await db.execute(
                "INSERT IGNORE INTO rmm_rustdesk_conversions (agent_id, status, attempts, next_attempt_at) "
                "VALUES (%s, 'pending', 0, %s)",
                (agent_id, now),
            )
        await db.execute(
            "UPDATE rmm_rustdesk_conversions SET status = 'pending', attempts = 0, next_attempt_at = %s, "
            "outcome = NULL, last_error = NULL, updated_at = %s WHERE status <> 'running' AND agent_id = %s",
            (now, now, agent_id),
        )


async def get(agent_id: int) -> dict[str, Any] | None:
    return await db.fetch_one("SELECT * FROM rmm_rustdesk_conversions WHERE agent_id = %s", (agent_id,))
