"""Blocks asked for on the Fail2ban page (see ``app.features.fail2ban.blocks``)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from app.core.database import db

PENDING = "pending"
APPLIED = "applied"
FAILED = "failed"


async def list_isps() -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        "SELECT id, isp_key, isp_name, active, created_at FROM fail2ban_isp_blocks ORDER BY isp_name ASC"
    )
    return [{**dict(row), "active": bool(row["active"])} for row in rows or []]


async def get_isp(isp_block_id: int) -> dict[str, Any] | None:
    row = await db.fetch_one(
        "SELECT id, isp_key, isp_name, active FROM fail2ban_isp_blocks WHERE id = ?", (isp_block_id,)
    )
    return {**dict(row), "active": bool(row["active"])} if row else None


async def block_isp(*, key: str, name: str, user_id: int | None, now: datetime) -> int:
    """Start blocking an ISP, or start again after it was stopped; returns its id."""

    row = await db.fetch_one("SELECT id FROM fail2ban_isp_blocks WHERE isp_key = ?", (key,))
    if row:
        await db.execute(
            "UPDATE fail2ban_isp_blocks SET active = 1, created_at = ?, created_by = ? WHERE id = ?",
            (now, user_id, row["id"]),
        )
        return int(row["id"])
    return await db.execute_returning_lastrowid(
        "INSERT INTO fail2ban_isp_blocks (isp_key, isp_name, active, created_at, created_by) VALUES (?, ?, 1, ?, ?)",
        (key, name, now, user_id),
    )


async def stop_isp(isp_block_id: int) -> None:
    await db.execute("UPDATE fail2ban_isp_blocks SET active = 0 WHERE id = ?", (isp_block_id,))


async def list_requests() -> list[dict[str, Any]]:
    """Every request that belongs to an ISP or still needs attention."""

    rows = await db.fetch_all(
        "SELECT id, network, isp_block_id, status, error, requested_at, completed_at FROM fail2ban_block_requests "
        "WHERE isp_block_id IS NOT NULL OR status <> 'applied' ORDER BY id ASC"
    )
    return [dict(row) for row in rows or []]


async def list_pending(limit: int) -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        "SELECT id, network FROM fail2ban_block_requests WHERE status = 'pending' ORDER BY id ASC LIMIT ?", (limit,)
    )
    return [dict(row) for row in rows or []]


async def add_request(
    network: str, *, isp_block_id: int | None, user_id: int | None, now: datetime
) -> int:
    return await db.execute_returning_lastrowid(
        "INSERT INTO fail2ban_block_requests (network, isp_block_id, status, requested_at, requested_by) "
        "VALUES (?, ?, 'pending', ?, ?)",
        (network, isp_block_id, now, user_id),
    )


async def finish_request(request_id: int, *, error: str | None, now: datetime) -> None:
    await db.execute(
        "UPDATE fail2ban_block_requests SET status = ?, error = ?, completed_at = ? "
        "WHERE id = ? AND status = 'pending'",
        (FAILED if error else APPLIED, error[:255] if error else None, now, request_id),
    )


async def delete_request(request_id: int) -> None:
    """Forget a finished request so that the same range can be asked for again."""

    await db.execute("DELETE FROM fail2ban_block_requests WHERE id = ? AND status <> 'pending'", (request_id,))
