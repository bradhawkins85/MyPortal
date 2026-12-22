"""Draft an automation from a plain-English description.

The draft only fills in the automation editor: an administrator checks it and
saves it there, and it starts switched off. An answer that names a trigger,
field, action or setting MyPortal does not have is sent back for correction and
then refused. It is never loosened, because leaving out a condition would make
the automation run on more tickets than was asked for.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from app.core.logging import log_error
from app.services import ai_json, automations, cron_expression, scheduling
from app.services import tickets as tickets_service
from app.services.ai_prompt_security import UntrustedRecord, build_prompt, validate_object
from app.services.automation_transfer import AutomationImportError, _check_modules, _check_step_flow

FEATURE = "automation_drafts"
MAX_REQUEST = 2000
TEST_TICKETS = 500
_EXAMPLES = 5
_MAX_ACTIONS = 6
_MAX_CONDITIONS = 8

# Offered in the editor, but nothing sends them yet.
_UNSENT_TRIGGERS = frozenset({"tickets.closed", "webhook.delivered"})
_OPERATORS = (
    "equals", "not_equals", "in", "not_in", "contains", "not_contains", "starts_with", "ends_with",
    "greater_than", "greater_than_or_equal", "less_than", "less_than_or_equal",
)
FIELDS = {
    "ticket.subject": "text", "ticket.body": "text; for a reply event this is the reply", "ticket.initial_body": "text of the original request",
    "ticket.status": "text", "ticket.priority": "low, normal, high or urgent", "ticket.category": "text",
    "ticket.requester_email": "text", "ticket.company_name": "text", "ticket.assigned_user_email": "text",
    "ticket.assigned_user_display_name": "text", "ticket.ai_tags": "list of tags", "ticket.labels": "list of labels",
    "ticket.mood.sentiment": "calm, concerned, frustrated or angry", "ticket.triage.category": "text", "ticket.triage.priority": "text",
    "ticket.triage.confidence": "high, medium or low", "ticket.has_attachments": "true or false", "ticket.has_open_tasks": "true or false",
    "ticket.billable_minutes": "number", "ticket.age_days": "number", "ticket.updated_age_hours": "number",
    "ticket.in_status_age_hours": "number", "ticket.last_reply_age_hours": "number",
    "ticket_update.actor_type": "who made the change: technician, requester, watcher, automation or system",
    "reply.body": "text of a new reply", "reply.is_internal": "true for an internal note",
}

MESSAGES = {
    "request": "Say when the automation should run and what it should do.",
    "unusable": "The AI could not turn that into an automation. Try describing it differently, or build it yourself.",
    "disabled": "AI is turned off or paused, so nothing was drafted.",
}


class DraftUnavailable(Exception):
    """Nothing could be drafted; ``code`` is a key of :data:`MESSAGES`."""

    def __init__(self, code: str) -> None:
        super().__init__(MESSAGES[code])
        self.code = code


@dataclass(frozen=True)
class Draft:
    automation: dict[str, Any]
    todo: list[str] = field(default_factory=list)


def _schema_fields(module: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    schema = module.get("payload_schema") or {}
    return {str(entry["name"]): entry for entry in schema.get("fields") or [] if entry.get("name")}


def _typed(kind: str, value: str) -> Any:
    """``value`` as the editor stores it; raises ``ValueError`` when it does not fit."""

    text = value.strip()
    if "{{" in text or kind not in {"boolean", "integer", "number", "json"}:
        return value
    if kind == "boolean":
        if text.casefold() not in {"true", "false"}:
            raise ValueError(f'"{text[:40]}" must be true or false.')
        return text.casefold() == "true"
    if kind == "json":
        return json.loads(text)
    return int(text) if kind == "integer" else float(text)


def _condition(entry: Mapping[str, Any]) -> dict[str, Any]:
    name, operator, value = str(entry["field"]), str(entry["operator"]), str(entry["value"])
    if name not in FIELDS:
        raise ValueError(f'There is no field called "{name[:60]}". Use one from the list.')
    if operator not in _OPERATORS:
        raise ValueError(f'"{operator[:40]}" is not a comparison. Use one from the list.')
    kind = "number" if FIELDS[name] == "number" else "boolean" if FIELDS[name].startswith("true") else "string"
    return {"match" if operator == "equals" else operator: {name: _typed(kind, value)}}


def _action(entry: Mapping[str, Any], order: int, available: Mapping[str, Mapping[str, Any]]) -> tuple[dict[str, Any], list[str]]:
    slug = str(entry["module"])
    if slug not in available:
        raise ValueError(f'There is no action called "{slug[:60]}". Use one from the list.')
    fields = _schema_fields(available[slug])
    payload: dict[str, Any] = {"ticket_id": "{{ticket.id}}"} if "ticket_id" in fields else {}
    for setting in entry["settings"]:
        name = str(setting["name"])
        if name not in fields:
            raise ValueError(f'The action "{slug}" has no setting called "{name[:60]}".')
        if not str(setting["value"]).strip():
            continue
        value = _typed(str(fields[name].get("type") or "string"), str(setting["value"]))
        choices = fields[name].get("enum")
        if choices and value not in choices:
            raise ValueError(f'"{name}" must be one of: {", ".join(map(str, choices[:30]))}.')
        payload[name] = value
    missing = [
        f'{available[slug].get("name") or slug}: fill in {str(spec.get("label") or name)}.'
        for name, spec in fields.items() if spec.get("required") and name not in payload
    ]
    note = str(entry.get("note") or "").strip()[:200] or str(available[slug].get("name") or slug)
    return {"module": slug, "order": order, "note": note, "payload": payload}, missing


def _parser(available: Mapping[str, Mapping[str, Any]], triggers: Sequence[str]):
    from app.services import modules as modules_service

    def objects(*keys: str):
        return lambda value: isinstance(value, list) and all(isinstance(item, dict) and set(keys) <= set(item) for item in value)

    def text(value: Any) -> bool:
        return isinstance(value, str)

    expected = {
        "name": lambda value: text(value) and bool(value.strip()), "description": text, "kind": lambda value: value in {"event", "scheduled"},
        "trigger": text, "cron": text, "conditions": objects("field", "operator", "value"), "actions": objects("module", "note", "settings"),
        "not_covered": lambda value: isinstance(value, list) and all(isinstance(item, str) for item in value),
    }

    def parse(response: Any) -> Draft:
        answer = validate_object(modules_service._ai_response_object(response, set(expected)), expected)
        event = answer["kind"] == "event"
        if event and answer["trigger"] not in triggers:
            raise ValueError("trigger must be one of the listed events.")
        cron = None if event else cron_expression.validate(answer["cron"])
        if not 1 <= len(answer["actions"]) <= _MAX_ACTIONS:
            raise ValueError(f"Give between 1 and {_MAX_ACTIONS} actions.")
        if len(answer["conditions"]) > _MAX_CONDITIONS:
            raise ValueError(f"Use at most {_MAX_CONDITIONS} conditions.")
        conditions = [_condition(entry) for entry in answer["conditions"]]
        actions, todo = [], []
        for order, entry in enumerate(answer["actions"]):
            if not objects("name", "value")(entry["settings"]):
                raise ValueError("settings must be a list of name and value pairs.")
            action, missing = _action(entry, order, available)
            actions.append(action)
            todo += missing
        automation = {
            "name": answer["name"].strip()[:255], "description": answer["description"].strip()[:1000], "kind": answer["kind"],
            "trigger_event": answer["trigger"] if event else None, "cron_expression": cron, "status": "inactive",
            "trigger_filters": {"all": conditions} if conditions else None, "action_module": None, "action_payload": {"actions": actions},
        }
        try:
            _check_modules(automation)
            _check_step_flow(automation)
        except AutomationImportError as exc:
            raise ValueError(str(exc)) from exc
        todo += [f"Not included: {item.strip()[:200]}" for item in answer["not_covered"] if item.strip()]
        return Draft(automation, todo[:10])

    return parse


async def is_available() -> bool:
    from app.services import modules as modules_service

    try:
        return bool((await modules_service.get_module("ollama") or {}).get("enabled"))
    except Exception as exc:  # the editor must open without it
        log_error("Could not check whether AI is on", error=str(exc))
        return False


async def write(request: str) -> Draft:
    """An automation for ``request``, switched off and not saved."""

    from app.services import modules as modules_service

    request = " ".join(str(request or "").split())[:MAX_REQUEST]
    if len(request) < 10:
        raise DraftUnavailable("request")
    available = {str(module["slug"]): module for module in await modules_service.list_trigger_action_modules()}
    triggers = {option["value"]: option["label"] for option in automations.list_trigger_events() if option["value"] not in _UNSENT_TRIGGERS}
    catalogue = {
        "events": triggers,
        "condition fields": FIELDS,
        "comparisons": _OPERATORS,
        "actions": [
            {"module": slug, "does": str(module.get("description") or "")[:200], "settings": [
                {key: spec[key] for key in ("name", "label", "type", "required", "enum") if spec.get(key)}
                for spec in _schema_fields(module).values() if spec["name"] != "ticket_id"
            ]} for slug, module in available.items()
        ],
        "ticket statuses": [status.tech_status for status in await tickets_service.list_status_definitions()],
        "technicians": [{"id": user["id"], "name": scheduling.technician_name({**user, "email": None})} for user in await scheduling.list_technicians()],
    }
    prompt = build_prompt(
        "Turn an administrator's description into a MyPortal automation. Use only the events, condition fields, comparisons, actions and "
        "settings listed in the catalogue, spelled exactly as they are there. kind is event when something happens to a ticket, or "
        "scheduled when it runs at set times; a scheduled automation gives a five-field cron expression and runs once for each ticket that "
        "meets the conditions. Every condition must be true: for alternatives of the same field use 'in' with values separated by commas. "
        "Never leave out a condition the description asks for; if it cannot be expressed, say so in not_covered. Text settings can use "
        "{{ticket.number}}, {{ticket.subject}}, {{ticket.requester.display_name}} and {{ticket.company.name}}. Never invent an ID, address, web link or script "
        "name: leave the setting out. Messages to customers must be polite and short. not_covered lists, in plain words, anything asked for "
        "that this automation will not do. name is short; description is one sentence; note is a short name for the step.",
        [
            UntrustedRecord("request", "what the administrator asked for", {"text": request}, "Use as the description of the automation"),
            UntrustedRecord("catalogue", "what MyPortal automations can use", catalogue, "Choose from these only"),
        ],
        task=(
            'Return only a JSON object: {"name": string, "description": string, "kind": "event"|"scheduled", "trigger": string, "cron": '
            'string, "conditions": [{"field": string, "operator": string, "value": string}], "actions": [{"module": string, "note": string, "settings": '
            '[{"name": string, "value": string}]}], "not_covered": [string]}. Use "" for the trigger or cron that does not apply.'
        ),
    )

    def rows(**properties: Any) -> dict[str, Any]:
        return {"type": "array", "items": ai_json.shape(**properties)}

    text = ai_json.STRING
    try:
        _, draft = await ai_json.ask(
            {"prompt": prompt, "temperature": 0.0, "max_tokens": 2500, "usage_feature": FEATURE},
            _parser(available, list(triggers)),
            schema=ai_json.shape(
                name=text, description=text, kind=ai_json.one_of(["event", "scheduled"]), trigger=ai_json.one_of([*triggers, ""]), cron=text,
                conditions=rows(field=ai_json.one_of(FIELDS), operator=ai_json.one_of(_OPERATORS), value=text),
                actions=rows(module=ai_json.one_of(available), note=text, settings=rows(name=text, value=text)), not_covered=ai_json.STRINGS,
            ),
        )
    except Exception as exc:
        log_error("Automation draft failed", error=str(exc))
        raise DraftUnavailable("unusable") from exc
    if draft is None:
        raise DraftUnavailable("disabled")
    return draft


async def test_run(automation: Mapping[str, Any]) -> dict[str, Any] | None:
    """How many recent tickets the automation's conditions fit. Nothing is run.

    ``None`` when it is not about tickets, or the check could not be made.
    """

    event = automation.get("kind") == "event"
    if event and not str(automation.get("trigger_event") or "").startswith("tickets."):
        return None
    if not event and not automation.get("trigger_filters"):
        return None
    simulate = automations.simulate_event_ticket_automation if event else automations.preview_scheduled_ticket_automation
    try:
        result = await simulate(automation, limit=TEST_TICKETS)
    except Exception as exc:
        log_error("Automation draft could not be tried on recent tickets", error=str(exc))
        return None
    examples = [
        {"id": ticket.get("id"), "number": ticket.get("ticket_number") or ticket.get("id"), "subject": ticket.get("subject")}
        for ticket in result["tickets"][:_EXAMPLES]
    ]
    return {"scanned": result["scanned"], "matched": result["matched"], "examples": examples}
