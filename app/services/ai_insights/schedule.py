"""Writes the reports a super admin chose to have ready every day or week."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import Any

from app.core.logging import log_warning
from app.repositories import ai_insights as repo
from app.services import ai_options

from . import common, core

CHECK_SECONDS = 600
EVENT = "ai.report"
# Reports of the same kind are at least this far apart, so a late one does not move the next.
EVERY = {"daily_reports": timedelta(hours=20), "weekly_reports": timedelta(days=6, hours=12)}


async def _tell_people(insight: dict[str, Any]) -> None:
    from app.repositories import users as user_repo
    from app.services import notifications

    urgent = [finding["title"] for finding in insight["content"].get("findings") or [] if finding["importance"] == "high"]
    if not urgent:
        return
    more = f" and {len(urgent) - 1} more" if len(urgent) > 1 else ""
    for user in await user_repo.list_active_users_for_admin():
        if user.get("is_super_admin"):
            await notifications.emit_notification(
                event_type=EVENT, message=f"{insight['title']}: {urgent[0]}{more}", user_id=int(user["id"]),
                metadata={"url": f"/admin/ai-insights/{insight['id']}", "report": insight["title"]},
            )


async def run_due() -> int:
    """Write every scheduled report that is due; return how many were written."""

    from app.services import business_hours

    # Written before the working day where the business is, not at a UTC hour.
    if not 5 <= datetime.now(business_hours.resolve_zone(None)).hour < 20:
        return 0
    chosen, written = await ai_options.values(), 0
    for option, gap in EVERY.items():
        for key in chosen[option]:
            report = core.REPORTS.get(key)
            if report is None or report.scope != "portal":
                continue
            last = await repo.latest(key)
            made = common.as_datetime(last["created_at"]) if last else None
            if made and common.now() - made < gap:
                continue
            insight = await core.run(await core.create(key, user=None))
            written += 1
            if insight and insight["status"] == "ready":
                await _tell_people(insight)
    await repo.delete_old()
    return written


async def run_job() -> None:
    from app.services.singleton_jobs import singleton_run

    @singleton_run("ai_insights_schedule", ttl_seconds=CHECK_SECONDS * 2)
    async def _once() -> None:
        await run_due()

    @singleton_run("ticket_customer_mood", ttl_seconds=CHECK_SECONDS)
    async def _moods() -> None:
        from app.services import ticket_risk

        await ticket_risk.check_automatically()

    await asyncio.sleep(60)
    while True:
        try:
            await _moods()
            await _once()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pragma: no cover - tried again later
            log_warning("Scheduled AI reports were not written", error=str(exc))
        await asyncio.sleep(CHECK_SECONDS)
