"""On-call rotas and escalation of tickets nobody has picked up.

A **rota** hands over between its members in order: every ``shift_days`` days
at ``handover_time`` in its time zone, starting on ``starts_on``. An
**override** puts someone else on call between two times (holiday cover, a
swap) and wins over the rota.

An **escalation policy** chooses tickets by company and priority, optionally
only tickets raised outside the company's business hours, and pages people in
steps (:data:`TARGETS`): the person on call, the next person on the rota, or a
named technician. The first step pages as soon as the ticket is seen; each
later step waits its ``after_minutes`` from the step before. Paging stops when
a technician replies to or notes on the ticket, the ticket closes, or someone
presses Acknowledge; once every step has paged, the page stays open until one
of those happens.

:func:`run` is called every minute by the pack's background job on one
instance at a time. It looks at tickets raised in the last
:data:`LOOKBACK` so a restart does not page for old tickets. Pages go through
:func:`app.services.notifications.emit_notification` as ``oncall.page``, so
each technician's in-app, email and SMS preferences apply.
"""

from __future__ import annotations

import asyncio
import re
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Iterable, Mapping, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from loguru import logger

from app.repositories import on_call as repo

EVENT_TYPE = "oncall.page"
RUN_SECONDS = 60
LOOKBACK = timedelta(hours=24)
MAX_STEPS = 5
MAX_AFTER_MINUTES = 24 * 60
PRIORITIES = {"urgent": "Urgent", "high": "High", "normal": "Normal", "low": "Low"}
TARGETS = {"on_call": "Whoever is on call", "next": "The next person on the rota", "user": "A named technician"}
_TIME = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


class OnCallError(Exception):
    def __init__(self, errors: dict[str, str]):
        super().__init__("; ".join(errors.values()))
        self.errors = errors


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _zone(name: Any) -> ZoneInfo:
    try:
        return ZoneInfo(str(name or "UTC"))
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def _naive_utc(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value
    if isinstance(value, str) and value.strip():
        try:
            return _naive_utc(datetime.fromisoformat(value.strip().replace("Z", "+00:00")))
        except ValueError:
            return None
    return None


def _as_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


# --------------------------------------------------------------------------- #
# Who is on call
# --------------------------------------------------------------------------- #


def _first_handover(rota: Mapping[str, Any]) -> datetime:
    """When the rota's first shift starts, in UTC."""

    hour, minute = (int(part) for part in str(rota.get("handover_time") or "09:00").split(":"))
    local = datetime.combine(_as_date(rota["starts_on"]), time(hour, minute), tzinfo=_zone(rota.get("timezone")))
    return local.astimezone(timezone.utc).replace(tzinfo=None)


def shift_at(rota: Mapping[str, Any], at: datetime) -> dict[str, Any] | None:
    """The rota's scheduled shift at ``at`` (UTC): index, member, start and end. None before it starts."""

    members = list(rota.get("member_ids") or [])
    if not members:
        return None
    zone = _zone(rota.get("timezone"))
    days = max(1, int(rota.get("shift_days") or 7))
    first = _first_handover(rota)
    if at < first:
        return None
    # Count shifts in local calendar days so daylight saving keeps the handover time.
    local_first = first.replace(tzinfo=timezone.utc).astimezone(zone)
    local_at = at.replace(tzinfo=timezone.utc).astimezone(zone)
    elapsed_days = (local_at.date() - local_first.date()).days
    if local_at.timetz().replace(tzinfo=None) < local_first.timetz().replace(tzinfo=None):
        elapsed_days -= 1
    index = max(0, elapsed_days) // days
    start_local = datetime.combine(local_first.date() + timedelta(days=index * days), local_first.time(), tzinfo=zone)
    end_local = datetime.combine(start_local.date() + timedelta(days=days), local_first.time(), tzinfo=zone)
    return {
        "index": index, "user_id": int(members[index % len(members)]),
        "next_user_id": int(members[(index + 1) % len(members)]),
        "starts_at": start_local.astimezone(timezone.utc).replace(tzinfo=None),
        "ends_at": end_local.astimezone(timezone.utc).replace(tzinfo=None),
    }


def on_call_at(rota: Mapping[str, Any], overrides: Iterable[Mapping[str, Any]], at: datetime) -> dict[str, Any] | None:
    """Who is on call at ``at``: ``user_id``, ``next_user_id`` and whether an override applies."""

    shift = shift_at(rota, at)
    for override in overrides:
        if int(override["rota_id"]) != int(rota["id"]):
            continue
        starts, ends = _naive_utc(override["starts_at"]), _naive_utc(override["ends_at"])
        if starts and ends and starts <= at < ends:
            return {"user_id": int(override["user_id"]), "next_user_id": (shift or {}).get("user_id"),
                    "override": True, "ends_at": ends, "reason": override.get("reason")}
    if shift is None:
        return None
    return {**shift, "override": False}


def upcoming_shifts(rota: Mapping[str, Any], now: datetime, count: int = 4) -> list[dict[str, Any]]:
    shifts = []
    moment = now
    for _ in range(count):
        shift = shift_at(rota, moment)
        if shift is None:
            moment = _first_handover(rota)
            shift = shift_at(rota, moment)
            if shift is None:
                break
        shifts.append(shift)
        moment = shift["ends_at"]
    return shifts


# --------------------------------------------------------------------------- #
# Forms
# --------------------------------------------------------------------------- #


def _int(value: Any) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _getlist(form: Mapping[str, Any], name: str) -> list[str]:
    if hasattr(form, "getlist"):
        return [str(value) for value in form.getlist(name)]
    value = form.get(name)
    if value is None:
        return []
    return [str(item) for item in value] if isinstance(value, (list, tuple)) else [str(value)]


def parse_rota(form: Mapping[str, Any], *, technician_ids: set[int]) -> dict[str, Any]:
    errors: dict[str, str] = {}
    name = str(form.get("name") or "").strip()
    if not name or len(name) > 255:
        errors["name"] = "Name the rota, such as After hours."
    zone_name = str(form.get("timezone") or "UTC").strip()
    try:
        ZoneInfo(zone_name)
    except (ZoneInfoNotFoundError, ValueError):
        errors["timezone"] = "Choose a time zone."
    handover = str(form.get("handover_time") or "09:00").strip()[:5]
    if not _TIME.match(handover):
        errors["handover_time"] = "Enter the handover time as HH:MM, such as 09:00."
    shift_days = _int(form.get("shift_days")) or 0
    if not 1 <= shift_days <= 28:
        errors["shift_days"] = "A shift lasts from 1 to 28 days."
    try:
        starts_on = date.fromisoformat(str(form.get("starts_on") or ""))
    except ValueError:
        errors["starts_on"] = "Choose the day the first shift starts."
        starts_on = None
    # Members in the order of their position numbers, then as listed.
    chosen: list[tuple[int, int, int]] = []
    for order, raw in enumerate(_getlist(form, "member_ids")):
        user_id = _int(raw)
        if user_id is None or user_id not in technician_ids or any(item[2] == user_id for item in chosen):
            continue
        position = _int(form.get(f"position_{user_id}"))
        chosen.append((position if position is not None else 1000, order, user_id))
    members = [user_id for _position, _order, user_id in sorted(chosen)]
    if not members:
        errors["member_ids"] = "Add at least one technician to the rota."
    if errors:
        raise OnCallError(errors)
    return {"name": name, "timezone": zone_name, "handover_time": handover, "shift_days": shift_days,
            "starts_on": starts_on, "member_ids": members}


def parse_override(form: Mapping[str, Any], *, technician_ids: set[int], zone: ZoneInfo) -> dict[str, Any]:
    errors: dict[str, str] = {}
    user_id = _int(form.get("user_id"))
    if user_id not in technician_ids:
        errors["user_id"] = "Choose who covers."

    def moment(field: str) -> datetime | None:
        try:
            local = datetime.fromisoformat(str(form.get(field) or ""))
        except ValueError:
            errors[field] = "Choose a date and time."
            return None
        return local.replace(tzinfo=zone).astimezone(timezone.utc).replace(tzinfo=None)

    starts, ends = moment("starts_at"), moment("ends_at")
    if starts and ends and ends <= starts:
        errors["ends_at"] = "The cover must end after it starts."
    if errors:
        raise OnCallError(errors)
    return {"user_id": user_id, "starts_at": starts, "ends_at": ends,
            "reason": str(form.get("reason") or "").strip()[:255] or None}


def parse_policy(form: Mapping[str, Any], *, rota_ids: set[int], company_ids: set[int],
                 technician_ids: set[int]) -> dict[str, Any]:
    errors: dict[str, str] = {}
    name = str(form.get("name") or "").strip()
    if not name or len(name) > 255:
        errors["name"] = "Name the policy, such as Urgent after hours."
    rota_id = _int(form.get("rota_id"))
    if rota_id is not None and rota_id not in rota_ids:
        errors["rota_id"] = "Choose one of the rotas."
    raw_company = str(form.get("company_id") or "").strip()
    company_id = _int(raw_company) if raw_company and raw_company != "all" else None
    if raw_company and raw_company != "all" and company_id not in company_ids:
        errors["company_id"] = "Choose a company or every company."
    priorities = [value for value in _getlist(form, "priorities") if value in PRIORITIES]
    steps: list[dict[str, Any]] = []
    for index in range(MAX_STEPS):
        target = str(form.get(f"step_{index}_target") or "").strip()
        if not target:
            continue
        if target not in TARGETS:
            errors[f"step_{index}"] = "Choose who this step pages."
            continue
        user_id = _int(form.get(f"step_{index}_user_id")) if target == "user" else None
        if target == "user" and user_id not in technician_ids:
            errors[f"step_{index}"] = "Choose the technician this step pages."
            continue
        if target in ("on_call", "next") and rota_id is None:
            errors["rota_id"] = "Choose a rota for steps that page whoever is on call."
        after = 0 if not steps else max(1, min(MAX_AFTER_MINUTES, _int(form.get(f"step_{index}_after")) or 15))
        steps.append({"target": target, "user_id": user_id, "after_minutes": after})
    if not steps:
        errors["steps"] = "Add at least one step."
    if errors:
        raise OnCallError(errors)
    return {"name": name, "rota_id": rota_id, "company_id": company_id, "priorities": priorities,
            "outside_hours_only": str(form.get("outside_hours_only") or "").lower() in ("1", "on", "true"),
            "steps": steps, "is_enabled": str(form.get("is_enabled") or "1").lower() in ("1", "on", "true")}


def describe_policy(policy: Mapping[str, Any], names: Mapping[int, str]) -> list[str]:
    """The policy as sentences, for its card and the editor's preview."""

    which = ", ".join(PRIORITIES[item] for item in policy.get("priorities") or [] if item in PRIORITIES)
    tickets = f"{which} tickets" if which else "Tickets of any priority"
    tickets += f" for {policy.get('company_name') or 'one company'}" if policy.get("company_id") else " for every company"
    if policy.get("outside_hours_only"):
        tickets += ", raised outside business hours"
    lines = [tickets + "."]
    for index, step in enumerate(policy.get("steps") or []):
        who = {"on_call": "page whoever is on call", "next": "page the next person on the rota"}.get(
            step.get("target"), f"page {names.get(int(step.get('user_id') or 0), 'a technician')}")
        when = "Straight away" if index == 0 else f"If nobody responds within {int(step.get('after_minutes') or 0)} min"
        lines.append(f"{when}, {who}.")
    return lines


# --------------------------------------------------------------------------- #
# Escalating
# --------------------------------------------------------------------------- #


async def _outside_hours(company_id: Any, at: datetime) -> bool:
    from app.services import business_hours

    schedule = await business_hours.get_schedule(int(company_id) if company_id is not None else None)
    if schedule is None or not schedule.has_open_time():
        return False
    return not business_hours.is_open(schedule, at.replace(tzinfo=timezone.utc))


async def matches(policy: Mapping[str, Any], ticket: Mapping[str, Any]) -> bool:
    if policy.get("company_id") is not None and int(ticket.get("company_id") or 0) != int(policy["company_id"]):
        return False
    priorities = policy.get("priorities") or []
    if priorities and str(ticket.get("priority") or "normal").lower() not in priorities:
        return False
    if policy.get("outside_hours_only"):
        created = _naive_utc(ticket.get("created_at"))
        return bool(created) and await _outside_hours(ticket.get("company_id"), created)
    return True


def step_targets(step: Mapping[str, Any], current: Mapping[str, Any] | None) -> list[int]:
    if step.get("target") == "user" and step.get("user_id"):
        return [int(step["user_id"])]
    if not current:
        return []
    key = "user_id" if step.get("target") == "on_call" else "next_user_id"
    return [int(current[key])] if current.get(key) else []


async def _notify(user_ids: Iterable[int], ticket: Mapping[str, Any], policy: Mapping[str, Any], page_id: int,
                  *, step_number: int) -> None:
    from app.core.config import get_settings
    from app.services import notifications

    number = ticket.get("ticket_number") or ticket.get("id")
    base = str(get_settings().portal_url or "").rstrip("/")
    link = f"{base}/admin/tickets/{ticket.get('id')}"
    message = (f"On call: ticket #{number} {str(ticket.get('subject') or '')[:150]} "
               f"({ticket.get('company_name') or 'no company'}) needs a response. {link}")
    if step_number > 1:
        message = f"Escalation {step_number}: " + message
    for user_id in user_ids:
        try:
            await notifications.emit_notification(
                event_type=EVENT_TYPE, user_id=int(user_id), message=message,
                metadata={"ticket": {"id": ticket.get("id"), "number": number, "subject": ticket.get("subject")},
                          "page_id": page_id, "policy": policy.get("name"), "step": step_number, "url": link},
            )
        except Exception as exc:  # noqa: BLE001 - the next person is still paged
            logger.warning("On-call page could not be sent", user_id=user_id, page_id=page_id, error=str(exc))


async def run(now: datetime | None = None) -> dict[str, int]:
    """Start pages for new matching tickets and escalate the open ones."""

    now = now or _utcnow()
    counts = {"started": 0, "escalated": 0, "closed": 0}
    policies = await repo.list_policies(enabled_only=True)
    if not policies:
        return counts
    rotas = {rota["id"]: rota for rota in await repo.list_rotas()}
    overrides = await repo.list_overrides(list(rotas), ending_after=now) if rotas else []

    def current(policy: Mapping[str, Any]) -> dict[str, Any] | None:
        rota = rotas.get(policy.get("rota_id")) if policy.get("rota_id") else None
        return on_call_at(rota, overrides, now) if rota else None

    by_id = {policy["id"]: policy for policy in policies}
    from app.services.scheduling import list_technicians

    technicians = {int(user["id"]) for user in await list_technicians()}
    for page in await repo.list_open_pages():
        policy = by_id.get(int(page["policy_id"]))
        started = _naive_utc(page["started_at"]) or now
        responders = set(await repo.responders_since(int(page["ticket_id"]), started))
        if str(page.get("ticket_status") or "").lower() in ("closed", "resolved"):
            await repo.close_page(int(page["id"]), status="closed", now=now)
            counts["closed"] += 1
            continue
        responder = next(iter(sorted(responders & technicians)), None)
        if responder is not None:
            await repo.close_page(int(page["id"]), status="acknowledged", now=now, user_id=responder)
            counts["closed"] += 1
            continue
        if policy is None:
            continue
        steps = policy.get("steps") or []
        next_index = int(page["step_index"]) + 1
        if next_index >= len(steps):
            continue
        last = _naive_utc(page["last_paged_at"]) or now
        if now - last < timedelta(minutes=int(steps[next_index].get("after_minutes") or 0)):
            continue
        targets = step_targets(steps[next_index], current(policy))
        ticket = {"id": page["ticket_id"], "ticket_number": page.get("ticket_number"), "subject": page.get("subject"),
                  "company_name": page.get("company_name")}
        await _notify(targets, ticket, policy, int(page["id"]), step_number=next_index + 1)
        await repo.advance_page(int(page["id"]), step_index=next_index, now=now,
                                paged_user_ids=sorted(set(page["paged_user_ids"]) | set(targets)))
        counts["escalated"] += 1
    tickets = await repo.candidate_tickets(now - LOOKBACK)
    for policy in policies:
        steps = policy.get("steps") or []
        if not steps:
            continue
        created_since = _naive_utc(policy.get("created_at"))
        seen = await repo.page_ticket_ids(policy["id"])
        for ticket in tickets:
            created = _naive_utc(ticket.get("created_at"))
            if int(ticket["id"]) in seen or (created_since and created and created < created_since):
                continue
            if not await matches(policy, ticket):
                continue
            targets = step_targets(steps[0], current(policy))
            try:
                page_id = await repo.create_page(policy_id=policy["id"], ticket_id=int(ticket["id"]), now=now,
                                                 paged_user_ids=targets)
            except Exception:  # noqa: BLE001 - another instance started it first
                continue
            await _notify(targets, ticket, policy, page_id, step_number=1)
            counts["started"] += 1
    return counts


async def acknowledge(page_id: int, user_id: int, now: datetime | None = None) -> bool:
    page = await repo.get_page(page_id)
    if not page or page.get("status") != "open":
        return False
    await repo.close_page(page_id, status="acknowledged", now=now or _utcnow(), user_id=user_id)
    return True


async def run_job() -> None:
    """The pack's background job: :func:`run` every minute on one instance."""

    from app.services.singleton_jobs import singleton_run

    @singleton_run("on_call_escalation", ttl_seconds=RUN_SECONDS * 2)
    async def _once() -> None:
        await run()

    await asyncio.sleep(20)
    while True:
        try:
            await _once()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pragma: no cover - retried next minute
            logger.warning("On-call escalation failed: {}", exc)
        await asyncio.sleep(RUN_SECONDS)


def names(users: Sequence[Mapping[str, Any]]) -> dict[int, str]:
    from app.services.scheduling import technician_name

    return {int(user["id"]): technician_name(user) for user in users}
