"""Storage for Fail2ban blocks on a UniFi gateway (see ``app.features.fail2ban.gateway``)."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Iterable

from app.core.database import db

RULE_NEVER_BLOCK = "never_block"
RULE_AUTO_UNBLOCK = "auto_unblock"
RULE_ACTIONS = (RULE_NEVER_BLOCK, RULE_AUTO_UNBLOCK)

STATE_DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "clear_pending": False,
    "last_attempt_at": None,
    "last_success_at": None,
    "last_error": None,
    "last_note": None,
    "ipv4_count": 0,
    "ipv6_count": 0,
}


async def get_state() -> dict[str, Any]:
    row = await db.fetch_one(
        "SELECT enabled, clear_pending, last_attempt_at, last_success_at, last_error, last_note, "
        "ipv4_count, ipv6_count FROM fail2ban_gateway_state WHERE id = 1"
    )
    state = dict(STATE_DEFAULTS)
    if row:
        state.update({key: row.get(key) for key in STATE_DEFAULTS})
        state["enabled"] = bool(state["enabled"])
        state["clear_pending"] = bool(state["clear_pending"])
    return state


async def _ensure_state() -> None:
    if await db.fetch_one("SELECT id FROM fail2ban_gateway_state WHERE id = 1"):
        return
    try:
        await db.execute("INSERT INTO fail2ban_gateway_state (id, enabled, clear_pending) VALUES (1, 0, 0)")
    except Exception:
        # Another worker may have added the row between the check and the insert.
        if not await db.fetch_one("SELECT id FROM fail2ban_gateway_state WHERE id = 1"):
            raise


async def set_enabled(enabled: bool, *, user_id: int | None, now: datetime) -> None:
    """Switch syncing on or off; switching off asks the next sync to empty the gateway lists."""

    await _ensure_state()
    await db.execute(
        "UPDATE fail2ban_gateway_state SET enabled = ?, clear_pending = ?, last_error = NULL, last_note = NULL, "
        "updated_at = ?, updated_by = ? WHERE id = 1",
        (1 if enabled else 0, 0 if enabled else 1, now, user_id),
    )


async def record_success(*, now: datetime, note: str | None, ipv4_count: int, ipv6_count: int) -> None:
    await _ensure_state()
    await db.execute(
        "UPDATE fail2ban_gateway_state SET last_attempt_at = ?, last_success_at = ?, last_error = NULL, "
        "last_note = ?, ipv4_count = ?, ipv6_count = ? WHERE id = 1",
        (now, now, note[:500] if note else None, ipv4_count, ipv6_count),
    )


async def record_failure(*, now: datetime, error: str) -> None:
    await _ensure_state()
    await db.execute(
        "UPDATE fail2ban_gateway_state SET last_attempt_at = ?, last_error = ? WHERE id = 1",
        (now, error[:500]),
    )


async def record_cleared(*, now: datetime) -> None:
    await db.execute(
        "UPDATE fail2ban_gateway_state SET clear_pending = 0, last_attempt_at = ?, last_error = NULL, "
        "last_note = NULL, ipv4_count = 0, ipv6_count = 0, entries_json = NULL WHERE id = 1 AND enabled = 0",
        (now,),
    )


async def get_entries() -> list[str]:
    """Addresses that were on the gateway after the last update that reached it."""

    row = await db.fetch_one("SELECT entries_json FROM fail2ban_gateway_state WHERE id = 1")
    try:
        entries = json.loads((row or {}).get("entries_json") or "[]")
    except (TypeError, ValueError):
        return []
    return [str(entry) for entry in entries] if isinstance(entries, list) else []


async def save_entries(entries: Iterable[str]) -> None:
    await _ensure_state()
    await db.execute(
        "UPDATE fail2ban_gateway_state SET entries_json = ? WHERE id = 1", (json.dumps(sorted(entries)),)
    )


async def list_rules() -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        "SELECT id, action, network, note, created_at FROM fail2ban_gateway_rules "
        "ORDER BY action DESC, network ASC, id ASC"
    )
    return [dict(row) for row in rows or []]


async def get_rule(rule_id: int) -> dict[str, Any] | None:
    row = await db.fetch_one(
        "SELECT id, action, network, note FROM fail2ban_gateway_rules WHERE id = ?", (rule_id,)
    )
    return dict(row) if row else None


async def find_rule(action: str, network: str) -> dict[str, Any] | None:
    row = await db.fetch_one(
        "SELECT id, action, network, note FROM fail2ban_gateway_rules WHERE action = ? AND network = ?",
        (action, network),
    )
    return dict(row) if row else None


async def create_rule(*, action: str, network: str, note: str | None, user_id: int | None, now: datetime) -> int:
    return await db.execute_returning_lastrowid(
        "INSERT INTO fail2ban_gateway_rules (action, network, note, created_at, created_by) "
        "VALUES (?, ?, ?, ?, ?)",
        (action, network, note, now, user_id),
    )


async def delete_rule(rule_id: int) -> None:
    await db.execute("DELETE FROM fail2ban_gateway_rules WHERE id = ?", (rule_id,))


async def list_kept() -> list[dict[str, Any]]:
    """Every address a keep-blocked jail has blocked; ``released_at`` is set once Fail2ban let it go."""

    rows = await db.fetch_all(
        "SELECT id, network, jail, first_blocked_at, released_at FROM fail2ban_gateway_kept "
        "ORDER BY first_blocked_at DESC, id DESC"
    )
    return [dict(row) for row in rows or []]


async def add_kept(entries: Iterable[tuple[str, str]], *, now: datetime) -> None:
    for network, jail in entries:
        # A concurrent "Update now" may add the same row; the unique key keeps one.
        if db.is_sqlite():
            sql = "INSERT OR IGNORE INTO fail2ban_gateway_kept (network, jail, first_blocked_at) VALUES (?, ?, ?)"
        else:
            sql = "INSERT IGNORE INTO fail2ban_gateway_kept (network, jail, first_blocked_at) VALUES (?, ?, ?)"
        await db.execute(sql, (network, jail, now))


async def set_released(ids: Iterable[int], released_at: datetime | None) -> None:
    for kept_id in ids:
        await db.execute("UPDATE fail2ban_gateway_kept SET released_at = ? WHERE id = ?", (released_at, kept_id))


async def delete_kept(ids: Iterable[int]) -> None:
    for kept_id in ids:
        await db.execute("DELETE FROM fail2ban_gateway_kept WHERE id = ?", (kept_id,))


async def delete_kept_network(network: str) -> None:
    await db.execute("DELETE FROM fail2ban_gateway_kept WHERE network = ?", (network,))
