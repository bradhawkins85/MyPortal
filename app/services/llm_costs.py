"""What AI requests cost, and the monthly AI budget.

Prices are per million tokens and set by a super admin. A model without a price
(usually one on the organisation's own server) is left out of the totals.
"""

from __future__ import annotations

import calendar
import re
import time
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

from loguru import logger

from app.repositories import llm_costs as repo
from app.repositories import llm_usage as usage_repo
from app.services import notifications

ALERT_EVENT = "ai.budget"
_DEFAULT_BUDGET: dict[str, Any] = {
    "monthly_limit": None, "currency": "USD", "alert_percent": 80, "pause_background": False,
}
_CACHE_SECONDS = 60.0
_paused: tuple[float, bool] | None = None


def _now() -> datetime:
    return datetime.now(timezone.utc)


def forget_cached_budget() -> None:
    global _paused
    _paused = None


async def prices() -> dict[str, tuple[float, float]]:
    return {
        str(row["model"]): (float(row["input_per_million"]), float(row["output_per_million"]))
        for row in await repo.list_prices()
    }


def check_price(model: str, input_per_million: float | None, output_per_million: float | None) -> None:
    if not model.strip():
        raise ValueError("Name the model the price is for.")
    if not all(0 <= float(amount or 0) <= 100_000 for amount in (input_per_million, output_per_million)):
        raise ValueError(f"The price for {model.strip()} must be between 0 and 100,000.")


async def set_price(
    model: str, input_per_million: float | None, output_per_million: float | None, *, user_id: int | None
) -> None:
    """Set a model's price; no price at all removes it."""

    check_price(model, input_per_million, output_per_million)
    model = model.strip()[:255]
    if input_per_million is None and output_per_million is None:
        await repo.clear_price(model)
    else:
        await repo.set_price(model, float(input_per_million or 0), float(output_per_million or 0), user_id=user_id)
    forget_cached_budget()


def cost_of(rows: Iterable[Mapping[str, Any]], price_list: Mapping[str, tuple[float, float]]) -> float | None:
    """Total cost of usage rows, or ``None`` when none of their models has a price."""

    total = None
    for row in rows:
        price = price_list.get(str(row.get("model") or ""))
        if price is not None:
            total = (total or 0.0) + (row["input_tokens"] * price[0] + row["output_tokens"] * price[1]) / 1_000_000
    return None if total is None else round(total, 4)


async def budget() -> dict[str, Any]:
    row = await repo.get_budget()
    if not row:
        return dict(_DEFAULT_BUDGET)
    limit = row.get("monthly_limit")
    return {
        "monthly_limit": float(limit) if limit is not None else None,
        "currency": str(row.get("currency") or "USD"),
        "alert_percent": int(row.get("alert_percent") or 80),
        "pause_background": bool(row.get("pause_background")),
    }


async def save_budget(
    *, monthly_limit: float | None, currency: str, alert_percent: int, pause_background: bool, user_id: int | None
) -> None:
    currency = currency.strip().upper()
    if monthly_limit is not None and not 0 < monthly_limit <= 99_999_999:
        raise ValueError("Enter a monthly budget above 0, or leave it empty for no budget.")
    if not re.fullmatch(r"[A-Z]{3}", currency):
        raise ValueError("Enter the currency as three letters, such as USD or AUD.")
    if not 1 <= alert_percent <= 100:
        raise ValueError("The alert level must be between 1 and 100 percent.")
    await repo.save_budget(
        monthly_limit=monthly_limit, currency=currency, alert_percent=alert_percent,
        pause_background=pause_background, user_id=user_id,
    )
    forget_cached_budget()


async def budget_status(now: datetime | None = None) -> dict[str, Any]:
    """This month's spending (UTC) against the budget."""

    now = (now or _now()).replace(tzinfo=None)
    start = datetime(now.year, now.month, 1)
    end = datetime(now.year + now.month // 12, now.month % 12 + 1, 1)
    current = await budget()
    spent = cost_of(await usage_repo.usage_by_model(start, end), await prices()) or 0.0
    elapsed = max((now - start).total_seconds() / 86_400, 1.0)
    days = calendar.monthrange(now.year, now.month)[1]
    limit = current["monthly_limit"]
    return {
        **current,
        "month": f"{now.year:04d}-{now.month:02d}",
        "spent": round(spent, 2),
        "projected": round(spent * days / elapsed, 2),
        "percent": int(spent * 100 / limit) if limit else None,
    }


async def _super_admin_ids() -> list[int]:
    from app.repositories import users as user_repo

    return [int(user["id"]) for user in await user_repo.list_active_users_for_admin() if user.get("is_super_admin")]


async def check_budget(now: datetime | None = None) -> dict[str, Any] | None:
    """Tell super admins, once each, when spending passes the alert level and the budget."""

    status = await budget_status(now)
    percent = status["percent"]
    if percent is None:
        return None
    reached = max((level for level in {status["alert_percent"], 100} if percent >= level), default=None)
    if reached is None or not await repo.claim_alert(status["month"], reached):
        return status
    message = (
        f"AI spending this month is {status['spent']:,.2f} {status['currency']}, "
        f"{percent}% of the {status['monthly_limit']:,.2f} {status['currency']} budget."
    )
    if reached >= 100 and status["pause_background"]:
        message += " Background AI work is paused until next month or until the budget is raised."
    for user_id in await _super_admin_ids():
        await notifications.emit_notification(
            event_type=ALERT_EVENT, message=message, user_id=user_id,
            metadata={"percent": percent, "month": status["month"], "url": "/admin/llm-usage"},
        )
    return status


async def background_paused() -> bool:
    """Whether AI work nobody is waiting for should stop until the budget allows it."""

    global _paused
    if _paused is not None and time.monotonic() - _paused[0] < _CACHE_SECONDS:
        return _paused[1]
    paused = False
    try:
        current = await budget()
        if current["pause_background"] and current["monthly_limit"]:
            paused = ((await budget_status())["percent"] or 0) >= 100
    except Exception as exc:  # never stop AI because spending is unknown
        logger.warning("Could not check the AI budget", error=str(exc))
    _paused = (time.monotonic(), paused)
    return paused
