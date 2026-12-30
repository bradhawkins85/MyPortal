"""Storage for BitLocker recovery keys (:mod:`app.services.rmm_recovery_keys`).

No key is stored here: each row names the credential vault secret that holds it."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from app.core.database import db


async def is_enabled(company_id: int) -> bool:
    row = await db.fetch_one("SELECT is_enabled FROM rmm_recovery_key_settings WHERE company_id = %s", (company_id,))
    return bool(row and row["is_enabled"])


async def any_enabled() -> bool:
    return await db.fetch_one("SELECT company_id FROM rmm_recovery_key_settings WHERE is_enabled = 1 LIMIT 1") is not None


async def set_enabled(company_id: int, enabled: bool, *, user_id: int | None, now: datetime) -> None:
    values = (int(enabled), user_id, now, company_id)
    if await db.fetch_one("SELECT company_id FROM rmm_recovery_key_settings WHERE company_id = %s", (company_id,)):
        await db.execute("UPDATE rmm_recovery_key_settings SET is_enabled = %s, updated_by_user_id = %s, updated_at = %s "
                         "WHERE company_id = %s", values)
        return
    await db.execute("INSERT INTO rmm_recovery_key_settings (is_enabled, updated_by_user_id, updated_at, company_id) "
                     "VALUES (%s, %s, %s, %s)", values)


# --------------------------------------------------------------------------- #
# Scans
# --------------------------------------------------------------------------- #


async def list_agents_due(*, run_source: str, received_before: datetime, requested_before: datetime,
                          seen_after: datetime, limit: int) -> list[dict[str, Any]]:
    """Connected Windows agents to scan, in companies that save recovery keys and have their vault on."""

    rows = await db.fetch_all(
        "SELECT g.* FROM rmm_agents g JOIN companies c ON c.id = g.company_id "
        "JOIN rmm_recovery_key_settings k ON k.company_id = g.company_id AND k.is_enabled = 1 "
        "JOIN company_credential_features f ON f.company_id = g.company_id AND f.enabled = 1 "
        "LEFT JOIN rmm_recovery_scans s ON s.agent_id = g.id AND s.company_id = g.company_id "
        "WHERE g.status = 'active' AND COALESCE(c.archived, 0) = 0 AND LOWER(g.os) = 'windows' "
        "AND g.last_seen_utc >= %s "
        "AND (s.received_at IS NULL OR s.received_at < %s) "
        "AND (s.scan_requested_at IS NULL OR s.scan_requested_at < %s) "
        "AND NOT EXISTS (SELECT 1 FROM rmm_script_runs r WHERE r.agent_id = g.id AND r.run_source = %s "
        "AND r.status IN ('queued', 'dispatched', 'running')) "
        "ORDER BY s.received_at IS NOT NULL, s.received_at, g.id LIMIT %s",
        (seen_after, received_before, requested_before, run_source, int(limit)),
    )
    return [dict(row) for row in rows or []]


async def _ensure_scan(agent_id: int, company_id: int) -> None:
    row = await db.fetch_one("SELECT company_id FROM rmm_recovery_scans WHERE agent_id = %s", (agent_id,))
    if row and int(row["company_id"]) == company_id:
        return
    # A device moved to another company starts afresh there.
    await db.execute("DELETE FROM rmm_recovery_scans WHERE agent_id = %s", (agent_id,))
    await db.execute("INSERT INTO rmm_recovery_scans (agent_id, company_id) VALUES (%s, %s)", (agent_id, company_id))


async def mark_scan_requested(agent_id: int, company_id: int, now: datetime) -> None:
    await _ensure_scan(agent_id, company_id)
    await db.execute("UPDATE rmm_recovery_scans SET scan_requested_at = %s WHERE agent_id = %s", (now, agent_id))


async def save_scan(agent_id: int, company_id: int, *, drives: list[dict[str, Any]] | None, problem: str | None,
                    now: datetime) -> None:
    """``drives`` of ``None`` means they could not be read, so the last known ones stay."""

    await _ensure_scan(agent_id, company_id)
    if drives is None:
        await db.execute("UPDATE rmm_recovery_scans SET problem = %s, received_at = %s WHERE agent_id = %s",
                         (problem, now, agent_id))
        return
    await db.execute("UPDATE rmm_recovery_scans SET drives_json = %s, problem = %s, received_at = %s WHERE agent_id = %s",
                     (json.dumps(drives), problem, now, agent_id))


def _scan_row(row: dict[str, Any]) -> dict[str, Any]:
    item = dict(row)
    raw = item.pop("drives_json", None)
    item["drives"] = json.loads(raw) if raw else None
    return item


async def list_scans(company_id: int) -> list[dict[str, Any]]:
    """The company's active Windows devices, each with its latest scan if it has one."""

    rows = await db.fetch_all(
        "SELECT g.id AS agent_id, g.asset_id, g.hostname, a.name AS asset_name, s.drives_json, s.problem, s.received_at "
        "FROM rmm_agents g LEFT JOIN assets a ON a.id = g.asset_id AND a.company_id = g.company_id "
        "LEFT JOIN rmm_recovery_scans s ON s.agent_id = g.id AND s.company_id = g.company_id "
        "WHERE g.company_id = %s AND g.status = 'active' AND LOWER(g.os) = 'windows' ORDER BY g.id",
        (company_id,),
    )
    return [_scan_row(row) for row in rows or []]


# --------------------------------------------------------------------------- #
# Keys
# --------------------------------------------------------------------------- #


async def list_keys(company_id: int) -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        "SELECT k.*, a.name AS asset_name, u.email AS last_viewed_by FROM rmm_recovery_keys k "
        "LEFT JOIN assets a ON a.id = k.asset_id AND a.company_id = k.company_id "
        "LEFT JOIN users u ON u.id = k.last_viewed_by_user_id "
        "WHERE k.company_id = %s ORDER BY k.is_current DESC, k.device_name, k.drive, k.id",
        (company_id,),
    )
    return [dict(row) for row in rows or []]


async def list_agent_keys(company_id: int, agent_id: int) -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        "SELECT * FROM rmm_recovery_keys WHERE company_id = %s AND agent_id = %s ORDER BY id", (company_id, agent_id),
    )
    return [dict(row) for row in rows or []]


async def get_key(company_id: int, key_id: int) -> dict[str, Any] | None:
    row = await db.fetch_one(
        "SELECT k.*, a.name AS asset_name FROM rmm_recovery_keys k "
        "LEFT JOIN assets a ON a.id = k.asset_id AND a.company_id = k.company_id "
        "WHERE k.company_id = %s AND k.id = %s", (company_id, key_id),
    )
    return dict(row) if row else None


async def add_key(values: dict[str, Any]) -> int:
    return await db.execute_returning_lastrowid(
        "INSERT INTO rmm_recovery_keys (company_id, agent_id, asset_id, device_name, drive, protector_id, credential_id, "
        "is_current, saved_at, last_seen_at) VALUES (%s, %s, %s, %s, %s, %s, %s, 1, %s, %s)",
        (values["company_id"], values["agent_id"], values["asset_id"], values["device_name"], values["drive"],
         values["protector_id"], values["credential_id"], values["now"], values["now"]),
    )


async def mark_seen(key_id: int, *, asset_id: int | None, device_name: str, drive: str, now: datetime) -> None:
    await db.execute(
        "UPDATE rmm_recovery_keys SET is_current = 1, asset_id = %s, device_name = %s, drive = %s, last_seen_at = %s "
        "WHERE id = %s", (asset_id, device_name, drive, now, key_id),
    )


async def mark_replaced(key_ids: list[int]) -> None:
    if key_ids:
        await db.execute_many("UPDATE rmm_recovery_keys SET is_current = 0 WHERE id = %s", [(key_id,) for key_id in key_ids])


async def mark_viewed(company_id: int, key_id: int, *, user_id: int, now: datetime) -> None:
    await db.execute(
        "UPDATE rmm_recovery_keys SET last_viewed_at = %s, last_viewed_by_user_id = %s WHERE company_id = %s AND id = %s",
        (now, user_id, company_id, key_id),
    )
