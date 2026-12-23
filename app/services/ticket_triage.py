"""Triage a new ticket with one AI call and offer the result for review.

When a ticket arrives the configured language model (the shared AI module)
reads its subject and description, as an untrusted record
(:mod:`app.services.ai_prompt_security`), and suggests a category and a
priority chosen only from the allowed values, a likely duplicate chosen only
from stored duplicate/direct-match tickets of the same company, and up to
three questions for details the requester left out. MyPortal adds a suggested
assignee from who resolved similar tickets recently, who is available and how
busy they are, without the model.

Nothing changes on the ticket until a technician applies the suggestions they
tick on the ticket page; dismissing them hides the card. A super admin can let
MyPortal apply chosen parts itself (:mod:`app.services.ai_options`): category
and priority only when the model says it is sure, and never over a value a
person chose. Either way the ``tickets.triaged`` event then runs automations. Tickets whose
requester opted out of AI are never sent (:mod:`app.services.ai_consent`).
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping

from app.core.config import get_settings
from app.core.logging import log_error
from app.repositories import company_memberships as membership_repo
from app.repositories import ticket_triage as triage_repo
from app.repositories import tickets as tickets_repo
from app.repositories import users as users_repo
from app.services import ai_consent, ai_json, ai_options, ai_outcomes, ai_pending, technician_availability
from app.services import audit as audit_service
from app.services.ai_prompt_security import UntrustedRecord, build_prompt, parse_json_object, validate_object

FEATURE = "ticket_triage"
MAX_QUESTIONS = 3
MAX_QUESTION_LENGTH = 200
ASSIGNEE_HISTORY_DAYS = 180
APPLICABLE_FIELDS = ("category", "priority", "assignee")
CONFIDENCE = ("high", "medium", "low")

_pending: dict[int, asyncio.Task[Any]] = {}


class TriageError(Exception):
    """The ticket could not be triaged."""


def enabled() -> bool:
    return bool(getattr(get_settings(), "ticket_ai_triage_enabled", True))


def _modules():
    from app.services import modules as modules_service

    return modules_service


def _tickets_service():
    from app.services import tickets as tickets_service

    return tickets_service


def _questions_valid(value: Any) -> bool:
    return isinstance(value, list) and len(value) <= MAX_QUESTIONS and all(
        isinstance(item, str) and 0 < len(item.strip()) <= MAX_QUESTION_LENGTH for item in value
    )


def build_triage_prompt(
    ticket_id: int,
    records: list[UntrustedRecord],
    *,
    categories: list[str],
    priorities: Iterable[str],
    duplicate_ids: Iterable[int],
) -> str:
    import json

    allowed_duplicates = sorted(duplicate_ids)
    return build_prompt(
        "Triage the new helpdesk ticket record "
        f"ticket:{ticket_id} for a technician to review. Choose a category only "
        "from the allowed categories and a priority only from the allowed "
        "priorities. Choose duplicate_of only from the allowed duplicate ticket "
        "IDs when that ticket record clearly reports the same problem. List up to "
        f"{MAX_QUESTIONS} short questions for details a technician would need "
        "and the requester did not give (for example the device, error message "
        "or when it started); return an empty list when nothing is missing. Use "
        "null when nothing fits or a list is empty. Priority guide: urgent = "
        "business stopped or many users down; high = one user fully blocked; "
        "normal = degraded or workaround exists; low = question or cosmetic. Set "
        "confidence to high only when the ticket itself makes the category and "
        "priority clear, medium when you had to assume something and low when "
        "it could be something else.\n"
        f"Allowed categories: {json.dumps(categories) if categories else '[] (return null)'}\n"
        f"Allowed priorities: {json.dumps(list(priorities))}\n"
        f"Allowed duplicate ticket IDs: {json.dumps(allowed_duplicates) if allowed_duplicates else '[] (return null)'}",
        records,
        task=(
            'Return only a JSON object: {"category": string or null, '
            '"priority": string or null, "duplicate_of": integer or null, '
            '"missing_info": [string, ...], "confidence": "high" | "medium" | "low"}.'
        ),
    )


def parse_triage(
    response: Any,
    *,
    categories: list[str],
    priorities: Iterable[str],
    duplicate_ids: Iterable[int],
) -> dict[str, Any]:
    """Validate the model's JSON; it can only choose, never invent."""

    modules_service = _modules()
    category_choices = {value.casefold(): value for value in categories}
    priority_choices = {value: value for value in priorities}
    duplicates = set(duplicate_ids)
    answer = dict(parse_json_object(modules_service._ai_response_object(
        response, {"category", "priority", "duplicate_of", "missing_info"}
    )))
    # An answer without a usable confidence is still good to show, never to apply.
    confidence = str(answer.pop("confidence", "") or "").strip().casefold()
    parsed = validate_object(
        answer,
        {
            "category": lambda value: modules_service._is_optional_choice(value, category_choices),
            "priority": lambda value: modules_service._is_optional_choice(value, priority_choices),
            "duplicate_of": lambda value: value is None
            or (isinstance(value, int) and not isinstance(value, bool) and value in duplicates),
            "missing_info": _questions_valid,
        },
    )
    category = parsed["category"]
    priority = parsed["priority"]
    return {
        "category": category_choices[category.strip().casefold()] if category is not None else None,
        "priority": priority.strip().casefold() if priority is not None else None,
        "duplicate_of": parsed["duplicate_of"],
        "missing_info": [item.strip() for item in parsed["missing_info"]],
        "confidence": confidence if confidence in CONFIDENCE else "low",
    }


def _display_name(user: Mapping[str, Any]) -> str:
    name = " ".join(
        part for part in (str(user.get("first_name") or "").strip(), str(user.get("last_name") or "").strip()) if part
    )
    return name or str(user.get("email") or f"User {user.get('id')}")


async def suggest_assignee(ticket: Mapping[str, Any], category: str | None) -> dict[str, Any] | None:
    """The best available technician for the ticket.

    Counts who resolved this kind of ticket and this customer's tickets, how
    much they have open, and leaves out people who are away. Outside the
    customer's business hours it is whoever is on call.
    """

    ticket_id = int(ticket["id"])
    company_id = ticket.get("company_id")
    since = datetime.now(timezone.utc) - timedelta(days=ASSIGNEE_HISTORY_DAYS)

    async def can_be_assigned(user_id: int) -> bool:
        return await membership_repo.user_has_role_permission(
            user_id, _tickets_service().TICKET_ASSIGNEE_PERMISSION_KEY
        )

    async def named(user_id: int, reason: str) -> dict[str, Any]:
        user = await users_repo.get_user_by_id(user_id) or {"id": user_id}
        return {"user_id": user_id, "name": _display_name(user), "reason": reason[:255]}

    on_call_id = await technician_availability.on_call_out_of_hours(company_id)
    if on_call_id is not None and await can_be_assigned(on_call_id):
        return await named(on_call_id, "On call while this customer's business hours are over.")

    by_category = {
        row["user_id"]: row["resolved"]
        for row in (
            await triage_repo.resolvers_for_category(category, since=since, exclude_ticket_id=ticket_id)
            if category else []
        )
    }
    by_company = {
        row["user_id"]: row["resolved"]
        for row in (
            await triage_repo.resolvers_for_company(int(company_id), since=since, exclude_ticket_id=ticket_id)
            if company_id is not None else []
        )
    }
    candidates = {*by_category, *by_company}
    if not candidates:
        candidates = set(await technician_availability.everyone())
    candidates -= await technician_availability.away(candidates)
    ranked: list[tuple[float, int, int]] = []
    for user_id in sorted(candidates):
        if not await can_be_assigned(user_id):
            continue
        open_count = await triage_repo.open_ticket_count(user_id)
        fit = 3.0 * by_category.get(user_id, 0) / max(by_category.values(), default=1)
        fit += 1.5 * by_company.get(user_id, 0) / max(by_company.values(), default=1)
        ranked.append((round(fit - 0.1 * open_count, 4), -open_count, user_id))
    if not ranked:
        return None
    best = max(ranked, key=lambda item: (item[0], item[1], -item[2]))
    user_id, open_count = best[2], -best[1]
    done = []
    if by_category.get(user_id):
        done.append(f"{by_category[user_id]} {category} tickets")
    if by_company.get(user_id):
        done.append(f"{by_company[user_id]} tickets for this company")
    history = f"Resolved {' and '.join(done)} in the last six months" if done else "Fewest open tickets"
    return await named(user_id, f"{history}; {open_count} open now.")


async def triage_ticket(ticket_id: int, *, force: bool = False) -> dict[str, Any] | None:
    """Create (or, with ``force``, refresh) the triage suggestion for a ticket."""

    existing = await triage_repo.get(ticket_id)
    if existing and not force and existing.get("status") != "failed":
        return existing
    ticket = await tickets_repo.get_ticket(ticket_id)
    if not ticket:
        return None
    if not await ai_consent.is_ai_allowed_for_ticket(ticket):
        await triage_repo.save(ticket_id, {"status": "skipped", "error": "The requester opted out of AI."})
        return await triage_repo.get(ticket_id)
    if not str(ticket.get("subject") or "").strip() and not str(ticket.get("description") or "").strip():
        return None

    modules_service = _modules()
    categories = modules_service._ai_allowed_categories(
        await tickets_repo.list_ticket_categories(limit=modules_service._AI_MAX_ALLOWED_CATEGORIES)
    )
    priorities = modules_service._AI_TICKET_PRIORITIES
    candidates = await modules_service._load_duplicate_candidates(ticket_id, ticket)
    records = [modules_service._ai_ticket_record(ticket_id, ticket, "Use only to triage the reported problem")]
    for candidate_id, candidate in candidates.items():
        records.append(
            modules_service._ai_ticket_record(
                candidate_id, candidate, "Use only to decide whether the main ticket reports the same problem"
            )
        )
    prompt = build_triage_prompt(
        ticket_id, records, categories=categories, priorities=priorities, duplicate_ids=candidates
    )
    try:
        result, parsed = await ai_json.ask(
            {"prompt": prompt, "temperature": 0.1, "max_tokens": 600, "usage_feature": FEATURE},
            lambda response: parse_triage(
                response, categories=categories, priorities=priorities, duplicate_ids=candidates
            ),
            schema=ai_json.shape(
                category=ai_json.one_of(categories, optional=True),
                priority=ai_json.one_of(priorities, optional=True),
                duplicate_of=ai_json.one_of(candidates, optional=True),
                missing_info=ai_json.STRINGS,
                confidence=ai_json.one_of(CONFIDENCE),
            ),
        )
    except ai_json.InvalidAnswer as exc:
        log_error("AI triage returned an invalid answer", ticket_id=ticket_id, error=str(exc))
        await triage_repo.save(ticket_id, {"status": "failed", "error": "The AI model returned an invalid answer."})
        return await triage_repo.get(ticket_id)
    if parsed is None:
        await triage_repo.save(ticket_id, {"status": "failed", "error": "The AI model could not triage this ticket."})
        return await triage_repo.get(ticket_id)

    assignee = None
    if ticket.get("assigned_user_id") is None:
        assignee = await suggest_assignee(ticket, parsed["category"] or ticket.get("category"))
    await triage_repo.save(
        ticket_id,
        {
            **parsed,
            "status": "pending",
            "assignee_user_id": assignee["user_id"] if assignee else None,
            "assignee_reason": assignee["reason"] if assignee else None,
            "model": str(result.get("model") or "")[:191] or None,
        },
    )
    return await triage_repo.get(ticket_id)


async def _apply_automatically(ticket: Mapping[str, Any], suggestion: Mapping[str, Any]) -> list[str]:
    """Apply the parts a super admin allowed, and return which ones."""

    allowed = set(await ai_options.get("triage_auto_apply"))
    ticket_id = int(ticket["id"])
    update: dict[str, Any] = {}
    applied: list[str] = []
    sure = suggestion.get("confidence") == "high"
    if "assignee" in allowed and suggestion.get("assignee_user_id") and ticket.get("assigned_user_id") is None:
        assignee_id = int(suggestion["assignee_user_id"])
        if await membership_repo.user_has_role_permission(
            assignee_id, _tickets_service().TICKET_ASSIGNEE_PERMISSION_KEY
        ):
            update["assigned_user_id"] = assignee_id
            applied.append("assignee")
    if "category" in allowed and sure and suggestion.get("category") and not ticket.get("category"):
        update["category"] = suggestion["category"]
        applied.append("category")
    # "Normal" is what tickets start with, so it is not a choice someone made.
    if (
        "priority" in allowed and sure and suggestion.get("priority")
        and str(ticket.get("priority") or "normal").casefold() == "normal"
        and suggestion["priority"] != "normal"
    ):
        update["priority"] = suggestion["priority"]
        applied.append("priority")
    if not update:
        return []
    applied.sort()
    await tickets_repo.update_ticket(ticket_id, **update)
    await triage_repo.set_auto_applied(ticket_id, applied)
    await audit_service.log_action(
        action="ticket.triage.auto_apply", user_id=None, entity_type="ticket", entity_id=ticket_id,
        previous_value={key: ticket.get(key) for key in update}, new_value=update,
    )
    service = _tickets_service()
    await service.broadcast_ticket_event(action="updated", ticket_id=ticket_id)
    await service.emit_ticket_details_updated_event(ticket_id, actor_type="automation")
    await service.emit_ticket_assigned_event(
        ticket_id, before=ticket.get("assigned_user_id"), after=update.get("assigned_user_id"), actor_type="automation"
    )
    return applied


async def triage_new_ticket(ticket_id: int) -> None:
    """Triage a new ticket, apply what is allowed, then run automations."""

    suggestion = await triage_ticket(ticket_id)
    if not suggestion or suggestion.get("status") != "pending":
        return
    ticket = await tickets_repo.get_ticket(ticket_id)
    if not ticket:
        return
    applied = await _apply_automatically(ticket, suggestion)
    if applied:
        ticket = await tickets_repo.get_ticket(ticket_id) or ticket
    await _tickets_service().emit_ticket_triaged_event(ticket, triage={
        key: suggestion.get(key)
        for key in ("category", "priority", "confidence", "duplicate_of", "assignee_user_id", "missing_info")
    } | {"applied": applied})


def schedule_triage(ticket_id: int, *, delay: float | None = None) -> None:
    """Triage a new ticket in the background after a short wait.

    The wait lets the related-ticket scan find likely duplicates first.
    """

    if not enabled():
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    key = int(ticket_id)
    wait = (
        float(getattr(get_settings(), "ticket_ai_refresh_debounce_seconds", 45) or 0)
        if delay is None
        else max(0.0, float(delay))
    )

    async def _run() -> None:
        try:
            await ai_pending.remember(ai_pending.TRIAGE, key, delay=wait)
            if wait:
                await asyncio.sleep(wait)
            from app.repositories import integration_modules as module_repo

            module = await module_repo.get_module("ollama")
            if module and module.get("enabled"):
                await triage_new_ticket(key)
        except Exception as exc:  # pragma: no cover - defensive logging
            log_error("Ticket AI triage failed", ticket_id=key, error=str(exc))
        finally:
            _pending.pop(key, None)
        await ai_pending.forget(ai_pending.TRIAGE, key)

    if key in _pending:
        return
    _pending[key] = loop.create_task(_run())


_APPLIED_LABELS = {"category": "category", "priority": "priority", "assignee": "technician"}


async def present(ticket: Mapping[str, Any]) -> dict[str, Any] | None:
    """The pending suggestion for the ticket page, with only what still differs."""

    suggestion = await triage_repo.get(int(ticket["id"]))
    if not suggestion:
        return None
    view = dict(suggestion)
    view["applied_labels"] = [
        label for key, label in _APPLIED_LABELS.items() if key in str(suggestion.get("auto_applied") or "").split(",")
    ]
    if suggestion.get("status") != "pending":
        return view
    if suggestion.get("category") and suggestion["category"] == (ticket.get("category") or None):
        view["category"] = None
    if suggestion.get("priority") and suggestion["priority"] == str(ticket.get("priority") or "").casefold():
        view["priority"] = None
    if suggestion.get("assignee_user_id") and ticket.get("assigned_user_id") is not None:
        view["assignee_user_id"] = None
    view["assignee_name"] = None
    if view.get("assignee_user_id"):
        user = await users_repo.get_user_by_id(int(view["assignee_user_id"])) or {"id": view["assignee_user_id"]}
        view["assignee_name"] = _display_name(user)
    view["duplicate_label"] = None
    if view.get("duplicate_of"):
        duplicate = await tickets_repo.get_ticket(int(view["duplicate_of"]))
        if duplicate and duplicate.get("company_id") == ticket.get("company_id"):
            view["duplicate_label"] = (
                f"#{duplicate.get('ticket_number') or duplicate.get('id')} "
                f"{str(duplicate.get('subject') or '').strip()[:120]}"
            ).strip()
        else:
            view["duplicate_of"] = None
    view["has_changes"] = any(
        view.get(key) for key in ("category", "priority", "assignee_user_id")
    )
    return view


def _offered(suggestion: Mapping[str, Any], ticket: Mapping[str, Any]) -> set[str]:
    """The suggestions the technician was shown: those that differ from the ticket."""

    offered = set()
    if suggestion.get("category") and suggestion["category"] != (ticket.get("category") or None):
        offered.add("category")
    if suggestion.get("priority") and suggestion["priority"] != str(ticket.get("priority") or "").casefold():
        offered.add("priority")
    if suggestion.get("assignee_user_id") and ticket.get("assigned_user_id") is None:
        offered.add("assignee")
    return offered


async def _count_outcomes(offered: set[str], chosen: set[str]) -> None:
    for item in sorted(offered):
        outcome = ai_outcomes.USED if item in chosen else ai_outcomes.NOT_USED
        await ai_outcomes.record("ticket_triage", outcome, item=item)


async def apply(
    ticket_id: int, fields: Iterable[str], *, user: Mapping[str, Any]
) -> dict[str, Any]:
    """Apply the ticked suggestions; return what changed (old and new values)."""

    suggestion = await triage_repo.get(ticket_id)
    if not suggestion or suggestion.get("status") != "pending":
        raise TriageError("These suggestions have already been handled.")
    ticket = await tickets_repo.get_ticket(ticket_id)
    if not ticket:
        raise TriageError("Ticket not found.")
    chosen = {field for field in fields if field in APPLICABLE_FIELDS}
    update: dict[str, Any] = {}
    before: dict[str, Any] = {}
    if "category" in chosen and suggestion.get("category"):
        update["category"] = suggestion["category"]
        before["category"] = ticket.get("category")
    if "priority" in chosen and suggestion.get("priority"):
        update["priority"] = suggestion["priority"]
        before["priority"] = ticket.get("priority")
    if "assignee" in chosen and suggestion.get("assignee_user_id") and ticket.get("assigned_user_id") is None:
        assignee_id = int(suggestion["assignee_user_id"])
        if not await membership_repo.user_has_role_permission(
            assignee_id, _tickets_service().TICKET_ASSIGNEE_PERMISSION_KEY
        ):
            raise TriageError("The suggested technician can no longer be assigned tickets.")
        update["assigned_user_id"] = assignee_id
        before["assigned_user_id"] = None
    if update:
        await tickets_repo.update_ticket(ticket_id, **update)
    await triage_repo.decide(ticket_id, "applied", user_id=int(user["id"]))
    await _count_outcomes(_offered(suggestion, ticket), chosen)
    return {"before": before, "after": update}


async def dismiss(ticket_id: int, *, user: Mapping[str, Any]) -> None:
    suggestion = await triage_repo.get(ticket_id)
    if not suggestion or suggestion.get("status") != "pending":
        raise TriageError("These suggestions have already been handled.")
    await triage_repo.decide(ticket_id, "dismissed", user_id=int(user["id"]))
    await _count_outcomes(_offered(suggestion, await tickets_repo.get_ticket(ticket_id) or {}), set())
