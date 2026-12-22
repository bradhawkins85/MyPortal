"""What the AI may do by itself (:mod:`app.services.ai_options`)."""

from __future__ import annotations

from datetime import datetime, timezone

from app.core.database import db


async def all_values() -> dict[str, str]:
    rows = await db.fetch_all("SELECT option_key, value_json FROM ai_options")
    return {str(row["option_key"]): str(row["value_json"]) for row in rows}


async def save(key: str, value_json: str, *, user_id: int | None) -> None:
    now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
    params = (value_json, user_id, now, key)
    if await db.fetch_one("SELECT option_key FROM ai_options WHERE option_key = ?", (key,)):
        await db.execute(
            "UPDATE ai_options SET value_json = ?, updated_by = ?, updated_at = ? WHERE option_key = ?", params
        )
    else:
        await db.execute(
            "INSERT INTO ai_options (value_json, updated_by, updated_at, option_key) VALUES (?, ?, ?, ?)", params
        )
