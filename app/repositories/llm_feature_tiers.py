"""Stored per-feature AI model tier overrides (``llm_feature_tiers``)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from app.core.database import db


async def list_overrides() -> dict[str, str]:
    rows = await db.fetch_all("SELECT feature, tier FROM llm_feature_tiers")
    return {str(row["feature"]): str(row["tier"]) for row in rows}


async def set_override(feature: str, tier: str, *, user_id: int | None) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    # MySQL reports 0 affected rows for an UPDATE that changes nothing, so
    # check for the row first rather than relying on the rowcount.
    if await get_override(feature):
        await db.execute(
            "UPDATE llm_feature_tiers SET tier = ?, updated_by = ?, updated_at = ? WHERE feature = ?",
            (tier, user_id, stamp, feature),
        )
    else:
        await db.execute(
            "INSERT INTO llm_feature_tiers (feature, tier, updated_by, updated_at) VALUES (?, ?, ?, ?)",
            (feature, tier, user_id, stamp),
        )


async def clear_override(feature: str) -> None:
    await db.execute("DELETE FROM llm_feature_tiers WHERE feature = ?", (feature,))


async def get_override(feature: str) -> dict[str, Any] | None:
    row = await db.fetch_one("SELECT feature, tier FROM llm_feature_tiers WHERE feature = ?", (feature,))
    return dict(row) if row else None
