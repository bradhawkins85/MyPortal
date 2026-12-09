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
