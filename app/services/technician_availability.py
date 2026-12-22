"""Who can take a ticket now: calendars, appointments and the on-call rota."""

from __future__ import annotations

from importlib import import_module
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from app.core.logging import log_warning
from app.repositories import appointments as appointments_repo
from app.repositories import on_call as on_call_repo

# Someone taken for all of this long is treated as away.
AWAY_FOR = timedelta(hours=4)


def _naive(now: datetime | None) -> datetime:
    now = now or datetime.now(timezone.utc)
    return now.astimezone(timezone.utc).replace(tzinfo=None) if now.tzinfo else now


async def away(user_ids: Iterable[int], *, now: datetime | None = None) -> set[int]:
    """The people out of office now, or taken for the next few hours."""

    _naive_utc = import_module("app.services.scheduling")._naive_utc

    people = {int(user_id) for user_id in user_ids}
    start = _naive(now)
    end = start + AWAY_FOR
    if not people:
        return set()
    try:
        busy = await appointments_repo.list_busy_between(start, end)
        booked = await appointments_repo.list_between(start, end)
    except Exception as exc:
        log_warning("Technician calendars could not be read", error=str(exc))
        return set()
    taken: dict[int, list[tuple[datetime, datetime]]] = {}
    found: set[int] = set()
    for block in [*busy, *(item for item in booked if item.get("status") == "scheduled")]:
        user_id = int(block.get("technician_user_id") or 0)
        starts, ends = _naive_utc(block.get("starts_at")), _naive_utc(block.get("ends_at"))
        if user_id not in people or starts is None or ends is None:
            continue
        if block.get("show_as") == "oof" and starts <= start < ends:
            found.add(user_id)
        taken.setdefault(user_id, []).append((starts, ends))
    for user_id, blocks in taken.items():
        covered = start
        for starts, ends in sorted(blocks):
            if starts > covered:
                break
            covered = max(covered, ends)
        if covered >= end:
            found.add(user_id)
    return found


async def on_call_out_of_hours(company_id: Any, *, now: datetime | None = None) -> int | None:
    """Who is on call, when the customer's business hours are over."""

    on_call = import_module("app.services.on_call")

    at = _naive(now)
    try:
        if not await on_call._outside_hours(company_id, at):
            return None
        rotas = await on_call_repo.list_rotas()
        overrides = await on_call_repo.list_overrides([rota["id"] for rota in rotas], ending_after=at) if rotas else []
        for rota in rotas:
            current = on_call.on_call_at(rota, overrides, at)
            if current:
                return int(current["user_id"])
    except Exception as exc:
        log_warning("The on-call rota could not be read", error=str(exc))
    return None


async def everyone() -> list[int]:
    technicians = await import_module("app.services.scheduling").list_technicians()
    return [int(user["id"]) for user in technicians]
