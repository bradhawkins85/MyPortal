"""Storage for personal MCP access tokens."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from app.core.database import db


async def create_token(
    *,
    user_id: int,
    name: str,
    token_hash: str,
    token_hint: str,
    can_write: bool,
    expires_at: datetime,
    created_at: datetime,
) -> int:
    return int(
        await db.execute_returning_lastrowid(
            """
            INSERT INTO mcp_access_tokens
                (user_id, name, token_hash, token_hint, can_write, expires_at, created_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            """,
            (user_id, name, token_hash, token_hint, int(can_write), expires_at, created_at),
        )
    )


async def get_by_hash(token_hash: str) -> dict[str, Any] | None:
    row = await db.fetch_one(
        "SELECT id, user_id, can_write, expires_at, last_used_at FROM mcp_access_tokens WHERE token_hash = %s",
        (token_hash,),
    )
    return dict(row) if row else None


async def list_for_user(user_id: int) -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        """
        SELECT id, name, token_hint, can_write, expires_at, last_used_at, created_at
        FROM mcp_access_tokens
        WHERE user_id = %s
        ORDER BY created_at DESC, id DESC
        """,
        (user_id,),
    )
    return [dict(row) for row in rows]


async def mark_used(token_id: int, used_at: datetime) -> None:
    await db.execute(
        "UPDATE mcp_access_tokens SET last_used_at = %s WHERE id = %s", (used_at, token_id)
    )


async def delete_token(user_id: int, token_id: int) -> bool:
    return bool(
        await db.execute_rowcount(
            "DELETE FROM mcp_access_tokens WHERE id = %s AND user_id = %s", (token_id, user_id)
        )
    )
