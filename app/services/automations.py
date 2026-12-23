from __future__ import annotations

import asyncio
import html
import json
from collections.abc import AsyncIterator, Awaitable, Mapping, Sequence
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from importlib import import_module
import re
import uuid
from functools import lru_cache
from time import monotonic
from typing import Any

from croniter import CroniterBadDateError, croniter

from loguru import logger

from app.core.database import db
from app.repositories import automations as automation_repo
from app.repositories import tickets as tickets_repo
from app.repositories import business_hours as business_hours_repo
from app.services import automation_dispatch
from app.services import business_hours as business_hours_service
from app.services import module_dispatch
from app.services import tickets as tickets_service
from app.services import value_templates
from app.services.cron_expression import for_croniter
from app.services.cron_expression import validate as validate_cron_expression

SCHEDULED_TICKET_SCAN_BATCH_SIZE = 1000
SCHEDULED_TICKET_SCAN_MAX_CANDIDATES = 50000

TRIGGER_EVENTS: list[dict[str, str]] = [
    {"value": "tickets.created", "label": "Ticket created"},
    {"value": "tickets.triaged", "label": "Ticket triaged by AI"},
    {"value": "tickets.customer_upset", "label": "Customer sounds frustrated or angry"},
    {"value": "tickets.updated", "label": "Ticket updated"},
    {"value": "tickets.replied", "label": "Ticket reply added"},
    {"value": "tickets.details_updated", "label": "Ticket Details Updated"},
    {"value": "tickets.closed", "label": "Ticket closed"},
    {"value": "tickets.assigned", "label": "Ticket assigned"},
    {"value": "tickets.sla_at_risk", "label": "Ticket SLA at risk"},
    {"value": "tickets.sla_response_breached", "label": "Ticket response SLA breached"},
    {"value": "tickets.sla_resolution_breached", "label": "Ticket resolution SLA breached"},
    {"value": "tickets.csat_received", "label": "Ticket satisfaction survey answered"},
    {"value": "appointments.scheduled", "label": "Appointment booked"},
    {"value": "appointments.updated", "label": "Appointment changed"},
    {"value": "appointments.cancelled", "label": "Appointment cancelled"},
    {"value": "agreements.usage_threshold", "label": "Service agreement usage reached its alert level"},
    {"value": "agreements.exhausted", "label": "Service agreement hours used up"},
    {"value": "agreements.expiring", "label": "Service agreement ends within 30 days"},
    {"value": "webhook.delivered", "label": "Webhook delivered"},
    {"value": "smtp2go.opened", "label": "SMTP2Go email opened"},
    {"value": "smtp2go.clicked", "label": "SMTP2Go email clicked"},
    {"value": "smtp2go.not_engaged", "label": "SMTP2Go email not engaged"},
    {"value": "expirations.reminder", "label": "Expiration reminder requested"},
]

_EVENT_ALIASES: dict[str, tuple[str, ...]] = {
    # Backward compatibility for legacy singular ticket event names.
    "tickets.created": ("ticket.created",),
    "tickets.updated": ("ticket.updated",),
    "tickets.replied": ("ticket.replied",),
    "tickets.closed": ("ticket.closed",),
    "tickets.assigned": ("ticket.assigned",),
}


def list_trigger_events() -> list[dict[str, str]]:
    """Return the available automation trigger event options."""

    return [dict(option) for option in TRIGGER_EVENTS]


_BACKGROUND_TASKS: set[asyncio.Task[Any]] = set()


@dataclass(eq=False)
class _RunInProgress:
    """An automation this process is running now."""

    automation: Mapping[str, Any]
    context: Mapping[str, Any] | None
    task: asyncio.Task[Any] | None
    started_at: datetime


@dataclass(eq=False)
class _EventBatch:
    """The automations one event matched, in the order they run."""

    event_key: str
    context: Mapping[str, Any] | None
    waiting: list[Mapping[str, Any]]
    chain: tuple[int, ...] = ()


_RUNS_IN_PROGRESS: set[_RunInProgress] = set()
_EVENT_BATCHES: set[_EventBatch] = set()
_DEFERRED_RUNS_IN_PROGRESS: set[int] = set()
_stopping = False

ALREADY_RUNNING_REASON = "Already running on another worker"
_INTERRUPTED_MESSAGE = (
    "Stopped part-way when MyPortal restarted. Check what it had already done "
    "before running it again."
)
_STOP_GRACE_SECONDS = 20
_DEFERRED_RUN_HEARTBEAT_SECONDS = 60
_DEFERRED_RUN_STALE_AFTER = timedelta(minutes=10)
_RECENT_REPLY_EVENT_SECONDS = 10.0
_RECENT_REPLY_EVENT_EXECUTIONS: dict[tuple[int, int, int], float] = {}


def _reply_event_dedupe_key(
    automation_id: int,
    event_key: str,
    context: Mapping[str, Any] | None,
) -> tuple[int, int, int] | None:
    """Return a short-lived idempotency key for reply-backed ticket events."""

    if event_key not in {
        "tickets.updated",
        "ticket.updated",
        "tickets.replied",
        "ticket.replied",
    }:
        return None
    if not isinstance(context, Mapping):
        return None
    ticket = context.get("ticket")
    if not isinstance(ticket, Mapping):
        return None
    latest_reply = ticket.get("latest_reply")
    if not isinstance(latest_reply, Mapping):
        return None
    try:
        ticket_id = int(ticket.get("id"))
        reply_id = int(latest_reply.get("id"))
    except (TypeError, ValueError):
        return None
    if ticket_id <= 0 or reply_id <= 0:
        return None
    return (automation_id, ticket_id, reply_id)


def _claim_reply_event_execution(
    automation_id: int,
    event_key: str,
    context: Mapping[str, Any] | None,
) -> bool:
    """Prevent duplicate automation runs caused by paired reply/update events."""

    dedupe_key = _reply_event_dedupe_key(automation_id, event_key, context)
    if dedupe_key is None:
        return True

    now = monotonic()
    expired_before = now - _RECENT_REPLY_EVENT_SECONDS
    for key, seen_at in list(_RECENT_REPLY_EVENT_EXECUTIONS.items()):
        if seen_at < expired_before:
            _RECENT_REPLY_EVENT_EXECUTIONS.pop(key, None)

    previous = _RECENT_REPLY_EVENT_EXECUTIONS.get(dedupe_key)
    if previous is not None and previous >= expired_before:
        return False

    _RECENT_REPLY_EVENT_EXECUTIONS[dedupe_key] = now
    return True


def _context_ticket_identity(
    context: Mapping[str, Any] | None, result: Any = None
) -> tuple[int | None, str | None]:
    ticket_id: int | None = None
    ticket_number: str | None = None
    if isinstance(result, Mapping) and result.get("ticket_id") is None:
        # Configured action lists wrap the module result as
        # {"module": ..., "status": ..., "result": module_result}.
        nested = result.get("result")
        if isinstance(nested, Mapping):
            result = nested
    if isinstance(result, Mapping):
        raw_ticket_id = result.get("ticket_id")
        if raw_ticket_id is not None:
            try:
                ticket_id = int(raw_ticket_id)
            except (TypeError, ValueError):
                ticket_id = None
        raw_number = result.get("ticket_number") or result.get("number")
        if raw_number is not None:
            ticket_number = str(raw_number)
    if isinstance(context, Mapping):
        ticket = context.get("ticket")
        if isinstance(ticket, Mapping):
            try:
                context_ticket_id = (
                    int(ticket.get("id")) if ticket.get("id") is not None else None
                )
            except (TypeError, ValueError):
                context_ticket_id = None
            if ticket_id is None:
                ticket_id = context_ticket_id
            if ticket_number is None and ticket_id == context_ticket_id:
                raw_number = ticket.get("ticket_number") or ticket.get("number")
                if raw_number is not None:
                    ticket_number = str(raw_number)
    return ticket_id, ticket_number


def _previous_values_from_result(result: Any) -> Any:
    if not isinstance(result, Mapping):
        return None
    previous = result.get("previous_values")
    if previous is not None:
        return previous
    nested = result.get("result")
    if isinstance(nested, Mapping):
        return nested.get("previous_values")
    return None


async def _record_action_history(
    automation: Mapping[str, Any],
    *,
    action_name: str,
    action_module: str | None,
    status: str,
    result: Any,
    error_message: str | None,
    context: Mapping[str, Any] | None,
) -> None:
    automation_id = int(automation.get("id"))
    ticket_id, ticket_number = _context_ticket_identity(context, result)
    try:
        await automation_repo.record_history(
            automation_id=automation_id,
            action_name=action_name,
            action_module=action_module,
            ticket_id=ticket_id,
            ticket_number=ticket_number,
            status=status,
            previous_values=_previous_values_from_result(result),
            result_payload=result,
            error_message=error_message,
        )
    except Exception as exc:  # pragma: no cover - history must not break automations
        logger.warning(
            "Failed to record automation history",
            automation_id=automation_id,
            error=str(exc),
        )
    if ticket_id is not None:
        await _record_ticket_conversation_audit(
            automation,
            ticket_id=ticket_id,
            action_name=action_name,
            action_module=action_module,
            status=status,
            result=result,
            error_message=error_message,
            context=context,
        )


AUTOMATION_AUDIT_AUTHOR = "Automation"
# Identifies the automation run currently executing actions so audit notes
# from separate actions in the same run are never collapsed together.
_audit_run_id: ContextVar[str | None] = ContextVar("automation_audit_run_id", default=None)
_automation_chain = automation_dispatch.automation_chain
_SAVED_CHAIN_KEY = "_automation_chain"
MAX_AUTOMATION_CHAIN_DEPTH = 5
AUTOMATION_AUDIT_REFERENCE_PREFIX = tickets_repo.AUTOMATION_AUDIT_REFERENCE_PREFIX
_AUDITED_ACTION_STATUSES = {"succeeded", "failed", "deferred"}
_AUDIT_STATUS_LABELS = {
    "succeeded": "completed",
    "failed": "failed",
    "deferred": "deferred",
}
_AUDIT_VALUE_MAX_LENGTH = 200


def _audit_value(value: Any) -> str:
    if value is None or (isinstance(value, str) and not value.strip()):
        return "(empty)"
    if isinstance(value, bool):
        text = "Yes" if value else "No"
    elif isinstance(value, datetime):
        text = value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    elif isinstance(value, (Mapping, list, tuple)):
        text = json.dumps(value, default=str)
    else:
        text = str(value)
    text = " ".join(text.split())
    if len(text) > _AUDIT_VALUE_MAX_LENGTH:
        text = text[: _AUDIT_VALUE_MAX_LENGTH - 1] + "\u2026"
    return text


def _audit_result_mapping(result: Any) -> Mapping[str, Any]:
    """Return the module result payload, unwrapping action result entries."""

    if not isinstance(result, Mapping):
        return {}
    nested = result.get("result")
    if isinstance(nested, Mapping):
        return nested
    return result


async def _build_ticket_audit_body(
    automation: Mapping[str, Any],
    *,
    ticket_id: int,
    action_name: str,
    action_module: str | None,
    status: str,
    result: Any,
    error_message: str | None,
    context: Mapping[str, Any] | None,
) -> str:
    automation_name = str(automation.get("name") or "").strip() or (
        f"Automation #{automation.get('id')}"
    )
    kind = str(automation.get("kind") or "").strip().lower()
    trigger_label = "Scheduled automation" if kind == "scheduled" else "Event automation"
    if kind != "scheduled":
        event_name = str(automation.get("trigger_event") or "").strip()
        if event_name:
            trigger_label = f"{trigger_label} ({event_name})"
    ticket_update = context.get("ticket_update") if isinstance(context, Mapping) else None
    if isinstance(ticket_update, Mapping) and ticket_update.get("actor_type") == "automation_test":
        trigger_label = f"{trigger_label}, manual test run"

    action_label = str(action_name or action_module or "action").strip()
    if action_module and action_module != action_label:
        action_label = f"{action_label} ({action_module})"

    status_label = _AUDIT_STATUS_LABELS.get(status, status)
    lines: list[str] = [
        f"<p><strong>Automation:</strong> {html.escape(automation_name)}"
        f" &mdash; {html.escape(trigger_label)}</p>",
        f"<p><strong>Action:</strong> {html.escape(action_label)}"
        f" &mdash; {html.escape(status_label)}</p>",
    ]

    details: list[str] = []
    payload = _audit_result_mapping(result)
    updated_fields = payload.get("updated_fields")
    previous_values = payload.get("previous_values")
    if isinstance(updated_fields, Sequence) and not isinstance(updated_fields, str):
        current: Mapping[str, Any] = {}
        if updated_fields:
            try:
                current = await tickets_repo.get_ticket(ticket_id) or {}
            except Exception:  # pragma: no cover - audit must not break automations
                current = {}
        previous = previous_values if isinstance(previous_values, Mapping) else {}
        for field in updated_fields:
            field_name = str(field)
            label = field_name.replace("_", " ").capitalize()
            change = html.escape(f"{label}: {_audit_value(previous.get(field_name))}")
            if field_name in current:
                change += " &rarr; " + html.escape(_audit_value(current.get(field_name)))
            details.append(change)
    response = payload.get("response")
    reply_id = payload.get("reply_id")
    if reply_id is None and isinstance(response, Mapping):
        reply_id = response.get("reply_id")
    if reply_id is not None:
        visibility = ""
        is_internal = payload.get("is_internal")
        if is_internal is None and isinstance(response, Mapping):
            is_internal = response.get("is_internal")
        if is_internal is not None:
            visibility = " (internal note)" if is_internal else " (public reply)"
        details.append(html.escape(f"Added reply #{reply_id}{visibility}"))
    run_after = payload.get("run_after")
    if status == "deferred" and run_after:
        details.append(html.escape(f"Will run after {run_after}"))
    reason = payload.get("reason")
    if reason is None and isinstance(result, Mapping):
        reason = result.get("reason")
    if reason:
        details.append(html.escape(f"Reason: {_audit_value(reason)}"))
    if error_message:
        details.append(html.escape(f"Error: {_audit_value(error_message)}"))

    if details:
        lines.append(
            "<ul>" + "".join(f"<li>{item}</li>" for item in details) + "</ul>"
        )
    return "".join(lines)


async def _record_ticket_conversation_audit(
    automation: Mapping[str, Any],
    *,
    ticket_id: int,
    action_name: str,
    action_module: str | None,
    status: str,
    result: Any,
    error_message: str | None,
    context: Mapping[str, Any] | None,
) -> None:
    """Add an internal "Automation" note to the ticket conversation history.

    Gives admins an audit trail of every automation action taken on a ticket
    directly in the ticket timeline.  Skipped actions are not recorded because
    scheduled automations re-evaluate tickets on every tick, and an identical
    note is not repeated back-to-back so a repeatedly failing action does not
    flood the conversation.
    """

    if status not in _AUDITED_ACTION_STATUSES:
        return
    try:
        automation_id = int(automation.get("id"))
        body = await _build_ticket_audit_body(
            automation,
            ticket_id=ticket_id,
            action_name=action_name,
            action_module=action_module,
            status=status,
            result=result,
            error_message=error_message,
            context=context,
        )
        # ticket_replies has a unique key on (ticket_id, external_reference),
        # so each note gets its own reference under the automation's prefix:
        # automation:<id>:<run>:<note>.  The run segment lets separate actions
        # in one run keep identical notes while repeated runs are collapsed.
        reference_prefix = f"{AUTOMATION_AUDIT_REFERENCE_PREFIX}{automation_id}:"
        run_id = _audit_run_id.get() or uuid.uuid4().hex[:16]
        latest = await tickets_repo.get_latest_reply(ticket_id)
        latest_reference = str((latest or {}).get("external_reference") or "")
        if (
            latest_reference.startswith(reference_prefix)
            and not latest_reference.startswith(f"{reference_prefix}{run_id}:")
            and latest.get("body") == body
        ):
            return
        external_reference = f"{reference_prefix}{run_id}:{uuid.uuid4().hex[:16]}"
        await tickets_repo.create_reply(
            ticket_id=ticket_id,
            author_id=None,
            body=body,
            is_internal=True,
            minutes_spent=None,
            is_billable=False,
            external_reference=external_reference,
            author_display_name=AUTOMATION_AUDIT_AUTHOR,
        )
    except Exception as exc:  # pragma: no cover - audit must not break automations
        logger.warning(
            "Failed to record automation audit note on ticket",
            automation_id=automation.get("id"),
            ticket_id=ticket_id,
            error=str(exc),
        )


def _action_failure_entry(
    module_slug: str, exc_message: str, module_payload: Any
) -> dict[str, Any]:
    """Build a failed action result, keeping any explicit ticket target."""

    entry: dict[str, Any] = {
        "module": module_slug,
        "status": "failed",
        "error": exc_message,
    }
    if isinstance(module_payload, Mapping):
        explicit_ticket_id = module_payload.get("ticket_id")
        if explicit_ticket_id not in (None, ""):
            entry["ticket_id"] = explicit_ticket_id
    return entry


async def _record_legacy_action_exception(
    automation: Mapping[str, Any],
    module_slug: str,
    exc: Exception,
    context: Mapping[str, Any] | None,
    module_payload: Any = None,
) -> None:
    """Record a raised legacy ``action_module`` failure before re-raising it."""

    exc_message = str(exc)
    await _record_action_history(
        automation,
        action_name=module_slug,
        action_module=module_slug,
        status="failed",
        result=_action_failure_entry(module_slug, exc_message, module_payload),
        error_message=exc_message,
        context=context,
    )


# Payload keys a module renders itself.  RMM script values are resolved per
# device ({{asset.*}}, {{company.variables.*}}), which the automation context
# cannot fill, so they reach the module as entered.  Custom LLM prompt
# instructions are trusted prompt text: rendering {{ticket.*}} into them would
# let customer content bypass the prompt's untrusted-data boundary, so ticket
# data reaches that module only through its own untrusted records.  Its
# attachment selector stays as entered too, so ticket content cannot widen
# which files are sent to the model.
_UNRENDERED_PAYLOAD_KEYS: dict[str, tuple[str, ...]] = {
    "rmm-script": ("values",),
    "ai-custom-prompt": (
        "instructions",
        "desired_outcome",
        "choices",
        "include_attachments",
    ),
}


async def _render_action_payload(
    module_slug: str, payload: Mapping[str, Any], context: Mapping[str, Any] | None
) -> dict[str, Any]:
    payload = dict(payload)
    kept = {
        key: payload.pop(key)
        for key in _UNRENDERED_PAYLOAD_KEYS.get(module_slug, ())
        if key in payload
    }
    rendered = await value_templates.render_value_async(payload, context)
    rendered.update(kept)
    return rendered


def _normalise_actions(actions: Any) -> list[dict[str, Any]]:
    normalised: list[dict[str, Any]] = []
    if not isinstance(actions, list):
        return normalised
    for index, entry in enumerate(actions):
        if not isinstance(entry, Mapping):
            continue
        module = str(entry.get("module") or "").strip()
        if not module:
            continue
        payload = entry.get("payload")
        if not isinstance(payload, Mapping):
            payload = {}
        order_raw = entry.get("order")
        try:
            order = int(order_raw) if order_raw is not None else index
        except (TypeError, ValueError):
            order = index
        note = str(entry.get("note") or "").strip()
        action: dict[str, Any] = {
            "order": order,
            "module": module,
            "payload": dict(payload),
        }
        if note:
            action["note"] = note
        try:
            output_var = normalise_step_output_var(entry.get("output_var"))
        except ValueError:
            output_var = None
        if output_var:
            action["output_var"] = output_var
        try:
            run_if = normalise_step_condition(entry.get("run_if"))
        except ValueError as exc:
            # Never fall back to "always run" when a condition is unreadable.
            action["run_if_error"] = str(exc)
        else:
            if run_if:
                action["run_if"] = run_if
        normalised.append(action)
    normalised.sort(key=lambda a: a["order"])
    return normalised


_STEP_OUTPUT_VAR_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
_RESERVED_STEP_OUTPUT_VARS = frozenset(
    {"context", "now", "ticket", "vars", "company", "user", "requester"}
)
_STEP_CONDITION_FIELD_PATTERN = re.compile(r"^[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+){0,7}$")
_STEP_CONDITION_VALUE_MAX_LENGTH = 500
_STEP_CONDITION_MAX = 10
_STEP_EMPTY_OPERATORS = frozenset({"is_empty", "is_not_empty"})
_STEP_CONDITION_OPERATORS = frozenset(
    {
        "equals",
        "not_equals",
        "contains",
        "not_contains",
        "starts_with",
        "ends_with",
        "in",
        "not_in",
        "greater_than",
        "greater_than_or_equal",
        "less_than",
        "less_than_or_equal",
    }
) | _STEP_EMPTY_OPERATORS
# Modules whose results contain model-written text. Kept here rather than
# imported from ``modules`` to avoid an import cycle; a test keeps it in step.
_AI_OUTPUT_MODULE_SLUGS = frozenset(
    {
        "ai-rename-ticket",
        "ai-classify-ticket",
        "ai-link-related",
        "ai-request-missing-info",
        "ai-custom-prompt",
        "run-troubleshooting-bot",
        "reprocess-ai",
        "whisperx",
        "ollama",
    }
)
# Values validated against an admin-written list, safe to compare verbatim.
_AI_OUTPUT_UNESCAPED_KEYS = frozenset({"status", "choice"})
_STEP_OUTPUT_DROPPED_KEYS = frozenset({"context", "response", "prompt"})


def normalise_step_output_var(raw: Any) -> str | None:
    """Return a step's "save result as" name, or ``None`` when not set."""

    name = str(raw or "").strip()
    if not name:
        return None
    if not _STEP_OUTPUT_VAR_PATTERN.fullmatch(name):
        raise ValueError(
            "Result names must start with a lowercase letter and use only "
            "lowercase letters, numbers and underscores (up to 40 characters)."
        )
    if name in _RESERVED_STEP_OUTPUT_VARS:
        raise ValueError(f'"{name}" is reserved; choose another result name.')
    return name


def normalise_step_condition(raw: Any) -> dict[str, Any] | None:
    """Validate a step's "run only if" rules; ``None`` means always run."""

    if raw is None or raw == {} or raw == "":
        return None
    if not isinstance(raw, Mapping):
        raise ValueError("Run-if conditions must be an object.")
    match = str(raw.get("match") or "all").strip().lower()
    if match not in {"all", "any"}:
        raise ValueError('Run-if match must be "all" or "any".')
    conditions_raw = raw.get("conditions")
    if conditions_raw is None:
        return None
    if not isinstance(conditions_raw, list):
        raise ValueError("Run-if conditions must be a list.")
    if len(conditions_raw) > _STEP_CONDITION_MAX:
        raise ValueError(f"A step can have at most {_STEP_CONDITION_MAX} conditions.")
    conditions: list[dict[str, Any]] = []
    for entry in conditions_raw:
        if not isinstance(entry, Mapping):
            raise ValueError("Each run-if condition must be an object.")
        field = str(entry.get("field") or "").strip()
        if not _STEP_CONDITION_FIELD_PATTERN.fullmatch(field):
            raise ValueError(f'"{field}" is not a valid value to check.')
        operator = str(entry.get("operator") or "equals").strip().lower()
        if operator not in _STEP_CONDITION_OPERATORS:
            raise ValueError(f'"{operator}" is not a supported comparison.')
        condition: dict[str, Any] = {"field": field, "operator": operator}
        if operator not in _STEP_EMPTY_OPERATORS:
            value = entry.get("value")
            if not isinstance(value, (bool, int, float)):
                value = "" if value is None else str(value)
                if len(value) > _STEP_CONDITION_VALUE_MAX_LENGTH:
                    raise ValueError("Run-if values must be 500 characters or fewer.")
            condition["value"] = value
        conditions.append(condition)
    if not conditions:
        return None
    return {"match": match, "conditions": conditions}


def validate_step_flow(actions: Sequence[Mapping[str, Any]]) -> None:
    """Check result names are unique and conditions only use earlier results.

    ``actions`` must already be in run order.
    """

    saved: set[str] = set()
    for index, action in enumerate(actions, start=1):
        run_if = normalise_step_condition(action.get("run_if"))
        for condition in (run_if or {}).get("conditions", []):
            parts = condition["field"].split(".")
            if parts[0] == "vars" and len(parts) > 1 and parts[1] not in saved:
                raise ValueError(
                    f'Step {index} checks "{condition["field"]}" before any '
                    f'earlier step saves a result named "{parts[1]}".'
                )
        name = normalise_step_output_var(action.get("output_var"))
        if name:
            if name in saved:
                raise ValueError(f'The result name "{name}" is used more than once.')
            saved.add(name)


def _is_empty_step_value(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (Mapping, list, tuple, set)):
        return not value
    return False


def _step_condition_check(condition: Mapping[str, Any], context: Mapping[str, Any]) -> bool:
    actual = _resolve_context_value(context, str(condition.get("field") or ""))
    operator = str(condition.get("operator") or "equals")
    if operator == "is_empty":
        return _is_empty_step_value(actual)
    if operator == "is_not_empty":
        return not _is_empty_step_value(actual)
    if actual is None:
        return operator in {"not_equals", "not_contains", "not_in"}
    if operator in {"contains", "not_contains", "starts_with", "ends_with"}:
        # Plain-English comparisons: ignore letter case.
        actual_text = str(actual).casefold() if not isinstance(actual, list) else [
            str(item).casefold() for item in actual
        ]
        return _compare_values(
            actual_text, str(condition.get("value") or "").casefold(), operator
        )
    return _compare_values(actual, condition.get("value"), operator)


def _step_condition_matches(run_if: Mapping[str, Any], context: Mapping[str, Any]) -> bool:
    checks = (
        _step_condition_check(condition, context)
        for condition in run_if.get("conditions") or []
    )
    return any(checks) if run_if.get("match") == "any" else all(checks)


def _escape_ai_output(value: Any, key: str | None = None) -> Any:
    if isinstance(value, str):
        return value if key in _AI_OUTPUT_UNESCAPED_KEYS else html.escape(value)
    if isinstance(value, Mapping):
        return {k: _escape_ai_output(v, str(k)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_escape_ai_output(item) for item in value]
    return value


def _step_output(module_slug: str, status: str, result: Any, error: str | None) -> dict[str, Any]:
    output: dict[str, Any] = (
        {k: v for k, v in result.items() if k not in _STEP_OUTPUT_DROPPED_KEYS}
        if isinstance(result, Mapping)
        else ({} if result is None else {"result": result})
    )
    output["status"] = status
    if error and not output.get("error"):
        output["error"] = error
    if module_slug in _AI_OUTPUT_MODULE_SLUGS:
        # Model text can be steered by whoever wrote the ticket; escape it so
        # a later email or note cannot be made to carry markup or links.
        output = _escape_ai_output(output)
    return output


class _StepFlow:
    """Carries each step's saved result to later steps in one run."""

    def __init__(self, context: Mapping[str, Any] | None) -> None:
        base = dict(context) if isinstance(context, Mapping) else {}
        existing = base.get("vars")
        self.vars: dict[str, Any] = dict(existing) if isinstance(existing, Mapping) else {}
        base["vars"] = self.vars
        self.context: dict[str, Any] = base

    def skip_reason(self, action: Mapping[str, Any]) -> str | None:
        if action.get("run_if_error"):
            return f"Run-if condition is invalid: {action['run_if_error']}"
        run_if = action.get("run_if")
        if not run_if or _step_condition_matches(run_if, self.context):
            return None
        return "Run-if conditions not met"

    def record(
        self,
        action: Mapping[str, Any],
        status: str,
        result: Any = None,
        error: str | None = None,
    ) -> None:
        name = action.get("output_var")
        if name:
            self.vars[str(name)] = _step_output(
                str(action.get("module") or ""), status, result, error
            )


async def _record_skipped_step(
    automation: Mapping[str, Any],
    action: Mapping[str, Any],
    flow: _StepFlow,
    reason: str,
    context: Mapping[str, Any] | None,
) -> dict[str, Any]:
    module_slug = action["module"]
    entry = {"module": module_slug, "status": "skipped", "reason": reason}
    flow.record(action, "skipped", entry)
    await _record_action_history(
        automation,
        action_name=action.get("note") or module_slug,
        action_module=module_slug,
        status="skipped",
        result=entry,
        error_message=None,
        context=context,
    )
    return entry


def _project_sequence_field(value: Sequence[Any], field: str) -> str | None:
    projected: list[str] = []
    for item in value:
        item_value: Any = None
        if isinstance(item, Mapping):
            item_value = item.get(field)
        elif not isinstance(item, (str, bytes, bytearray)):
            item_value = getattr(item, field, None)
        if item_value is None:
            continue
        rendered = str(item_value).strip()
        if rendered:
            projected.append(rendered)
    if not projected:
        return None
    return ", ".join(projected)


def _resolve_context_value(context: Mapping[str, Any] | None, path: str) -> Any:
    if not context or not path:
        return None
    current: Any = context
    for segment in path.split("."):
        if isinstance(current, Mapping):
            current = current.get(segment)
        elif isinstance(current, Sequence) and not isinstance(
            current, (str, bytes, bytearray)
        ):
            try:
                index = int(segment)
            except (TypeError, ValueError):
                current = _project_sequence_field(current, segment)
                if current is None:
                    return None
                continue
            if index < 0 or index >= len(current):
                return None
            current = current[index]
        else:
            return None
    return current


@lru_cache(maxsize=256)
def _compile_like_pattern(pattern: str) -> re.Pattern[str]:
    pieces: list[str] = ["^"]
    escaped = False
    for char in pattern:
        if escaped:
            pieces.append(re.escape(char))
            escaped = False
            continue
        if char == "\\":
            escaped = True
            continue
        if char == "%":
            pieces.append(".*")
            continue
        if char == "_":
            pieces.append(".")
            continue
        pieces.append(re.escape(char))
    if escaped:
        pieces.append(re.escape("\\"))
    pieces.append("$")
    return re.compile("".join(pieces))


def _normalise_string_token(value: str) -> str:
    """Return a stable token for comparing human labels with stored slugs."""

    text = value.strip().casefold()
    return re.sub(r"[^a-z0-9]+", "_", text).strip("_")


def _has_unescaped_like_wildcard(value: str) -> bool:
    escaped = False
    for char in value:
        if escaped:
            escaped = False
            continue
        if char == "\\":
            escaped = True
            continue
        if char == "%":
            return True
    return False


def _string_value_matches(actual: Any, expected: str) -> bool:
    if not isinstance(actual, str):
        return False
    pattern = _compile_like_pattern(expected)
    if pattern.fullmatch(actual):
        return True
    if _has_unescaped_like_wildcard(expected):
        return False
    return _normalise_string_token(actual) == _normalise_string_token(expected)


_REGEX_PATTERN_MAX_LENGTH = 256
_REGEX_INPUT_MAX_LENGTH = 4096


def _split_membership_values(expected: Any) -> list[Any]:
    if isinstance(expected, str):
        return [item.strip() for item in expected.split(",") if item.strip()]
    if isinstance(expected, Sequence) and not isinstance(
        expected, (str, bytes, bytearray)
    ):
        return list(expected)
    return [expected]


def _string_operator_matches(actual: Any, expected: Any, operator: str) -> bool:
    if not isinstance(actual, str) or not isinstance(expected, str):
        return False
    if operator == "starts_with":
        return actual.startswith(expected)
    if operator == "ends_with":
        return actual.endswith(expected)
    if operator == "contains":
        return expected in actual
    if operator == "not_contains":
        return expected not in actual
    if operator == "regex":
        if len(expected) > _REGEX_PATTERN_MAX_LENGTH:
            return False
        try:
            return bool(re.search(expected, actual[:_REGEX_INPUT_MAX_LENGTH]))
        except re.error:
            return False
    return False


_BOOLEAN_STRING_VALUES: dict[str, bool] = {
    "true": True,
    "1": True,
    "yes": True,
    "on": True,
    "false": False,
    "0": False,
    "no": False,
    "off": False,
}


def _boolean_string_matches(actual: Any, expected: str) -> bool:
    if not isinstance(actual, bool):
        return False
    expected_text = expected.strip().casefold()
    if expected_text not in _BOOLEAN_STRING_VALUES:
        return False
    return actual is _BOOLEAN_STRING_VALUES[expected_text]


def _value_matches(actual: Any, expected: Any) -> bool:
    if isinstance(expected, Sequence) and not isinstance(
        expected, (str, bytes, bytearray)
    ):
        return any(_value_matches(actual, candidate) for candidate in expected)
    if isinstance(actual, Sequence) and not isinstance(actual, (str, bytes, bytearray)):
        return any(_value_matches(candidate, expected) for candidate in actual)
    if isinstance(expected, str):
        return _boolean_string_matches(actual, expected) or _string_value_matches(
            actual, expected
        )
    return actual == expected


def _coerce_comparable(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.timestamp()
    if isinstance(value, date):
        return datetime.combine(value, time.min, tzinfo=timezone.utc).timestamp()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return text
        try:
            return float(text)
        except ValueError:
            return text.casefold()
    return value


def _compare_values(actual: Any, expected: Any, operator: str) -> bool:
    if isinstance(actual, Sequence) and not isinstance(actual, (str, bytes, bytearray)):
        if operator in {"not_contains", "not_in"}:
            return all(
                _compare_values(candidate, expected, operator) for candidate in actual
            )
        return any(
            _compare_values(candidate, expected, operator) for candidate in actual
        )

    if operator in {"in", "not_in"}:
        candidates = _split_membership_values(expected)
        matched = any(_value_matches(actual, candidate) for candidate in candidates)
        return matched if operator == "in" else not matched

    string_operators = {"starts_with", "ends_with", "contains", "not_contains", "regex"}
    if operator in string_operators:
        return _string_operator_matches(actual, expected, operator)

    actual_value = _coerce_comparable(actual)
    expected_value = _coerce_comparable(expected)
    try:
        if operator == "not_equals":
            return not _value_matches(actual, expected)
        if operator == "greater_than":
            return actual_value > expected_value
        if operator == "greater_than_or_equal":
            return actual_value >= expected_value
        if operator == "less_than":
            return actual_value < expected_value
        if operator == "less_than_or_equal":
            return actual_value <= expected_value
    except TypeError:
        return False
    return _value_matches(actual, expected)


def _operator_filters_match(
    filters: Mapping[str, Any],
    context: Mapping[str, Any] | None,
    *,
    operator: str,
) -> bool:
    if not filters:
        return False
    for key, expected in filters.items():
        lookup_key = str(key)
        actual = _resolve_context_value(context, lookup_key)
        if actual is None and "." not in lookup_key and isinstance(context, Mapping):
            ticket_ctx = context.get("ticket")
            if isinstance(ticket_ctx, Mapping):
                fallback = _resolve_context_value(ticket_ctx, lookup_key)
                if fallback is not None:
                    actual = fallback
        if not _compare_values(actual, expected, operator):
            return False
    return True


_FILTER_OPERATOR_KEYS: dict[str, str] = {
    "equals": "equals",
    "not_equals": "not_equals",
    "not equals": "not_equals",
    "not-equals": "not_equals",
    "in": "in",
    "not_in": "not_in",
    "not in": "not_in",
    "not-in": "not_in",
    "gt": "greater_than",
    "greater_than": "greater_than",
    "greater than": "greater_than",
    "greater-than": "greater_than",
    "gte": "greater_than_or_equal",
    "greater_than_or_equal": "greater_than_or_equal",
    "greater than or equal": "greater_than_or_equal",
    "greater-than-or-equal": "greater_than_or_equal",
    "lt": "less_than",
    "less_than": "less_than",
    "less than": "less_than",
    "less-than": "less_than",
    "lte": "less_than_or_equal",
    "less_than_or_equal": "less_than_or_equal",
    "less than or equal": "less_than_or_equal",
    "less-than-or-equal": "less_than_or_equal",
    "starts_with": "starts_with",
    "starts with": "starts_with",
    "starts-with": "starts_with",
    "ends_with": "ends_with",
    "ends with": "ends_with",
    "ends-with": "ends_with",
    "contains": "contains",
    "not_contains": "not_contains",
    "not contains": "not_contains",
    "not-contains": "not_contains",
    "regex": "regex",
}


def _filters_match(
    filters: Mapping[str, Any] | None, context: Mapping[str, Any] | None
) -> bool:
    if not filters:
        return True
    if not isinstance(filters, Mapping):
        return False

    if "any" in filters:
        options = filters["any"]
        if not isinstance(options, Sequence):
            return False
        return any(
            _filters_match(
                option if isinstance(option, Mapping) else {"match": option}, context
            )
            for option in options
        )

    if "all" in filters:
        requirements = filters["all"]
        if not isinstance(requirements, Sequence):
            return False
        return all(
            _filters_match(
                (
                    requirement
                    if isinstance(requirement, Mapping)
                    else {"match": requirement}
                ),
                context,
            )
            for requirement in requirements
        )

    if "not" in filters:
        return not _filters_match(filters.get("not"), context)

    for filter_key, operator in _FILTER_OPERATOR_KEYS.items():
        comparison_filters = filters.get(filter_key)
        if isinstance(comparison_filters, Mapping):
            return _operator_filters_match(
                comparison_filters, context, operator=operator
            )

    matchers: Mapping[str, Any] | None
    if "match" in filters and isinstance(filters["match"], Mapping):
        matchers = filters["match"]
    else:
        matchers = filters

    if not isinstance(matchers, Mapping):
        return False

    for key, expected in matchers.items():
        lookup_key = str(key)
        actual = _resolve_context_value(context, lookup_key)
        # Backward-compatible fallback: bare keys (no dot) that don't resolve at
        # the top level are re-tried under "ticket" when that sub-context exists.
        # This makes filters like {"status": "new"} equivalent to
        # {"ticket.status": "new"} for ticket events.
        if actual is None and "." not in lookup_key and isinstance(context, Mapping):
            ticket_ctx = context.get("ticket")
            if isinstance(ticket_ctx, Mapping):
                fallback = _resolve_context_value(ticket_ctx, lookup_key)
                if fallback is not None:
                    actual = fallback
        if isinstance(expected, Mapping):
            if not isinstance(actual, Mapping):
                return False
            if not _filters_match(expected, actual):
                return False
        else:
            if not _value_matches(actual, expected):
                return False
    return True


# Ticket values that stay the same when the company, people and replies are
# loaded, so conditions on them can be decided before doing that work.
_STORED_TICKET_FILTER_FIELDS = frozenset(
    {
        "id",
        "status",
        "priority",
        "category",
        "subject",
        "company_id",
        "assigned_user_id",
        "requester_id",
        "module_slug",
    }
    | {
        f"{prefix}{separator}{unit}"
        for prefix in ("age", "updated_age", "in_status_age", "last_reply_age", "last_activity_age")
        for separator in ("_", ".")
        for unit in ("minutes", "hours", "days")
    }
)


def _filters_match_stored_fields(
    filters: Any, context: Mapping[str, Any]
) -> bool | None:
    """Evaluate as much of ``filters`` as stored ticket values can decide.

    Follows :func:`_filters_match`, but returns ``None`` where the answer
    depends on something that has not been loaded yet.
    """
    if not isinstance(filters, Mapping) or not filters:
        return None
    if "any" in filters or "all" in filters:
        # ``_filters_match`` gives "any" precedence when both are present.
        decisive = "any" in filters
        options = filters["any"] if decisive else filters["all"]
        if not isinstance(options, Sequence):
            return None
        results = [
            _filters_match_stored_fields(
                option if isinstance(option, Mapping) else {"match": option}, context
            )
            for option in options
        ]
        if decisive in results:
            return decisive
        return None if None in results else not decisive
    if "not" in filters:
        inner = _filters_match_stored_fields(filters["not"], context)
        return None if inner is None else not inner

    conditions: Any = filters
    for key in (*_FILTER_OPERATOR_KEYS, "match"):
        if isinstance(filters.get(key), Mapping):
            conditions = filters[key]
            break
    if not conditions or not all(
        str(key).removeprefix("ticket.") in _STORED_TICKET_FILTER_FIELDS for key in conditions
    ):
        return None
    return _filters_match(filters, context)


_OPERATOR_PHRASES: dict[str, str] = {
    "equals": "is",
    "not_equals": "is not",
    "in": "is one of",
    "not_in": "is not one of",
    "greater_than": "is greater than",
    "greater_than_or_equal": "is at least",
    "less_than": "is less than",
    "less_than_or_equal": "is at most",
    "starts_with": "starts with",
    "ends_with": "ends with",
    "contains": "contains",
    "not_contains": "does not contain",
    "regex": "matches the pattern",
}


def _describe_filter_value(value: Any) -> str:
    if value is None or value == "":
        return "empty"
    if isinstance(value, Mapping):
        text = json.dumps(value, default=str)
    elif isinstance(value, (list, tuple, set)):
        text = ", ".join(str(item) for item in value) or "empty"
    else:
        text = str(value)
    text = " ".join(text.split())
    if len(text) > 120:
        text = text[:117] + "..."
    return f"\"{text}\""


def _lookup_filter_value(context: Mapping[str, Any] | None, key: str) -> Any:
    actual = _resolve_context_value(context, key)
    if actual is None and "." not in key and isinstance(context, Mapping):
        ticket_ctx = context.get("ticket")
        if isinstance(ticket_ctx, Mapping):
            fallback = _resolve_context_value(ticket_ctx, key)
            if fallback is not None:
                actual = fallback
    return actual


def explain_filter_mismatch(
    filters: Mapping[str, Any] | None,
    context: Mapping[str, Any] | None,
    *,
    prefix: str = "",
) -> str:
    """Describe, in plain English, the first trigger condition that failed."""

    generic = "The trigger conditions did not match this event."
    if not isinstance(filters, Mapping):
        return "The trigger conditions are not in a supported format."

    if "any" in filters:
        options = filters["any"]
        if not isinstance(options, Sequence) or isinstance(options, (str, bytes)):
            return "The 'any of' conditions are not in a supported format."
        reasons = [
            explain_filter_mismatch(
                option if isinstance(option, Mapping) else {"match": option},
                context,
                prefix=prefix,
            )
            for option in options
        ]
        if not reasons:
            return "The 'any of' group has no conditions."
        shown = reasons[:3]
        more = len(reasons) - len(shown)
        summary = " OR ".join(shown)
        if more > 0:
            summary += f" (and {more} more)"
        return f"None of the alternative conditions matched: {summary}"

    if "all" in filters:
        requirements = filters["all"]
        if not isinstance(requirements, Sequence) or isinstance(requirements, (str, bytes)):
            return "The 'all of' conditions are not in a supported format."
        for requirement in requirements:
            candidate = (
                requirement if isinstance(requirement, Mapping) else {"match": requirement}
            )
            if not _filters_match(candidate, context):
                return explain_filter_mismatch(candidate, context, prefix=prefix)
        return generic

    if "not" in filters:
        return "An excluded ('not') condition matched this event."

    for filter_key, operator in _FILTER_OPERATOR_KEYS.items():
        comparison_filters = filters.get(filter_key)
        if isinstance(comparison_filters, Mapping):
            if not comparison_filters:
                return "A condition group has no fields."
            phrase = _OPERATOR_PHRASES.get(operator, operator.replace("_", " "))
            for key, expected in comparison_filters.items():
                actual = _lookup_filter_value(context, str(key))
                if not _compare_values(actual, expected, operator):
                    return (
                        f"{prefix}{key} {phrase} {_describe_filter_value(expected)}"
                        f" was not true (value was {_describe_filter_value(actual)})."
                    )
            return generic

    matchers = filters.get("match") if isinstance(filters.get("match"), Mapping) else filters
    for key, expected in matchers.items():
        lookup_key = str(key)
        actual = _lookup_filter_value(context, lookup_key)
        if isinstance(expected, Mapping):
            if not isinstance(actual, Mapping):
                return f"{prefix}{lookup_key} has no value for this event."
            if not _filters_match(expected, actual):
                return explain_filter_mismatch(
                    expected, actual, prefix=f"{prefix}{lookup_key}."
                )
        elif not _value_matches(actual, expected):
            return (
                f"{prefix}{lookup_key} is {_describe_filter_value(expected)} was not true"
                f" (value was {_describe_filter_value(actual)})."
            )
    return generic


def _serialise_datetime(value: Any) -> str | None:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    return None


def _age_metrics(value: Any, *, now: datetime) -> dict[str, Any]:
    if not isinstance(value, datetime):
        return {"seconds": None, "minutes": None, "hours": None, "days": None}
    timestamp = (
        value.astimezone(timezone.utc)
        if value.tzinfo
        else value.replace(tzinfo=timezone.utc)
    )
    seconds = max(0.0, (now - timestamp).total_seconds())
    return {
        "seconds": seconds,
        "minutes": seconds / 60,
        "hours": seconds / 3600,
        "days": seconds / 86400,
    }


def _attach_ticket_age_context(
    ticket: Mapping[str, Any], *, now: datetime
) -> dict[str, Any]:
    enriched = dict(ticket)
    created_at = enriched.get("created_at")
    updated_at = enriched.get("updated_at")
    status_changed_at = enriched.get("status_changed_at") or created_at
    latest_reply_at = enriched.get("latest_reply_at")
    last_activity_at = latest_reply_at or updated_at or created_at

    enriched["age"] = _age_metrics(created_at, now=now)
    enriched["updated_age"] = _age_metrics(updated_at, now=now)
    enriched["status_changed_at"] = status_changed_at
    enriched["in_status_age"] = _age_metrics(status_changed_at, now=now)
    enriched["last_reply_at"] = latest_reply_at
    enriched["last_activity_at"] = last_activity_at
    enriched["last_reply_age"] = _age_metrics(latest_reply_at or created_at, now=now)
    enriched["last_activity_age"] = _age_metrics(last_activity_at, now=now)

    # Flat aliases keep the builder simple and make advanced JSON easy to read.
    for prefix in (
        "age",
        "updated_age",
        "in_status_age",
        "last_reply_age",
        "last_activity_age",
    ):
        metrics = enriched.get(prefix)
        if isinstance(metrics, Mapping):
            for unit, metric_value in metrics.items():
                enriched[f"{prefix}_{unit}"] = metric_value
    enriched["status_changed_at_iso"] = _serialise_datetime(status_changed_at)
    enriched["last_reply_at_iso"] = _serialise_datetime(latest_reply_at)
    enriched["last_activity_at_iso"] = _serialise_datetime(last_activity_at)
    return enriched


def _references_business_hours(automation: Mapping[str, Any]) -> bool:
    haystack = json.dumps(
        [automation.get("trigger_filters"), automation.get("action_payload")], default=str
    )
    return "business_hours" in haystack


async def _attach_business_hours_context(
    context: Mapping[str, Any] | None,
) -> Mapping[str, Any] | None:
    """Expose ``business_hours.company_open``/``global_open`` to filters and templates."""

    if not isinstance(context, Mapping) or "business_hours" in context:
        return context
    try:
        business_hours = await business_hours_service.business_hours_context(context)
    except Exception as exc:  # pragma: no cover - business hours must not block automations
        logger.warning("Failed to build business hours context", error=str(exc))
        return context
    enriched = dict(context)
    enriched["business_hours"] = business_hours
    return enriched


async def _apply_business_hours_gate(
    automation: Mapping[str, Any],
    context: Mapping[str, Any] | None,
    *,
    event_name: str | None,
    allow_pause: bool,
) -> dict[str, Any] | None:
    """Skip or defer an automation outside business hours.

    Returns ``None`` when the automation may run now, otherwise a result entry
    describing why it did not run.
    """

    gate = await business_hours_service.automation_gate(automation, context)
    if gate is None:
        return None
    automation_id = int(automation.get("id"))
    run_after = gate.get("run_after")
    if gate.get("action") == "pause" and allow_pause and isinstance(run_after, datetime):
        try:
            await business_hours_repo.create_deferred_run(
                automation_id=automation_id,
                event_name=event_name,
                company_id=gate.get("company_id"),
                ticket_id=business_hours_service.ticket_id_from_context(context),
                context=_context_to_save(context, _automation_chain.get()),
                run_after=run_after,
            )
        except Exception as exc:
            logger.error(
                "Failed to defer automation until business hours",
                automation_id=automation_id,
                error=str(exc),
            )
            return {
                "automation_id": automation_id,
                "status": "failed",
                "reason": "business_hours_defer_failed",
            }
        entry = {
            "automation_id": automation_id,
            "status": "deferred",
            "reason": "outside_business_hours",
            "run_after": run_after.isoformat(),
        }
        await _record_action_history(
            automation,
            action_name="Paused until business hours",
            action_module=None,
            status="deferred",
            result=entry,
            error_message=None,
            context=context,
        )
        return entry
    entry = {
        "automation_id": automation_id,
        "status": "skipped",
        "reason": "outside_business_hours",
    }
    await _record_action_history(
        automation,
        action_name="Skipped outside business hours",
        action_module=None,
        status="skipped",
        result=entry,
        error_message=None,
        context=context,
    )
    return entry


def _is_ticket_scoped_scheduled_automation(automation: Mapping[str, Any]) -> bool:
    if str(automation.get("kind") or "").strip().lower() != "scheduled":
        return False
    filters = automation.get("trigger_filters")
    if not isinstance(filters, Mapping):
        return False
    haystack = json.dumps({"filters": filters}, default=str)
    return "ticket" in haystack


def _as_utc(value: datetime) -> datetime:
    return (
        value.astimezone(timezone.utc)
        if value.tzinfo
        else value.replace(tzinfo=timezone.utc)
    )


_CADENCES = frozenset({"hourly", "daily", "weekly", "monthly"})
_SCHEDULE_FIELDS = ("kind", "cadence", "cron_expression", "run_once", "scheduled_time")


def validate_schedule(automation: Mapping[str, Any]) -> None:
    """Raise a plain-English ``ValueError`` when a schedule could never run."""

    if str(automation.get("kind") or "").strip().lower() != "scheduled":
        return
    active = str(automation.get("status") or "").strip().lower() == "active"
    if automation.get("run_once"):
        if active and not automation.get("scheduled_time"):
            raise ValueError("Choose the date and time for a one-time automation.")
        return
    cron_expression = str(automation.get("cron_expression") or "").strip()
    if cron_expression:
        try:
            validate_cron_expression(cron_expression)
            croniter(
                for_croniter(cron_expression), datetime.now(timezone.utc)
            ).get_next(datetime)
        except CroniterBadDateError:
            raise ValueError(
                f'The cron expression "{cron_expression}" never comes due.'
            ) from None
        except (ValueError, KeyError) as exc:
            raise ValueError(
                f'The cron expression "{cron_expression}" is not valid: {exc}'
            ) from exc
        return
    cadence = str(automation.get("cadence") or "").strip().lower()
    if cadence and cadence not in _CADENCES:
        raise ValueError(
            "Choose hourly, daily, weekly or monthly, or enter a cron expression."
        )
    if active and not cadence:
        raise ValueError(
            "Choose how often the automation runs, or enter a cron expression."
        )


def calculate_next_run(
    automation: Mapping[str, Any],
    *,
    reference: datetime | None = None,
) -> datetime | None:
    reference_time = reference or datetime.now(timezone.utc)
    kind = str(automation.get("kind") or "").strip().lower()
    if kind != "scheduled":
        return None

    # Handle one-time scheduling
    run_once = automation.get("run_once")
    if run_once:
        scheduled_time = automation.get("scheduled_time")
        last_run_at = automation.get("last_run_at")

        if not isinstance(scheduled_time, datetime):
            return None
        scheduled_utc = _as_utc(scheduled_time)

        # Done once it has run at or after its time. A "Run now" before then does
        # not use it up, and moving it to a later time makes it due again.
        if isinstance(last_run_at, datetime) and _as_utc(last_run_at) >= scheduled_utc:
            return None

        # Even if in the past, to run as soon as possible.
        return scheduled_utc

    # Handle recurring scheduling
    cron_expression = str(automation.get("cron_expression") or "").strip()
    if cron_expression:
        try:
            iterator = croniter(for_croniter(cron_expression), reference_time)
            next_time = iterator.get_next(datetime)
            return next_time.astimezone(timezone.utc)
        except (CroniterBadDateError, ValueError, KeyError) as exc:
            logger.warning(
                "Invalid cron expression on automation",
                automation_id=automation.get("id"),
                cron=cron_expression,
                error=str(exc),
            )
    cadence = str(automation.get("cadence") or "").strip().lower()
    if cadence == "hourly":
        return reference_time + timedelta(hours=1)
    if cadence == "daily":
        return reference_time + timedelta(days=1)
    if cadence == "weekly":
        return reference_time + timedelta(weeks=1)
    if cadence == "monthly":
        return reference_time + timedelta(days=30)
    return None


def _schedule_unchanged(
    previous: Mapping[str, Any], current: Mapping[str, Any]
) -> bool:
    """Whether an edit left a working schedule as it was."""

    if not isinstance(current.get("next_run_at"), datetime):
        return False
    if any(
        str(record.get("status") or "").strip().lower() != "active"
        for record in (previous, current)
    ):
        return False
    return all(
        (previous.get(name) or None) == (current.get(name) or None)
        for name in _SCHEDULE_FIELDS
    )


async def refresh_schedule(
    automation_id: int, *, previous: Mapping[str, Any] | None = None
) -> dict[str, Any] | None:
    """Set when an automation next runs.

    Pass the record from before an edit as ``previous`` so that changing, say,
    only its name neither postpones nor skips its next run.
    """

    if not db.is_connected():
        logger.info(
            "Skipping automation schedule refresh because the database is not connected",
            automation_id=automation_id,
        )
        return None

    try:
        automation = await automation_repo.get_automation(automation_id)
    except RuntimeError as exc:
        logger.warning(
            "Failed to load automation for schedule refresh",
            automation_id=automation_id,
            error=str(exc),
        )
        return None
    if not automation:
        return None
    if previous is not None and _schedule_unchanged(previous, automation):
        return automation
    next_run = calculate_next_run(automation)
    await automation_repo.set_next_run(automation_id, next_run)
    automation["next_run_at"] = next_run
    return automation


async def refresh_all_schedules() -> None:
    """Fill in missing next run times at startup.

    Times already set are kept: a run that came due while MyPortal was down
    happens as soon as it is back, and a daily or weekly automation keeps its
    place instead of starting its wait again.
    """

    if not db.is_connected():
        logger.info(
            "Skipping automation schedule refresh because the database is not connected"
        )
        return

    try:
        automations = await automation_repo.list_automations(
            status="active", limit=1000
        )
    except RuntimeError as exc:
        logger.warning(
            "Failed to load automations for schedule refresh", error=str(exc)
        )
        return
    now = datetime.now(timezone.utc)
    for automation in automations:
        next_run = calculate_next_run(automation, reference=now)
        current = automation.get("next_run_at")
        if next_run is not None and current is not None:
            continue
        if next_run is None and current is None:
            continue
        await automation_repo.set_next_run(int(automation["id"]), next_run)


async def _invoke_automation_actions_for_context(
    automation: Mapping[str, Any],
    *,
    context: Mapping[str, Any] | None,
) -> tuple[Any, str | None]:
    """Invoke configured module action(s) without recording an automation run."""

    run_token = _audit_run_id.set(uuid.uuid4().hex[:16])
    try:
        return await _invoke_automation_actions_for_context_inner(
            automation, context=context
        )
    finally:
        _audit_run_id.reset(run_token)


async def _invoke_automation_actions_for_context_inner(
    automation: Mapping[str, Any],
    *,
    context: Mapping[str, Any] | None,
) -> tuple[Any, str | None]:

    payload = automation.get("action_payload")
    actions = (
        _normalise_actions(payload.get("actions"))
        if isinstance(payload, Mapping)
        else []
    )
    if actions:
        results: list[dict[str, Any]] = []
        first_error: str | None = None
        flow = _StepFlow(context)
        for action in actions:
            module_slug = action["module"]
            skip_reason = flow.skip_reason(action)
            if skip_reason:
                results.append(
                    await _record_skipped_step(
                        automation, action, flow, skip_reason, context
                    )
                )
                continue
            payload_source = action.get("payload")
            module_payload = (
                dict(payload_source) if isinstance(payload_source, Mapping) else {}
            )
            module_payload = await _render_action_payload(
                module_slug, module_payload, flow.context
            )
            if context:
                module_payload.setdefault("context", flow.context)
            try:
                action_result = await module_dispatch.trigger_module(
                    module_slug,
                    module_payload,
                    background=False,
                )
            except Exception as exc:  # pragma: no cover - network/runtime guard
                exc_message = str(exc)
                if not first_error:
                    first_error = exc_message
                failure_entry = _action_failure_entry(
                    module_slug, exc_message, module_payload
                )
                flow.record(action, "failed", None, exc_message)
                results.append(failure_entry)
                await _record_action_history(
                    automation,
                    action_name=action.get("note") or module_slug,
                    action_module=module_slug,
                    status="failed",
                    result=failure_entry,
                    error_message=exc_message,
                    context=context,
                )
                continue

            action_status_raw = (
                action_result.get("status")
                if isinstance(action_result, Mapping)
                else None
            )
            action_error = None
            action_reason = None
            if isinstance(action_result, Mapping):
                action_status_raw = action_result.get("status") or action_result.get(
                    "event_status"
                )
                action_error = (
                    action_result.get("error")
                    or action_result.get("last_error")
                    or None
                )
                action_reason = action_result.get("reason")
            action_status = str(action_status_raw or "").strip().lower() or "unknown"
            result_entry: dict[str, Any] = {
                "module": module_slug,
                "status": action_status,
                "result": action_result,
            }
            if action_error:
                result_entry["error"] = action_error
            if action_reason:
                result_entry["reason"] = action_reason
            results.append(result_entry)
            history_status = (
                "failed"
                if action_status in {"failed", "error"}
                or (action_status == "unknown" and action_error)
                else "skipped" if action_status == "skipped"
                else "succeeded"
            )
            flow.record(
                action,
                history_status,
                action_result,
                str(action_error) if action_error else None,
            )
            await _record_action_history(
                automation,
                action_name=action.get("note") or module_slug,
                action_module=module_slug,
                status=history_status,
                result=result_entry,
                error_message=str(action_error) if action_error else None,
                context=context,
            )
            if action_status in {"failed", "error"} or (
                action_status == "unknown" and action_error
            ):
                if not first_error:
                    first_error = str(action_error or "Module action failed")
        return results, first_error

    if not isinstance(payload, Mapping):
        payload = {}
    module_slug = automation.get("action_module")
    if module_slug:
        module_payload = await _render_action_payload(
            str(module_slug), payload, context
        )
        if context:
            module_payload.setdefault("context", context)
        try:
            result = await module_dispatch.trigger_module(
                str(module_slug), module_payload, background=False
            )
        except Exception as exc:
            await _record_legacy_action_exception(
                automation, str(module_slug), exc, context, module_payload
            )
            raise
        history_error = None
        history_status = "succeeded"
        if isinstance(result, Mapping):
            result_status = (
                str(result.get("status") or result.get("event_status") or "")
                .strip()
                .lower()
            )
            result_error = result.get("error") or result.get("last_error") or None
            if result_status == "skipped":
                history_status = "skipped"
            if result_status in {"failed", "error"} or result_error:
                history_status = "failed"
                history_error = str(result_error or "Module action failed")
                await _record_action_history(
                    automation,
                    action_name=str(module_slug),
                    action_module=str(module_slug),
                    status=history_status,
                    result=result,
                    error_message=history_error,
                    context=context,
                )
                return result, history_error
        await _record_action_history(
            automation,
            action_name=str(module_slug),
            action_module=str(module_slug),
            status=history_status,
            result=result,
            error_message=history_error,
            context=context,
        )
        return result, None
    return {"status": "skipped", "reason": "No action module configured"}, None


async def _list_ticket_automation_scan_candidates(
    *,
    limit: int,
    exhaustive: bool = False,
) -> list[dict[str, Any]]:
    """Load ordered ticket candidates for scheduled automation evaluation.

    Preview endpoints preserve their caller-provided scan cap so the UI remains
    responsive. Real scheduled runs page through a much larger bounded window so
    stale tickets are not skipped merely because they sit beyond the first
    repository batch.
    """

    if not exhaustive:
        scan_limit = max(1, min(int(limit or 1000), 5000))
        return await tickets_repo.list_tickets_for_automation_scan(limit=scan_limit)

    max_candidates = max(1, int(limit or SCHEDULED_TICKET_SCAN_MAX_CANDIDATES))
    batch_size = max(1, min(SCHEDULED_TICKET_SCAN_BATCH_SIZE, 5000, max_candidates))
    candidates: list[dict[str, Any]] = []
    offset = 0
    while len(candidates) < max_candidates:
        remaining = max_candidates - len(candidates)
        batch = await tickets_repo.list_tickets_for_automation_scan(
            limit=min(batch_size, remaining),
            offset=offset,
        )
        if not batch:
            break
        candidates.extend(batch)
        if len(batch) < min(batch_size, remaining):
            break
        offset += len(batch)
    return candidates


async def _scan_tickets_for_automation(
    automation: Mapping[str, Any],
    *,
    limit: int = 1000,
    preview: bool = True,
) -> dict[str, Any]:
    """Scan recent tickets against an automation's filter JSON without actions."""

    now = datetime.now(timezone.utc)
    raw_filters = automation.get("trigger_filters")
    filters = raw_filters if isinstance(raw_filters, Mapping) else None
    scan_limit = max(1, min(int(limit or 1000), 5000))
    scanned = await _list_ticket_automation_scan_candidates(limit=scan_limit)
    matches: list[dict[str, Any]] = []

    for ticket in scanned:
        ticket_context = _attach_ticket_age_context(ticket, now=now)
        if _filters_match_stored_fields(filters, {"ticket": ticket_context}) is False:
            continue
        try:
            enriched_ticket = await tickets_service._enrich_ticket_context(
                ticket_context
            )
        except Exception:  # pragma: no cover - defensive fallback
            enriched_ticket = ticket_context
        context = {
            "ticket": _attach_ticket_age_context(enriched_ticket, now=now),
            "ticket_update": {
                "actor_type": "automation",
                "actor_label": "Automation",
                "actor_user": None,
                "simulated_event": automation.get("trigger_event"),
            },
            "schedule": {
                "automation_id": automation.get("id"),
                "automation_name": automation.get("name"),
                "checked_at": now.isoformat(),
                "preview": preview,
            },
        }
        if _references_business_hours(automation):
            context = await _attach_business_hours_context(context)
        if not _filters_match(filters, context):
            continue
        match = dict(enriched_ticket)
        match["last_reply_at"] = ticket_context.get("last_reply_at")
        match["last_activity_at"] = ticket_context.get("last_activity_at")
        match["age_days"] = ticket_context.get("age_days")
        match["last_activity_age_days"] = ticket_context.get("last_activity_age_days")
        match["automation_context"] = context
        matches.append(match)

    return {
        "automation_id": automation.get("id"),
        "automation_name": automation.get("name"),
        "mode": (
            "event_ticket_simulation"
            if str(automation.get("kind") or "").strip().lower() == "event"
            else "scheduled_ticket_preview"
        ),
        "checked_at": now,
        "scan_limit": scan_limit,
        "scanned": len(scanned),
        "matched": len(matches),
        "tickets": matches,
    }


async def _build_ticket_test_context(
    automation: Mapping[str, Any],
    ticket: Mapping[str, Any],
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    checked_at = now or datetime.now(timezone.utc)
    ticket_context = _attach_ticket_age_context(ticket, now=checked_at)
    try:
        enriched_ticket = await tickets_service._enrich_ticket_context(ticket_context)
    except Exception:  # pragma: no cover - defensive fallback for test action
        enriched_ticket = ticket_context
    context = {
        "ticket": _attach_ticket_age_context(enriched_ticket, now=checked_at),
        "ticket_update": {
            "actor_type": "automation_test",
            "actor_label": "Automation test",
            "actor_user": None,
            "simulated_event": automation.get("trigger_event"),
        },
        "schedule": {
            "automation_id": automation.get("id"),
            "automation_name": automation.get("name"),
            "checked_at": checked_at.isoformat(),
            "test": True,
        },
    }
    if _references_business_hours(automation):
        return dict(await _attach_business_hours_context(context) or context)
    return context


async def test_ticket_automation_by_id(
    automation_id: int,
    *,
    ticket_number: str,
    apply: bool = False,
) -> dict[str, Any]:
    """Evaluate one ticket against an automation and optionally run matching actions."""

    automation = await automation_repo.get_automation(automation_id)
    if not automation:
        raise ValueError(f"Automation {automation_id} not found")
    kind = str(automation.get("kind") or "").strip().lower()
    if kind not in {"scheduled", "event"}:
        raise ValueError("Only scheduled and event automations can be tested")
    ticket = await tickets_repo.get_ticket_by_number_or_id(ticket_number)
    if not ticket:
        raise ValueError(f"Ticket {ticket_number} not found")
    context = await _build_ticket_test_context(automation, ticket)
    filters = automation.get("trigger_filters")
    filters_mapping = filters if isinstance(filters, Mapping) else None
    applies = _filters_match(filters_mapping, context)
    result: dict[str, Any] = {
        "automation_id": automation_id,
        "automation_name": automation.get("name"),
        "kind": kind,
        "ticket": {
            "id": ticket.get("id"),
            "ticket_number": ticket.get("ticket_number"),
            "subject": ticket.get("subject"),
            "status": ticket.get("status"),
        },
        "applies": applies,
        "applied": False,
    }
    if not applies:
        result["reason"] = "Automation filters did not match the ticket."
        return result
    if apply:
        await tickets_service._remove_assigned_user_from_watchers(ticket)
        action_result, action_error = await _invoke_automation_actions_for_context(
            automation,
            context=context,
        )
        result.update(
            {
                "applied": True,
                "status": "failed" if action_error else "succeeded",
                "result": action_result,
            }
        )
        if action_error:
            result["error"] = action_error
    return result


async def preview_scheduled_ticket_automation(
    automation: Mapping[str, Any],
    *,
    limit: int = 1000,
) -> dict[str, Any]:
    """Return tickets that would be actioned by a scheduled ticket automation."""

    if str(automation.get("kind") or "").strip().lower() != "scheduled":
        raise ValueError("Only scheduled automations can be previewed")
    return await _scan_tickets_for_automation(automation, limit=limit, preview=True)


async def simulate_event_ticket_automation(
    automation: Mapping[str, Any],
    *,
    limit: int = 1000,
) -> dict[str, Any]:
    """Return tickets an event automation would affect when simulated."""

    if str(automation.get("kind") or "").strip().lower() != "event":
        raise ValueError("Only event automations can be simulated")
    event_name = str(automation.get("trigger_event") or "").strip()
    if (
        event_name
        and not event_name.startswith("tickets.")
        and not event_name.startswith("ticket.")
    ):
        raise ValueError(
            "Only ticket event automations can be simulated against tickets"
        )
    return await _scan_tickets_for_automation(automation, limit=limit, preview=True)


async def preview_scheduled_ticket_automation_by_id(
    automation_id: int, *, limit: int = 1000
) -> dict[str, Any]:
    automation = await automation_repo.get_automation(automation_id)
    if not automation:
        raise ValueError(f"Automation {automation_id} not found")
    return await preview_scheduled_ticket_automation(automation, limit=limit)


async def simulate_event_ticket_automation_by_id(
    automation_id: int, *, limit: int = 1000
) -> dict[str, Any]:
    automation = await automation_repo.get_automation(automation_id)
    if not automation:
        raise ValueError(f"Automation {automation_id} not found")
    return await simulate_event_ticket_automation(automation, limit=limit)


async def process_event_ticket_simulation_by_id(
    automation_id: int,
    *,
    ticket_ids: Sequence[int] | None = None,
    limit: int = 1000,
) -> dict[str, Any]:
    automation = await automation_repo.get_automation(automation_id)
    if not automation:
        raise ValueError(f"Automation {automation_id} not found")
    simulation = await simulate_event_ticket_automation(automation, limit=limit)
    requested_ids: set[int] = set()
    for ticket_id in ticket_ids or []:
        try:
            clean_id = int(ticket_id)
        except (TypeError, ValueError):
            continue
        if clean_id > 0:
            requested_ids.add(clean_id)
    matched_tickets = (
        simulation.get("tickets") if isinstance(simulation, Mapping) else []
    )
    if requested_ids:
        matched_tickets = [
            ticket
            for ticket in matched_tickets
            if int(ticket.get("id") or 0) in requested_ids
        ]

    succeeded = 0
    failed = 0
    results: list[dict[str, Any]] = []
    for ticket in matched_tickets if isinstance(matched_tickets, list) else []:
        context = (
            ticket.get("automation_context") if isinstance(ticket, Mapping) else None
        )
        action_result, action_error = await _invoke_automation_actions_for_context(
            automation, context=context
        )
        result_entry: dict[str, Any] = {
            "ticket_id": ticket.get("id"),
            "status": "failed" if action_error else "succeeded",
            "result": action_result,
        }
        if action_error:
            failed += 1
            result_entry["error"] = action_error
        else:
            succeeded += 1
        results.append(result_entry)

    return {
        "mode": "event_ticket_simulation_process",
        "scanned": simulation.get("scanned", 0),
        "matched": len(matched_tickets) if isinstance(matched_tickets, list) else 0,
        "succeeded": succeeded,
        "failed": failed,
        "skipped": max(
            0,
            int(simulation.get("matched", 0))
            - (len(matched_tickets) if isinstance(matched_tickets, list) else 0),
        ),
        "results": results,
    }


async def _execute_scheduled_ticket_automation(
    automation: Mapping[str, Any],
) -> dict[str, Any]:
    """Run a scheduled automation once for each ticket matching its filters."""

    now = datetime.now(timezone.utc)
    raw_filters = automation.get("trigger_filters")
    filters = raw_filters if isinstance(raw_filters, Mapping) else None
    scanned = await _list_ticket_automation_scan_candidates(
        limit=SCHEDULED_TICKET_SCAN_MAX_CANDIDATES,
        exhaustive=True,
    )
    matched = 0
    succeeded = 0
    failed = 0
    skipped = 0
    results: list[dict[str, Any]] = []

    for ticket in scanned:
        ticket_context = _attach_ticket_age_context(ticket, now=now)
        if _filters_match_stored_fields(filters, {"ticket": ticket_context}) is False:
            continue
        await tickets_service._remove_assigned_user_from_watchers(ticket)
        try:
            enriched_ticket = await tickets_service._enrich_ticket_context(
                ticket_context
            )
        except Exception:  # pragma: no cover - defensive fallback
            enriched_ticket = ticket_context
        context = {
            "ticket": _attach_ticket_age_context(enriched_ticket, now=now),
            "ticket_update": {
                "actor_type": "automation",
                "actor_label": "Automation",
                "actor_user": None,
            },
            "schedule": {
                "automation_id": automation.get("id"),
                "automation_name": automation.get("name"),
                "checked_at": now.isoformat(),
            },
        }
        if _references_business_hours(automation):
            context = await _attach_business_hours_context(context)
        if not _filters_match(filters, context):
            continue
        matched += 1
        gated = await _apply_business_hours_gate(
            automation, context, event_name=None, allow_pause=False
        )
        if gated is not None:
            skipped += 1
            results.append({"ticket_id": ticket.get("id"), **gated})
            continue
        action_result, action_error = await _invoke_automation_actions_for_context(
            automation,
            context=context,
        )
        ticket_result: dict[str, Any] = {
            "ticket_id": ticket.get("id"),
            "status": "failed" if action_error else "succeeded",
            "result": action_result,
        }
        if action_error:
            failed += 1
            ticket_result["error"] = action_error
        else:
            succeeded += 1
        results.append(ticket_result)

    if matched == 0:
        skipped = len(scanned)
    return {
        "mode": "scheduled_ticket_scan",
        "scanned": len(scanned),
        "matched": matched,
        "succeeded": succeeded,
        "failed": failed,
        "skipped": skipped,
        "results": results,
    }


@asynccontextmanager
async def _event_run_lock() -> AsyncIterator[bool]:
    yield True


async def _execute_automation(
    automation: Mapping[str, Any],
    *,
    context: Mapping[str, Any] | None = None,
    due: bool = False,
) -> dict[str, Any]:
    """Run an automation now.

    ``due`` marks a run started because its scheduled time came round, which is
    dropped if another run has dealt with that time already.
    """

    run = _RunInProgress(
        automation=automation,
        context=context,
        task=asyncio.current_task(),
        started_at=datetime.now(timezone.utc),
    )
    _RUNS_IN_PROGRESS.add(run)
    run_token = _audit_run_id.set(uuid.uuid4().hex[:16])
    chain_token = _automation_chain.set(
        (*_automation_chain.get(), int(automation.get("id")))
    )
    interrupted = False
    try:
        return await _execute_automation_inner(automation, context=context, due=due)
    except asyncio.CancelledError:
        interrupted = _stopping
        raise
    finally:
        # An interrupted run stays listed for stop_running_automations to record.
        if not interrupted:
            _RUNS_IN_PROGRESS.discard(run)
        _automation_chain.reset(chain_token)
        _audit_run_id.reset(run_token)


async def _execute_automation_inner(
    automation: Mapping[str, Any],
    *,
    context: Mapping[str, Any] | None = None,
    due: bool = False,
) -> dict[str, Any]:
    automation_id = int(automation.get("id"))

    # Scheduled runs are picked up by every worker, so a distributed lock keeps
    # one worker per due run. Event runs carry their own context and are
    # dispatched once per event, so locking them would silently drop a second
    # event (e.g. a second ticket created while a slow action is still running).
    lock = (
        db.acquire_lock(f"automation_exec_{automation_id}", timeout=1)
        if context is None
        else _event_run_lock()
    )

    async with lock as lock_acquired:
        if not lock_acquired:
            # Another worker is already executing this automation, skip silently
            logger.info(
                "Automation already running on another worker, skipping",
                automation_id=automation_id,
            )
            return {
                "status": "skipped",
                "reason": ALREADY_RUNNING_REASON,
                "automation_id": automation_id,
            }

        if due:
            # "Run now" or another worker may have finished this run between it
            # being listed as due and the lock being free.
            current = await automation_repo.get_automation(automation_id)
            if (
                not current
                or str(current.get("status") or "").strip().lower() != "active"
                or current.get("next_run_at") != automation.get("next_run_at")
            ):
                return {
                    "status": "skipped",
                    "reason": "No longer due",
                    "automation_id": automation_id,
                }
            automation = current

        await automation_repo.mark_started(automation_id)
        started_at = datetime.now(timezone.utc)
        status = "succeeded"
        result_payload: Any = None
        error_message: str | None = None
        payload = automation.get("action_payload")
        actions = (
            _normalise_actions(payload.get("actions"))
            if isinstance(payload, Mapping)
            else []
        )
        try:
            gated = (
                await _apply_business_hours_gate(
                    automation, None, event_name=None, allow_pause=False
                )
                if context is None
                and not _is_ticket_scoped_scheduled_automation(automation)
                else None
            )
            if gated is not None:
                status = "skipped"
                result_payload = gated
                error_message = "Outside business hours"
            elif context is None and _is_ticket_scoped_scheduled_automation(automation):
                result_payload = await _execute_scheduled_ticket_automation(automation)
                failed_count = (
                    int(result_payload.get("failed", 0))
                    if isinstance(result_payload, Mapping)
                    else 0
                )
                if failed_count > 0:
                    status = "failed"
                    error_message = f"{failed_count} scheduled ticket action(s) failed"
            elif actions:
                results: list[dict[str, Any]] = []
                flow = _StepFlow(context)
                for action in actions:
                    module_slug = action["module"]
                    skip_reason = flow.skip_reason(action)
                    if skip_reason:
                        results.append(
                            await _record_skipped_step(
                                automation, action, flow, skip_reason, context
                            )
                        )
                        continue
                    payload_source = action.get("payload")
                    module_payload = (
                        dict(payload_source)
                        if isinstance(payload_source, Mapping)
                        else {}
                    )
                    module_payload = await _render_action_payload(
                        module_slug, module_payload, flow.context
                    )
                    if context:
                        module_payload.setdefault("context", flow.context)
                    try:
                        action_result = await module_dispatch.trigger_module(
                            module_slug,
                            module_payload,
                            background=False,
                        )
                    except Exception as exc:  # pragma: no cover - network/runtime guard
                        exc_message = str(exc)
                        status = "failed"
                        if not error_message:
                            error_message = exc_message
                        failure_entry = _action_failure_entry(
                            module_slug, exc_message, module_payload
                        )
                        flow.record(action, "failed", None, exc_message)
                        results.append(failure_entry)
                        await _record_action_history(
                            automation,
                            action_name=action.get("note") or module_slug,
                            action_module=module_slug,
                            status="failed",
                            result=failure_entry,
                            error_message=exc_message,
                            context=context,
                        )
                        logger.error(
                            "Automation action failed",
                            automation_id=automation_id,
                            module=module_slug,
                            error=exc_message,
                        )
                        continue

                    if isinstance(action_result, Mapping):
                        action_status_raw = action_result.get(
                            "status"
                        ) or action_result.get("event_status")
                        action_error = (
                            action_result.get("error")
                            or action_result.get("last_error")
                            or None
                        )
                        action_reason = action_result.get("reason")
                    else:
                        action_status_raw = None
                        action_error = None
                        action_reason = None

                    action_status = (
                        str(action_status_raw or "").strip().lower() or "unknown"
                    )

                    result_entry: dict[str, Any] = {
                        "module": module_slug,
                        "status": action_status,
                        "result": action_result,
                    }
                    if action_error:
                        result_entry["error"] = action_error
                    if action_reason:
                        result_entry["reason"] = action_reason
                    results.append(result_entry)
                    history_status = (
                        "failed"
                        if action_status in {"failed", "error"}
                        or (action_status == "unknown" and action_error)
                        else "skipped" if action_status == "skipped"
                        else "succeeded"
                    )
                    flow.record(
                        action,
                        history_status,
                        action_result,
                        str(action_error) if action_error else None,
                    )
                    await _record_action_history(
                        automation,
                        action_name=action.get("note") or module_slug,
                        action_module=module_slug,
                        status=history_status,
                        result=result_entry,
                        error_message=str(action_error) if action_error else None,
                        context=context,
                    )

                    if action_status in {"failed", "error"} or (
                        action_status == "unknown" and action_error
                    ):
                        status = "failed"
                        if not error_message:
                            error_message = str(action_error or "Module action failed")
                if status == "failed" and not error_message:
                    error_message = "One or more trigger actions failed"
                result_payload = results
            else:
                if not isinstance(payload, Mapping):
                    payload = {}
                module_slug = automation.get("action_module")
                if module_slug:
                    module_payload = await _render_action_payload(
                        str(module_slug), payload, context
                    )
                    if context:
                        module_payload.setdefault("context", context)
                    try:
                        result_payload = await module_dispatch.trigger_module(
                            str(module_slug), module_payload, background=False
                        )
                    except Exception as exc:
                        await _record_legacy_action_exception(
                            automation, str(module_slug), exc, context, module_payload
                        )
                        raise
                    action_status = "succeeded"
                    action_error = None
                    if isinstance(result_payload, Mapping):
                        raw_status = (
                            str(
                                result_payload.get("status")
                                or result_payload.get("event_status")
                                or ""
                            )
                            .strip()
                            .lower()
                        )
                        action_error = (
                            result_payload.get("error")
                            or result_payload.get("last_error")
                            or None
                        )
                        if raw_status in {"failed", "error"} or action_error:
                            action_status = "failed"
                            status = "failed"
                            error_message = str(action_error or "Module action failed")
                        elif raw_status == "skipped":
                            action_status = "skipped"
                            status = "skipped"
                            error_message = str(result_payload.get("reason") or "Action skipped")
                    await _record_action_history(
                        automation,
                        action_name=str(module_slug),
                        action_module=str(module_slug),
                        status=action_status,
                        result=result_payload,
                        error_message=str(action_error) if action_error else None,
                        context=context,
                    )
                else:
                    result_payload = {
                        "status": "skipped",
                        "reason": "No action module configured",
                    }
        except Exception as exc:  # pragma: no cover - network/runtime guard
            status = "failed"
            error_message = str(exc)
            logger.error(
                "Automation execution failed",
                automation_id=automation_id,
                error=str(exc),
            )
        finished_at = datetime.now(timezone.utc)
        duration_ms = int((finished_at - started_at).total_seconds() * 1000)
        await automation_repo.record_run(
            automation_id=automation_id,
            status=status,
            started_at=started_at,
            finished_at=finished_at,
            duration_ms=duration_ms,
            result_payload=result_payload,
            error_message=error_message,
        )
        if status == "failed":
            await automation_repo.set_last_error(automation_id, error_message)
        else:
            await automation_repo.set_last_error(automation_id, None)
        next_reference = (
            finished_at if status == "succeeded" else datetime.now(timezone.utc)
        )
        next_run = _next_run_after(automation, started_at, next_reference, due=due)
        await automation_repo.set_next_run(automation_id, next_run)
        return {
            "status": status,
            "result": result_payload,
            "error": error_message,
            "started_at": started_at,
            "finished_at": finished_at,
            "next_run_at": next_run,
        }


def _next_run_after(
    automation: Mapping[str, Any],
    started_at: datetime,
    reference: datetime,
    *,
    due: bool,
) -> datetime | None:
    if due and automation.get("run_once"):
        return None
    planned = automation.get("next_run_at")
    if not due and isinstance(planned, datetime) and _as_utc(planned) > reference:
        # "Run now" is an extra run: the planned one still goes ahead.
        return _as_utc(planned)
    # ``automation`` was read before this run, so its own last_run_at is out of date.
    return calculate_next_run(
        {**automation, "last_run_at": started_at}, reference=reference
    )


@asynccontextmanager
async def _deferred_run_in_progress(run_id: int) -> AsyncIterator[None]:
    """Keep showing that a paused run is being worked on, however long it takes."""

    async def _beat() -> None:
        while True:
            await asyncio.sleep(_DEFERRED_RUN_HEARTBEAT_SECONDS)
            try:
                await business_hours_repo.touch_deferred_run(run_id)
            except Exception as exc:  # pragma: no cover - the next beat tries again
                logger.warning(
                    "Failed to update deferred automation run",
                    run_id=run_id,
                    error=str(exc),
                )

    _DEFERRED_RUNS_IN_PROGRESS.add(run_id)
    beat = asyncio.create_task(_beat())
    interrupted = False
    try:
        yield
    except asyncio.CancelledError:
        interrupted = _stopping
        raise
    finally:
        beat.cancel()
        if not interrupted:
            _DEFERRED_RUNS_IN_PROGRESS.discard(run_id)


async def _close_interrupted_deferred_runs(now: datetime) -> None:
    """Close paused runs that a crash cut off.

    They are not repeated: some of their actions may have happened already.
    """

    for run in await business_hours_repo.list_stale_deferred_runs(
        now - _DEFERRED_RUN_STALE_AFTER
    ):
        run_id = int(run["id"])
        if run_id in _DEFERRED_RUNS_IN_PROGRESS:
            continue
        await business_hours_repo.finish_deferred_run(
            run_id, status="failed", error_message=_INTERRUPTED_MESSAGE
        )
        automation = await automation_repo.get_automation(int(run["automation_id"]))
        if automation:
            context = run.get("context")
            await _record_interrupted_run(
                automation,
                context if isinstance(context, Mapping) else {},
                started_at=run.get("heartbeat_at") or now,
            )


async def _record_interrupted_run(
    automation: Mapping[str, Any],
    context: Mapping[str, Any] | None,
    *,
    started_at: datetime,
) -> None:
    automation_id = int(automation["id"])
    finished_at = datetime.now(timezone.utc)
    await automation_repo.record_run(
        automation_id=automation_id,
        status="failed",
        started_at=started_at,
        finished_at=finished_at,
        duration_ms=max(0, int((finished_at - started_at).total_seconds() * 1000)),
        result_payload=None,
        error_message=_INTERRUPTED_MESSAGE,
    )
    await automation_repo.set_last_error(automation_id, _INTERRUPTED_MESSAGE)
    await _record_action_history(
        automation,
        action_name="Stopped by a restart",
        action_module=None,
        status="failed",
        result=None,
        error_message=_INTERRUPTED_MESSAGE,
        context=context,
    )


def accept_automation_runs() -> None:
    """Allow due and paused automations to start again after a stop."""

    global _stopping
    _stopping = False


async def stop_running_automations(grace_seconds: float = _STOP_GRACE_SECONDS) -> None:
    """Finish or safely put down this process's automations before it stops.

    Running automations get a short time to finish. After that they are stopped
    and recorded as failed, and event automations that had not started are saved
    for the next start to run.
    """

    global _stopping
    _stopping = True
    loop = asyncio.get_running_loop()
    deadline = loop.time() + grace_seconds
    this_task = asyncio.current_task()

    def _tasks() -> set[asyncio.Task[Any]]:
        running = {run.task for run in _RUNS_IN_PROGRESS if run.task is not None}
        return {
            task
            for task in running | _BACKGROUND_TASKS
            if task is not this_task and not task.done()
        }

    while (tasks := _tasks()) and (remaining := deadline - loop.time()) > 0:
        await asyncio.wait(
            tasks, timeout=remaining, return_when=asyncio.FIRST_COMPLETED
        )
    # Cancelling can start no new work, but a run may have raised another event.
    while tasks := _tasks():
        for task in tasks:
            task.cancel()
        await asyncio.wait(tasks, timeout=5)
        if tasks & _tasks():  # pragma: no cover - a task that ignores cancellation
            break

    for run in list(_RUNS_IN_PROGRESS):
        _RUNS_IN_PROGRESS.discard(run)
        try:
            await _record_interrupted_run(
                run.automation, run.context, started_at=run.started_at
            )
            if run.context is None:
                await automation_repo.set_next_run(
                    int(run.automation["id"]),
                    _next_run_after(
                        run.automation,
                        run.started_at,
                        datetime.now(timezone.utc),
                        due=False,
                    ),
                )
        except Exception as exc:
            logger.error(
                "Failed to record an interrupted automation",
                automation_id=run.automation.get("id"),
                error=str(exc),
            )
    for run_id in list(_DEFERRED_RUNS_IN_PROGRESS):
        _DEFERRED_RUNS_IN_PROGRESS.discard(run_id)
        try:
            await business_hours_repo.finish_deferred_run(
                run_id, status="failed", error_message=_INTERRUPTED_MESSAGE
            )
        except Exception as exc:
            logger.error(
                "Failed to close an interrupted deferred run",
                run_id=run_id,
                error=str(exc),
            )
    for batch in list(_EVENT_BATCHES):
        _EVENT_BATCHES.discard(batch)
        for automation in batch.waiting:
            await _save_unstarted_run(automation, batch)


def _context_to_save(
    context: Mapping[str, Any] | None, chain: Sequence[int]
) -> Mapping[str, Any] | None:
    """Keep the loop guard with a run that starts later."""

    return {**(context or {}), _SAVED_CHAIN_KEY: list(chain)} if chain else context


async def _save_unstarted_run(
    automation: Mapping[str, Any], batch: _EventBatch
) -> None:
    company_id = None
    ticket = batch.context.get("ticket") if isinstance(batch.context, Mapping) else None
    if isinstance(ticket, Mapping):
        company_id = ticket.get("company_id")
    try:
        await business_hours_repo.create_deferred_run(
            automation_id=int(automation["id"]),
            event_name=batch.event_key,
            company_id=int(company_id) if company_id else None,
            ticket_id=business_hours_service.ticket_id_from_context(batch.context),
            context=_context_to_save(batch.context, batch.chain),
            run_after=datetime.now(timezone.utc),
        )
    except Exception as exc:
        logger.error(
            "Failed to save an automation for after the restart",
            automation_id=automation.get("id"),
            event_name=batch.event_key,
            error=str(exc),
        )


async def process_deferred_runs(limit: int = 50) -> int:
    """Run event automations that were paused, by business hours or a restart."""

    now = datetime.now(timezone.utc)
    try:
        await _close_interrupted_deferred_runs(now)
    except Exception as exc:
        logger.warning("Failed to close interrupted automation runs", error=str(exc))
    try:
        due_runs = await business_hours_repo.list_due_deferred_runs(now, limit=limit)
    except Exception as exc:
        logger.warning("Failed to load deferred automation runs", error=str(exc))
        return 0
    processed = 0
    for run in due_runs:
        if _stopping:
            break
        run_id = int(run["id"])
        if not await business_hours_repo.claim_deferred_run(run_id):
            continue
        automation = await automation_repo.get_automation(int(run["automation_id"]))
        if not automation or str(automation.get("status") or "") != "active":
            await business_hours_repo.finish_deferred_run(
                run_id, status="cancelled", error_message="Automation is inactive or deleted"
            )
            continue
        raw_context = run.get("context")
        context = dict(raw_context) if isinstance(raw_context, Mapping) else None
        chain = context.pop(_SAVED_CHAIN_KEY, ()) if context else ()
        gate = await business_hours_service.automation_gate(automation, context, at=now)
        if gate is not None:
            run_after = gate.get("run_after")
            if gate.get("action") == "pause" and isinstance(run_after, datetime):
                # Hours changed since the run was deferred; wait for the new opening.
                await business_hours_repo.reschedule_deferred_run(run_id, run_after)
            else:
                await business_hours_repo.finish_deferred_run(
                    run_id, status="skipped", error_message="Outside business hours"
                )
            continue
        if isinstance(context, Mapping) and "business_hours" in context:
            context = dict(context)
            context.pop("business_hours", None)
            context = await _attach_business_hours_context(context)
        try:
            with automation_dispatch.continue_chain(chain):
                async with _deferred_run_in_progress(run_id):
                    result = await _execute_automation(automation, context=context or {})
        except Exception as exc:  # pragma: no cover - defensive guard
            await business_hours_repo.finish_deferred_run(
                run_id, status="failed", error_message=str(exc)
            )
            continue
        if result.get("reason") == ALREADY_RUNNING_REASON:
            await business_hours_repo.reschedule_deferred_run(
                run_id, now + timedelta(minutes=1)
            )
            continue
        failed = result.get("status") == "failed"
        await business_hours_repo.finish_deferred_run(
            run_id,
            status="failed" if failed else "completed",
            error_message=str(result.get("error")) if failed and result.get("error") else None,
        )
        processed += 1
    return processed


async def process_due_automations(limit: int = 20) -> None:
    # Each part, and each automation, fails on its own: one that keeps failing
    # must not stop the others from running.
    try:
        sla_service = import_module("app.services.slas")
        await sla_service.emit_due_events()
    except Exception as exc:
        logger.error("Failed to check SLA timers", error=str(exc))
    try:
        await process_deferred_runs()
    except Exception as exc:
        logger.error("Failed to process deferred automation runs", error=str(exc))
    due = await automation_repo.list_due_automations(limit=limit)
    for automation in due:
        if _stopping:
            break
        try:
            await _execute_automation(automation, due=True)
        except Exception as exc:
            logger.error(
                "Scheduled automation failed to run",
                automation_id=automation.get("id"),
                error=str(exc),
            )


async def execute_now(automation_id: int) -> dict[str, Any]:
    """Run an automation once, straight away, without moving its next run."""

    automation = await automation_repo.get_automation(automation_id)
    if not automation:
        raise ValueError(f"Automation {automation_id} not found")
    return await _execute_automation(automation)


def _schedule_background_execution(
    coro: Awaitable[dict[str, Any]],
    *,
    automation_id: int,
) -> asyncio.Task[dict[str, Any]]:
    """Schedule an automation execution coroutine in the background."""

    task = asyncio.create_task(coro)
    _BACKGROUND_TASKS.add(task)

    def _cleanup(completed: asyncio.Task[dict[str, Any]]) -> None:
        _BACKGROUND_TASKS.discard(completed)
        if completed.cancelled():
            return
        try:
            completed.result()
        except Exception as exc:  # pragma: no cover - defensive logging
            logger.error(
                "Automation background task failed",
                automation_id=automation_id,
                error=str(exc),
            )

    task.add_done_callback(_cleanup)
    return task


async def _run_event_batch(batch: _EventBatch) -> dict[str, Any]:
    """Run the automations one event matched, one after another in their order."""

    while batch.waiting:
        automation = batch.waiting.pop(0)
        try:
            await _execute_automation(automation, context=batch.context)
        except Exception as exc:
            logger.error(
                "Event automation failed to run",
                automation_id=automation.get("id"),
                event_name=batch.event_key,
                error=str(exc),
            )
    _EVENT_BATCHES.discard(batch)
    return {"status": "finished"}


async def handle_event(
    event_name: str,
    context: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Trigger event-based automations for the supplied event."""

    event_key = str(event_name or "").strip().lower()
    if not event_key:
        return []

    event_keys: list[str] = [event_key]
    for alias in _EVENT_ALIASES.get(event_key, ()):
        alias_key = str(alias or "").strip().lower()
        if alias_key and alias_key not in event_keys:
            event_keys.append(alias_key)

    automations: list[Mapping[str, Any]] = []
    seen_ids: set[int] = set()
    try:
        for key in event_keys:
            records = await automation_repo.list_event_automations(key)
            for record in records:
                try:
                    automation_id = int(record.get("id"))
                except (TypeError, ValueError):
                    continue
                if automation_id in seen_ids:
                    continue
                seen_ids.add(automation_id)
                automations.append(record)
    except RuntimeError as exc:
        logger.warning(
            "Failed to load event automations",
            event=event_key,
            error=str(exc),
        )
        return []

    batch = _EventBatch(
        event_key=event_key, context=context, waiting=[], chain=_automation_chain.get()
    )
    matched: list[dict[str, Any]] = []
    checks: list[dict[str, Any]] = []

    def _check(automation: Mapping[str, Any], outcome: str, reason: str | None) -> None:
        checks.append(
            {
                "automation_id": automation.get("id"),
                "automation_name": automation.get("name"),
                "outcome": outcome,
                "reason": reason,
            }
        )

    if any(_references_business_hours(automation) for automation in automations):
        context = await _attach_business_hours_context(context)
        batch.context = context
    for automation in automations:
        filters = automation.get("trigger_filters")
        filters_mapping = filters if isinstance(filters, Mapping) else None
        if not _filters_match(filters_mapping, context):
            try:
                reason = explain_filter_mismatch(filters_mapping, context)
            except Exception:  # pragma: no cover - diagnostics must never block events
                reason = "The trigger conditions did not match this event."
            _check(automation, "conditions_not_met", reason)
            continue
        automation_id = int(automation.get("id"))
        chain = _automation_chain.get()
        if automation_id in chain or len(chain) >= MAX_AUTOMATION_CHAIN_DEPTH:
            matched.append(
                {
                    "automation_id": automation_id,
                    "status": "skipped",
                    "reason": "automation_loop",
                }
            )
            _check(
                automation,
                "skipped_loop",
                "This change was made by an automation chain that already includes "
                "this automation (or is too long), so it was not run again to "
                "prevent a loop.",
            )
            continue
        if not _claim_reply_event_execution(automation_id, event_key, context):
            matched.append(
                {
                    "automation_id": automation_id,
                    "status": "skipped",
                    "reason": "duplicate_reply_event",
                }
            )
            _check(
                automation,
                "skipped_duplicate",
                "Already ran for this reply moments ago (the reply raised both "
                "'Ticket updated' and 'Ticket replied').",
            )
            continue
        gated = await _apply_business_hours_gate(
            automation, context, event_name=event_key, allow_pause=True
        )
        if gated is not None:
            matched.append(gated)
            _check(automation, "business_hours", _describe_business_hours_gate(gated))
            continue
        batch.waiting.append(automation)
        matched.append(
            {
                "automation_id": automation_id,
                "status": "queued",
            }
        )
        _check(automation, "queued", "Conditions matched; the actions were started.")

    if batch.waiting:
        _EVENT_BATCHES.add(batch)
        _schedule_background_execution(
            _run_event_batch(batch),
            automation_id=int(batch.waiting[0]["id"]),
        )
    await _record_event_checks(event_key, context, checks)
    return matched


def _describe_business_hours_gate(gated: Mapping[str, Any]) -> str:
    if gated.get("status") == "failed":
        return "Outside business hours, and it could not be held until opening time."
    run_after = gated.get("run_after")
    if run_after:
        return f"Outside business hours; held to run after {run_after}."
    return "Outside business hours; the automation is set to skip."


def _context_actor_type(context: Mapping[str, Any] | None) -> str | None:
    if not isinstance(context, Mapping):
        return None
    update = context.get("ticket_update")
    if isinstance(update, Mapping) and update.get("actor_type"):
        return str(update.get("actor_type"))
    return None


async def _record_event_checks(
    event_key: str,
    context: Mapping[str, Any] | None,
    checks: list[dict[str, Any]],
) -> None:
    """Persist the per-automation outcome of a ticket event for diagnostics."""

    ticket_id, _ = _context_ticket_identity(context)
    if ticket_id is None:
        return
    if not checks:
        checks = [
            {
                "automation_id": None,
                "automation_name": None,
                "outcome": "no_automations",
                "reason": "No active automation uses this trigger.",
            }
        ]
    try:
        await automation_repo.record_event_checks(
            event_name=event_key,
            ticket_id=ticket_id,
            actor_type=_context_actor_type(context),
            checks=checks,
        )
    except Exception as exc:  # pragma: no cover - diagnostics must never block events
        logger.warning(
            "Failed to record automation event checks",
            event=event_key,
            ticket_id=ticket_id,
            error=str(exc),
        )


async def record_event_not_sent(event_name: str, ticket_id: int, reason: str) -> None:
    """Record that a ticket event was not sent to automations at all."""

    try:
        await automation_repo.record_event_checks(
            event_name=str(event_name or "").strip().lower() or "unknown",
            ticket_id=ticket_id,
            actor_type=None,
            checks=[
                {
                    "automation_id": None,
                    "automation_name": None,
                    "outcome": "not_sent",
                    "reason": reason,
                }
            ],
        )
    except Exception as exc:  # pragma: no cover - diagnostics must never block events
        logger.warning(
            "Failed to record automation event checks",
            event=event_name,
            ticket_id=ticket_id,
            error=str(exc),
        )


automation_dispatch.register_event_handler(handle_event)


_EVENT_CHECK_OUTCOME_LABELS: dict[str, tuple[str, str]] = {
    "queued": ("Ran", "success"),
    "conditions_not_met": ("Conditions not met", "warning"),
    "skipped_duplicate": ("Skipped (duplicate)", "neutral"),
    "skipped_loop": ("Skipped (loop prevention)", "neutral"),
    "business_hours": ("Business hours", "info"),
    "no_automations": ("No automations", "neutral"),
    "not_sent": ("Not sent to automations", "danger"),
}


def describe_event_check(check: Mapping[str, Any]) -> dict[str, Any]:
    """Add plain-English labels to a stored automation event check."""

    record = dict(check)
    event_name = str(record.get("event_name") or "")
    labels = {option["value"]: option["label"] for option in TRIGGER_EVENTS}
    canonical = event_name
    for primary, aliases in _EVENT_ALIASES.items():
        if event_name in aliases:
            canonical = primary
            break
    record["event_label"] = labels.get(canonical, event_name or "Unknown event")
    outcome = str(record.get("outcome") or "")
    label, variant = _EVENT_CHECK_OUTCOME_LABELS.get(
        outcome, (outcome.replace("_", " ").capitalize() or "Unknown", "neutral")
    )
    record["outcome_label"] = label
    record["outcome_variant"] = variant
    return record
