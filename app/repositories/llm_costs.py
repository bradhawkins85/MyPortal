"""Stored AI model prices and the monthly AI budget."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from app.core.database import db


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


async def list_prices() -> list[dict[str, Any]]:
    return await db.fetch_all(
        "SELECT model, input_per_million, output_per_million FROM llm_model_prices ORDER BY model"
    )


async def set_price(model: str, input_per_million: float, output_per_million: float, *, user_id: int | None) -> None:
    if await db.fetch_one("SELECT id FROM llm_model_prices WHERE model = ?", (model,)):
        await db.execute(
            """UPDATE llm_model_prices SET input_per_million = ?, output_per_million = ?, updated_by = ?, updated_at = ?
            WHERE model = ?""",
            (input_per_million, output_per_million, user_id, _stamp(), model),
        )
        return
    await db.execute(
        """INSERT INTO llm_model_prices (model, input_per_million, output_per_million, updated_by, updated_at)
        VALUES (?, ?, ?, ?, ?)""",
        (model, input_per_million, output_per_million, user_id, _stamp()),
    )


async def clear_price(model: str) -> None:
    await db.execute("DELETE FROM llm_model_prices WHERE model = ?", (model,))


async def get_budget() -> dict[str, Any] | None:
    return await db.fetch_one(
        """SELECT monthly_limit, currency, alert_percent, pause_background, alerted_month, alerted_percent
        FROM llm_budget WHERE id = 1"""
    )


async def save_budget(
    *, monthly_limit: float | None, currency: str, alert_percent: int, pause_background: bool, user_id: int | None
) -> None:
    values = (monthly_limit, currency, alert_percent, 1 if pause_background else 0, user_id, _stamp())
    if await get_budget():
        await db.execute(
            """UPDATE llm_budget SET monthly_limit = ?, currency = ?, alert_percent = ?, pause_background = ?,
                updated_by = ?, updated_at = ?, alerted_month = NULL, alerted_percent = 0
            WHERE id = 1""",
            values,
        )
        return
    await db.execute(
        """INSERT INTO llm_budget
            (id, monthly_limit, currency, alert_percent, pause_background, updated_by, updated_at)
        VALUES (1, ?, ?, ?, ?, ?, ?)""",
        values,
    )


async def claim_alert(month: str, percent: int) -> bool:
    """Record that ``percent`` was announced; only one worker succeeds."""

    return bool(
        await db.execute_rowcount(
            """UPDATE llm_budget SET alerted_month = ?, alerted_percent = ?
            WHERE id = 1 AND (alerted_month IS NULL OR alerted_month <> ? OR alerted_percent < ?)""",
            (month, percent, month, percent),
        )
    )
