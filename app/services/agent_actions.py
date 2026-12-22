"""Ticket actions the Agent can propose and a technician confirms.

When a technician asks the Agent to do something to a ticket they name ("add a
note to #1234 saying…", "set ticket 1234 to waiting on customer", "log 20
minutes on #1234"), the configured language model (the shared AI module) reads
the request as an untrusted record and proposes up to three actions from a
fixed list. MyPortal validates each one and shows it as a card with a preview;
nothing happens until the technician clicks *Confirm*.

The model never authorises anything. Only super admins and technicians with
the ``helpdesk.technician`` permission get proposals; the action they confirm
is the exact one previewed, carried in a signed token that names them and
expires after :data:`TOKEN_MAX_AGE_SECONDS`, and permission, the ticket and the
values are checked again when it runs. Every confirmed action is audited.
"""

from __future__ import annotations

import re
import secrets
import time
from typing import Any, Mapping, Sequence

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from app.core.config import get_settings
from app.core.logging import log_error
from app.repositories import companies as companies_repo
from app.repositories import company_memberships as membership_repo
from app.repositories import tickets as tickets_repo
from app.services import ai_consent, ai_json
from app.services.ai_prompt_security import UntrustedRecord, build_prompt, validate_object

FEATURE = "agent_actions"
TOKEN_SALT = "agent-ticket-action"
TOKEN_MAX_AGE_SECONDS = 900
MAX_ACTIONS = 3
MAX_NOTE_LENGTH = 2000
MAX_MINUTES = 480
PRIORITIES = ("urgent", "high", "normal", "low")
ACTION_TYPES = ("add_note", "set_status", "set_priority", "assign_to_me", "log_time")
ACTION_LABELS = {
    "add_note": "Add internal note",
    "set_status": "Change status",
    "set_priority": "Change priority",
    "assign_to_me": "Assign to me",
    "log_time": "Log time",
}
# A request must sound like a change before the model is asked at all.
_INTENT = re.compile(
    r"\b(add|note|comment|set|change|mark|move|status|priority|escalate|assign|take|log|record|"
    r"minutes?|mins?|hours?|close|resolve|reopen|urgent)\b",
    re.IGNORECASE,
)
_used_tokens: dict[str, float] = {}


MESSAGES = {
    "already_done": "This action has already been done.",
    "expired": "This suggestion has expired. Ask again.",
    "unverified": "This action could not be verified.",
    "other_user": "This action was suggested to someone else.",
    "no_permission": "You no longer have permission to change tickets.",
    "ticket_gone": "That ticket no longer exists.",
    "invalid": "This action is no longer valid.",
    "not_assignable": "You can't be assigned tickets.",
}
GENERIC_MESSAGE = "The action could not be done."


class ActionError(Exception):
    """The action could not run; ``code`` picks the message to show."""

    def __init__(self, code: str) -> None:
        super().__init__(MESSAGES.get(code, GENERIC_MESSAGE))
        self.code = code


def message_for(code: str) -> str:
    return MESSAGES.get(code, GENERIC_MESSAGE)


def _modules():
    from app.services import modules as modules_service

    return modules_service


def _tickets_service():
    from app.services import tickets as tickets_service

    return tickets_service


def _serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_settings().secret_key, salt=TOKEN_SALT)


async def is_technician(user: Mapping[str, Any]) -> bool:
    if user.get("is_super_admin"):
        return True
    try:
        user_id = int(user.get("id"))
    except (TypeError, ValueError):
        return False
    return await membership_repo.user_has_permission(user_id, "helpdesk.technician")


def looks_like_action(query: str) -> bool:
    return bool(_INTENT.search(query or ""))


async def _status_choices() -> dict[str, str]:
    definitions = await _tickets_service().list_status_definitions()
    return {
        definition.tech_status: definition.tech_label
        for definition in definitions
        if not getattr(definition, "hide_from_technicians", False)
    }


def build_action_prompt(
    query_record: UntrustedRecord,
    tickets: Mapping[int, Mapping[str, Any]],
    statuses: Mapping[str, str],
) -> str:
    import json

    ticket_list = [
        {"ticket_id": ticket_id, "subject": str(ticket.get("subject") or "")[:120]}
        for ticket_id, ticket in tickets.items()
    ]
    return build_prompt(
        "A helpdesk technician typed the request record. Decide which ticket "
        "actions they asked for, if any. Only propose an action the request "
        "clearly asks for; return an empty list for a question or anything "
        f"unclear. At most {MAX_ACTIONS} actions. Action types: add_note (text: "
        "the internal note, in the technician's words), set_status (status: one "
        "of the allowed status keys), set_priority (priority: one of the allowed "
        "priorities), assign_to_me, log_time (minutes: integer 1-"
        f"{MAX_MINUTES}; text: short description of the work). ticket_id must be "
        "one of the allowed tickets.\n"
        f"Allowed tickets: {json.dumps(ticket_list)}\n"
        f"Allowed status keys: {json.dumps(sorted(statuses))}\n"
        f"Allowed priorities: {json.dumps(list(PRIORITIES))}",
        [query_record],
        task=(
            'Return only a JSON object: {"actions": [{"type": string, "ticket_id": integer, '
            '"status": string or null, "priority": string or null, "minutes": integer or null, '
            '"text": string or null}]}.'
        ),
    )


def _valid_action(item: Any, ticket_ids: set[int], statuses: Mapping[str, str]) -> dict[str, Any] | None:
    if not isinstance(item, Mapping):
        return None
    kind = item.get("type")
    ticket_id = item.get("ticket_id")
    if kind not in ACTION_TYPES or isinstance(ticket_id, bool) or not isinstance(ticket_id, int):
        return None
    if ticket_id not in ticket_ids:
        return None
    action: dict[str, Any] = {"type": kind, "ticket_id": ticket_id}
    text = item.get("text")
    if kind == "add_note":
        if not isinstance(text, str) or not text.strip():
            return None
        action["text"] = text.strip()[:MAX_NOTE_LENGTH]
    elif kind == "set_status":
        status = item.get("status")
        if not isinstance(status, str) or status.strip() not in statuses:
            return None
        action["status"] = status.strip()
    elif kind == "set_priority":
        priority = item.get("priority")
        if not isinstance(priority, str) or priority.strip().casefold() not in PRIORITIES:
            return None
        action["priority"] = priority.strip().casefold()
    elif kind == "log_time":
        minutes = item.get("minutes")
        if isinstance(minutes, bool) or not isinstance(minutes, int) or not 1 <= minutes <= MAX_MINUTES:
            return None
        action["minutes"] = minutes
        action["text"] = (text.strip() if isinstance(text, str) else "")[:MAX_NOTE_LENGTH]
    return action


def parse_actions(response: Any, ticket_ids: set[int], statuses: Mapping[str, str]) -> list[dict[str, Any]]:
    modules_service = _modules()
    parsed = validate_object(
        modules_service._ai_response_object(response, {"actions"}),
        {"actions": lambda value: isinstance(value, list)},
    )
    actions: list[dict[str, Any]] = []
    for item in parsed["actions"][:MAX_ACTIONS]:
        action = _valid_action(item, ticket_ids, statuses)
        if action and action not in actions:
            actions.append(action)
    return actions


def describe(action: Mapping[str, Any], ticket: Mapping[str, Any], statuses: Mapping[str, str]) -> str:
    label = f"#{ticket.get('ticket_number') or ticket.get('id')} {str(ticket.get('subject') or '').strip()[:80]}".strip()
    kind = action["type"]
    if kind == "add_note":
        return f"Add an internal note to {label}: “{action['text']}”"
    if kind == "set_status":
        return f"Change {label} to {statuses.get(action['status'], action['status'])}"
    if kind == "set_priority":
        return f"Change the priority of {label} to {action['priority'].title()}"
    if kind == "assign_to_me":
        return f"Assign {label} to you"
    minutes = action["minutes"]
    detail = f": “{action['text']}”" if action.get("text") else ""
    return f"Log {minutes} minute{'s' if minutes != 1 else ''} on {label}{detail}"


def sign(action: Mapping[str, Any], user_id: int) -> str:
    return _serializer().dumps({"user_id": user_id, "action": dict(action), "nonce": secrets.token_hex(8)})


async def propose(query: str, user: Mapping[str, Any], *, ticket_ids: Sequence[int]) -> list[dict[str, Any]]:
    """Signed, previewed actions for the request; empty when none apply."""

    if not ticket_ids or not looks_like_action(query) or not await is_technician(user):
        return []
    tickets: dict[int, Mapping[str, Any]] = {}
    for ticket_id in list(ticket_ids)[:5]:
        ticket = await tickets_repo.get_ticket(int(ticket_id))
        if ticket and await ai_consent.is_ai_allowed_for_ticket(ticket):
            tickets[int(ticket_id)] = ticket
    if not tickets:
        return []
    statuses = await _status_choices()
    record = UntrustedRecord(
        "request", "technician request", {"text": str(query)[:1000]},
        "Use only to decide which ticket actions the technician asked for",
    )
    action_shape = ai_json.shape(
        type=ai_json.one_of(ACTION_TYPES),
        ticket_id=ai_json.one_of(tickets),
        status=ai_json.one_of(sorted(statuses), optional=True),
        priority=ai_json.one_of(PRIORITIES, optional=True),
        minutes={"type": ["integer", "null"]},
        text={"type": ["string", "null"]},
    )
    try:
        _, actions = await ai_json.ask(
            {
                "prompt": build_action_prompt(record, tickets, statuses),
                "temperature": 0.0,
                "max_tokens": 500,
                "usage_feature": FEATURE,
            },
            lambda response: parse_actions(response, set(tickets), statuses),
            schema=ai_json.shape(actions={"type": "array", "items": action_shape}),
        )
    except ai_json.InvalidAnswer as exc:
        log_error("Agent returned invalid ticket actions", error=str(exc))
        return []
    if not actions:
        return []
    user_id = int(user["id"])
    return [
        {
            "type": action["type"],
            "label": ACTION_LABELS[action["type"]],
            "ticket_id": action["ticket_id"],
            "preview": describe(action, tickets[action["ticket_id"]], statuses),
            "token": sign(action, user_id),
        }
        for action in actions
    ]


def _claim(token: str) -> None:
    now = time.monotonic()
    for key, seen in list(_used_tokens.items()):
        if now - seen > TOKEN_MAX_AGE_SECONDS:
            _used_tokens.pop(key, None)
    if token in _used_tokens:
        raise ActionError("already_done")
    _used_tokens[token] = now


def load(token: str, user: Mapping[str, Any]) -> dict[str, Any]:
    try:
        data = _serializer().loads(token, max_age=TOKEN_MAX_AGE_SECONDS)
    except SignatureExpired as exc:
        raise ActionError("expired") from exc
    except BadSignature as exc:
        raise ActionError("unverified") from exc
    if not isinstance(data, Mapping) or data.get("user_id") != int(user["id"]):
        raise ActionError("other_user")
    action = data.get("action")
    if not isinstance(action, Mapping):
        raise ActionError("unverified")
    return dict(action)


async def execute(token: str, user: Mapping[str, Any]) -> dict[str, Any]:
    """Run a confirmed action; return what changed for the audit log."""

    action = load(token, user)
    if not await is_technician(user):
        raise ActionError("no_permission")
    ticket_id = int(action["ticket_id"])
    ticket = await tickets_repo.get_ticket(ticket_id)
    if not ticket:
        raise ActionError("ticket_gone")
    statuses = await _status_choices()
    checked = _valid_action(action, {ticket_id}, statuses)
    if checked is None:
        raise ActionError("invalid")
    _claim(token)
    tickets_service = _tickets_service()
    user_id = int(user["id"])
    kind = checked["type"]
    before: dict[str, Any] = {}
    after: dict[str, Any] = {}
    reply = None
    if kind == "add_note":
        reply = await tickets_repo.create_reply(
            ticket_id=ticket_id, author_id=user_id, body=_note_html(checked["text"]), is_internal=True,
        )
        after["note"] = True
    elif kind == "log_time":
        reply = await tickets_repo.create_reply(
            ticket_id=ticket_id,
            author_id=user_id,
            body=_note_html(checked.get("text") or "Time logged."),
            is_internal=True,
            minutes_spent=checked["minutes"],
            is_billable=await _billable_by_default(ticket),
        )
        after["minutes_spent"] = checked["minutes"]
    elif kind == "set_status":
        before["status"] = ticket.get("status")
        await tickets_repo.set_ticket_status(ticket_id, checked["status"])
        after["status"] = checked["status"]
        if checked["status"] in {"resolved", "closed"}:
            await tickets_service.refresh_ticket_resolution_steps(ticket_id)
    elif kind == "set_priority":
        before["priority"] = ticket.get("priority")
        await tickets_repo.update_ticket(ticket_id, priority=checked["priority"])
        after["priority"] = checked["priority"]
    elif kind == "assign_to_me":
        if not await membership_repo.user_has_role_permission(
            user_id, tickets_service.TICKET_ASSIGNEE_PERMISSION_KEY
        ):
            raise ActionError("not_assignable")
        before["assigned_user_id"] = ticket.get("assigned_user_id")
        await tickets_repo.update_ticket(ticket_id, assigned_user_id=user_id)
        after["assigned_user_id"] = user_id
    tickets_service.schedule_ticket_ai_refresh(ticket_id)
    await tickets_service.broadcast_ticket_event(action="updated", ticket_id=ticket_id)
    await tickets_service.emit_ticket_updated_event(
        ticket_id, actor_type="technician", actor=user, reply=reply
    )
    return {"type": kind, "ticket_id": ticket_id, "before": before, "after": after,
            "url": f"/admin/tickets/{ticket_id}"}


async def _billable_by_default(ticket: Mapping[str, Any]) -> bool:
    """Follow the company's "replies are billable by default" setting."""

    if ticket.get("company_id") is None:
        return True
    company = await companies_repo.get_company_by_id(int(ticket["company_id"])) or {}
    value = company.get("default_ticket_replies_billable")
    return True if value is None else bool(value)


def _note_html(text: str) -> str:
    from html import escape

    paragraphs = [escape(part.strip()).replace("\n", "<br>") for part in str(text).split("\n\n") if part.strip()]
    return "".join(f"<p>{paragraph}</p>" for paragraph in paragraphs) or "<p></p>"
