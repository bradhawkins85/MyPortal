"""Keep AI work that is waiting or running across a restart.

Ticket summaries, tags and triage wait a short while before they run, and the
timer lives in memory. Each wait is also recorded, and :func:`resume` starts
whatever a restart interrupted.
"""

from __future__ import annotations

from importlib import import_module
from datetime import datetime, timedelta, timezone

from app.core.logging import log_info, log_warning
from app.repositories import ai_pending as repo

INSIGHTS = "insights"
TRIAGE = "triage"
# Longer than any request can take, so work in progress is never repeated.
_OVERDUE = timedelta(minutes=10)
_UNFINISHED = timedelta(minutes=30)
_BATCH = 20


async def remember(kind: str, ticket_id: int, *, delay: float) -> None:
    try:
        await repo.remember(kind, int(ticket_id), datetime.now(timezone.utc) + timedelta(seconds=delay))
    except Exception as exc:  # the timer in memory still runs
        log_warning("Could not record pending AI work", kind=kind, ticket_id=ticket_id, error=str(exc))


async def forget(kind: str, ticket_id: int) -> None:
    try:
        await repo.forget(kind, int(ticket_id))
    except Exception as exc:
        log_warning("Could not clear pending AI work", kind=kind, ticket_id=ticket_id, error=str(exc))


async def resume() -> dict[str, int]:
    """Start AI work a restart interrupted, a few tickets at a time."""

    ticket_triage = import_module("app.services.ticket_triage")
    tickets_service = import_module("app.services.tickets")

    now = datetime.now(timezone.utc)
    restarted = repeated = 0
    for row in await repo.list_due(now - _OVERDUE, limit=_BATCH):
        if not await repo.claim(int(row["id"]), now - _OVERDUE):
            continue
        start = ticket_triage.schedule_triage if row["kind"] == TRIAGE else tickets_service.schedule_ticket_ai_refresh
        start(int(row["ticket_id"]), delay=0)
        restarted += 1
    for ticket_id in await repo.tickets_with_unfinished_insights(now - _UNFINISHED, limit=_BATCH):
        tickets_service.schedule_ticket_ai_refresh(ticket_id, delay=0)
        repeated += 1
    for ticket_id in await repo.tickets_with_unfinished_steps(now - _UNFINISHED, limit=_BATCH):
        await tickets_service.refresh_ticket_resolution_steps(ticket_id, force=True)
        repeated += 1
    if restarted or repeated:
        log_info("Resumed interrupted AI work", restarted=restarted, repeated=repeated)
    return {"restarted": restarted, "repeated": repeated}
