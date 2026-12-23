"""Ticket actions the Agent can propose and a technician confirms.

When a technician asks the Agent to do something to a ticket they name ("add a
note to #1234 saying…", "set ticket 1234 to waiting on customer", "log 20
minutes on #1234"), or to create one, the configured language model (the shared
AI module) reads the request as an untrusted record and proposes up to six
actions, in order, from a fixed list. When a needed detail is missing it asks
for it instead. MyPortal validates each action and shows it as a card with a
preview; nothing happens until the technician confirms one, or all of them.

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
from datetime import date, datetime, timezone
from typing import Any, Mapping, Sequence, TypedDict
from zoneinfo import ZoneInfo

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from app.core.config import get_settings
from app.core.logging import log_error
from app.repositories import companies as companies_repo
from app.repositories import company_memberships as membership_repo
from app.repositories import ticket_tasks as ticket_tasks_repo
from app.repositories import tickets as tickets_repo
from app.services import ai_consent, ai_json
from app.services.ai_prompt_security import UntrustedRecord, build_prompt, validate_object

FEATURE = "agent_actions"
TOKEN_SALT = "agent-ticket-action"
TOKEN_MAX_AGE_SECONDS = 900
MAX_ACTIONS = 6
MAX_NOTE_LENGTH = 2000
MAX_MINUTES = 480
PRIORITIES = ("urgent", "high", "normal", "low")
MAX_SUBJECT_LENGTH = 200
MAX_QUESTION_LENGTH = 200
MAX_CATEGORIES = 60
ACTION_TYPES = (
    "add_note", "send_reply", "set_status", "set_priority", "set_category", "assign_to_me", "assign_to",
    "log_time", "add_task", "set_review_date", "create_ticket",
)
ACTION_LABELS = {
    "add_note": "Add internal note",
    "send_reply": "Reply to customer",
    "set_status": "Change status",
    "set_priority": "Change priority",
    "set_category": "Change category",
    "assign_to_me": "Assign to me",
    "assign_to": "Assign",
    "log_time": "Log time",
    "add_task": "Add task",
    "set_review_date": "Set review date",
    "create_ticket": "Create ticket",
}
# A request must sound like a change before the model is asked at all.
_INTENT = re.compile(
    r"\b(add|note|comment|set|change|mark|move|status|priority|escalate|assign|take|log|record|"
    r"minutes?|mins?|hours?|close|resolve|reopen|urgent|reply|respond|tell|send|email|task|todo|remind|"
    r"review|category|categorise|categorize|create|open|raise)\b",
    re.IGNORECASE,
)
_CREATE = re.compile(r"\b(create|open|raise|log|make|start)\b.{0,40}\b(ticket|job|case)\b", re.IGNORECASE)
# An order that starts with one of these is about a ticket even if none is named.
_ORDER = re.compile(
    r"^\s*(please\s+|can you\s+|could you\s+)?(add (a |an )?(note|comment|task)|set (it|this|the|that)|"
    r"change (it|this|the|that)|mark (it|this|that)|assign|log \d+|close (it|this|that)|resolve (it|this|that)|"
    r"reopen|escalate|reply to (it|this|that|the customer))\b",
    re.IGNORECASE,
)
WHICH_TICKET = "Which ticket do you mean? Give me its number, for example #1234."


class Plan(TypedDict):
    actions: list[dict[str, Any]]
    question: str | None


class _Choices(TypedDict):
    statuses: dict[str, str]
    technicians: dict[int, str]
    categories: list[str]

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
    "person_not_assignable": "That person can't be assigned tickets.",
    "needs_people": "This ticket needs a company and a requester first.",
    "billed": "This ticket has been billed, so nothing can be added to it.",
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
    return await membership_repo.user_has_permission_in_any_company(user_id, "helpdesk.technician")


def looks_like_action(query: str) -> bool:
    return bool(_INTENT.search(query or ""))


async def _status_choices() -> dict[str, str]:
    definitions = await _tickets_service().list_status_definitions()
    return {
        definition.tech_status: definition.tech_label
        for definition in definitions
        if not getattr(definition, "hide_from_technicians", False)
    }


async def _technician_names() -> dict[int, str]:
    from app.services.scheduling import technician_name

    users = await membership_repo.list_users_with_permission("helpdesk.technician")
    return {int(user["id"]): technician_name(user) for user in users}


async def _categories() -> list[str]:
    return [str(item) for item in await tickets_repo.list_ticket_categories(limit=MAX_CATEGORIES) if item]


async def _choices() -> _Choices:
    return {
        "statuses": await _status_choices(),
        "technicians": await _technician_names(),
        "categories": await _categories(),
    }


def _today() -> date:
    try:
        zone = ZoneInfo(str(getattr(get_settings(), "default_timezone", "UTC") or "UTC"))
    except Exception:  # noqa: BLE001 - an unknown zone name must not stop the Agent
        zone = timezone.utc
    return datetime.now(zone).date()


def build_action_prompt(
    query_record: UntrustedRecord,
    tickets: Mapping[int, Mapping[str, Any]],
    choices: _Choices,
) -> str:
    import json

    ticket_list = [
        {"ticket_id": ticket_id, "subject": str(ticket.get("subject") or "")[:120]}
        for ticket_id, ticket in tickets.items()
    ]
    technicians = [{"technician_id": key, "name": name} for key, name in choices["technicians"].items()]
    today = _today()
    return build_prompt(
        "A helpdesk technician typed the request record. Decide which ticket "
        "actions they asked for, if any, in the order to do them. Only propose an "
        "action the request clearly asks for; return an empty list for a question. "
        f"At most {MAX_ACTIONS} actions. Action types: "
        "add_note (text: the internal note, in the technician's words); "
        "send_reply (text: a message the customer will receive; only when the request says to reply to, "
        "tell or email the customer); "
        "set_status (status: one of the allowed status keys); "
        "set_priority (priority: one of the allowed priorities); "
        "set_category (category: one of the allowed categories); "
        "assign_to_me; assign_to (technician_id: one of the allowed technicians); "
        f"log_time (minutes: integer 1-{MAX_MINUTES}; text: short description of the work); "
        "add_task (text: the task in a few words); "
        "set_review_date (date: YYYY-MM-DD, today or later); "
        "create_ticket (ticket_id: null; subject; text: what is needed; company: the customer's name "
        "as written, or null). For every other type ticket_id must be one of the allowed tickets.\n"
        "When they clearly ask for an action but leave out something it needs, such as the minutes or "
        "what the note should say, leave that action out and put one short question in question. "
        "Otherwise question is null.\n"
        f"Today is {today:%A} {today.isoformat()}.\n"
        f"Allowed tickets: {json.dumps(ticket_list)}\n"
        f"Allowed status keys: {json.dumps(sorted(choices['statuses']))}\n"
        f"Allowed priorities: {json.dumps(list(PRIORITIES))}\n"
        f"Allowed categories: {json.dumps(choices['categories'])}\n"
        f"Allowed technicians: {json.dumps(technicians)}",
        [query_record],
        task=(
            'Return only a JSON object: {"actions": [{"type": string, "ticket_id": integer or null, '
            '"status": string or null, "priority": string or null, "category": string or null, '
            '"technician_id": integer or null, "minutes": integer or null, "date": string or null, '
            '"subject": string or null, "company": string or null, "text": string or null}], '
            '"question": string or null}.'
        ),
    )


def _text(value: Any, limit: int) -> str:
    return value.strip()[:limit] if isinstance(value, str) else ""


def _whole_number(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _valid_new_ticket(item: Mapping[str, Any]) -> dict[str, Any] | None:
    subject = _text(item.get("subject"), MAX_SUBJECT_LENGTH)
    if not subject:
        return None
    return {
        "type": "create_ticket",
        "ticket_id": None,
        "subject": subject,
        "text": _text(item.get("text"), MAX_NOTE_LENGTH),
        "company": _text(item.get("company"), 100),
        "company_id": _whole_number(item.get("company_id")),
    }


def _valid_action(item: Any, ticket_ids: set[int], choices: _Choices) -> dict[str, Any] | None:
    if not isinstance(item, Mapping) or item.get("type") not in ACTION_TYPES:
        return None
    kind = item["type"]
    if kind == "create_ticket":
        return _valid_new_ticket(item)
    ticket_id = _whole_number(item.get("ticket_id"))
    if ticket_id is None or ticket_id not in ticket_ids:
        return None
    action: dict[str, Any] = {"type": kind, "ticket_id": ticket_id}
    if kind in ("add_note", "send_reply", "add_task"):
        action["text"] = _text(item.get("text"), 255 if kind == "add_task" else MAX_NOTE_LENGTH)
        return action if action["text"] else None
    if kind == "set_status":
        action["status"] = _text(item.get("status"), 64)
        return action if action["status"] in choices["statuses"] else None
    if kind == "set_priority":
        action["priority"] = _text(item.get("priority"), 32).casefold()
        return action if action["priority"] in PRIORITIES else None
    if kind == "set_category":
        wanted = _text(item.get("category"), 255).casefold()
        action["category"] = next((name for name in choices["categories"] if name.casefold() == wanted), None)
        return action if action["category"] else None
    if kind == "assign_to":
        action["technician_id"] = _whole_number(item.get("technician_id"))
        return action if action["technician_id"] in choices["technicians"] else None
    if kind == "set_review_date":
        try:
            when = date.fromisoformat(_text(item.get("date"), 10))
        except ValueError:
            return None
        action["date"] = when.isoformat()
        return action if when >= _today() else None
    if kind == "log_time":
        minutes = _whole_number(item.get("minutes"))
        if minutes is None or not 1 <= minutes <= MAX_MINUTES:
            return None
        action["minutes"] = minutes
        action["text"] = _text(item.get("text"), MAX_NOTE_LENGTH)
    return action


def parse_plan(response: Any, ticket_ids: set[int], choices: _Choices) -> Plan:
    modules_service = _modules()
    parsed = validate_object(
        modules_service._ai_response_object(response, {"actions", "question"}),
        {
            "actions": lambda value: isinstance(value, list),
            "question": lambda value: value is None or isinstance(value, str),
        },
    )
    actions: list[dict[str, Any]] = []
    for item in parsed["actions"][:MAX_ACTIONS]:
        action = _valid_action(item, ticket_ids, choices)
        if action and action not in actions:
            actions.append(action)
    return {"actions": actions, "question": _text(parsed["question"], MAX_QUESTION_LENGTH) or None}


def describe(action: Mapping[str, Any], ticket: Mapping[str, Any], choices: _Choices) -> str:
    kind = action["type"]
    if kind == "create_ticket":
        owner = f" for {action['company']}" if action.get("company") else ""
        return f"Create a ticket{owner}: “{action['subject']}”"
    label = f"#{ticket.get('ticket_number') or ticket.get('id')} {str(ticket.get('subject') or '').strip()[:80]}".strip()
    if kind == "add_note":
        return f"Add an internal note to {label}: “{action['text']}”"
    if kind == "send_reply":
        return f"Send this reply to the customer on {label}: “{action['text']}”"
    if kind == "add_task":
        return f"Add a task to {label}: “{action['text']}”"
    if kind == "set_status":
        return f"Change {label} to {choices['statuses'].get(action['status'], action['status'])}"
    if kind == "set_priority":
        return f"Change the priority of {label} to {action['priority'].title()}"
    if kind == "set_category":
        return f"Change the category of {label} to {action['category']}"
    if kind == "set_review_date":
        when = date.fromisoformat(action["date"])
        return f"Set the review date of {label} to {when.day} {when:%B %Y}"
    if kind == "assign_to_me":
        return f"Assign {label} to you"
    if kind == "assign_to":
        return f"Assign {label} to {choices['technicians'][action['technician_id']]}"
    minutes = action["minutes"]
    detail = f": “{action['text']}”" if action.get("text") else ""
    return f"Log {minutes} minute{'s' if minutes != 1 else ''} on {label}{detail}"


def sign(action: Mapping[str, Any], user_id: int) -> str:
    return _serializer().dumps({"user_id": user_id, "action": dict(action), "nonce": secrets.token_hex(8)})


async def _choose_company(action: dict[str, Any]) -> str | None:
    """Fill in the new ticket's company; return a question when it isn't clear."""

    from app.services.agent_lookups import match_company

    wanted = action["company"]
    if not wanted:
        return "Which company is the new ticket for?"
    companies = {int(row["id"]): str(row.get("name") or "") for row in await companies_repo.list_companies()}
    matches = match_company(wanted, companies)
    if not matches:
        return f"I couldn't find a company called {wanted}. Which company is the new ticket for?"
    if len(matches) > 1:
        return f"Which company do you mean: {', '.join(companies[key] for key in matches[:5])}?"
    action["company_id"] = matches[0]
    action["company"] = companies[matches[0]]
    return None


async def propose(query: str, user: Mapping[str, Any], *, ticket_ids: Sequence[int]) -> list[dict[str, Any]]:
    """Signed, previewed actions for the request; empty when none apply."""

    return (await plan(query, user, ticket_ids=ticket_ids))["actions"]


async def plan(query: str, user: Mapping[str, Any], *, ticket_ids: Sequence[int]) -> Plan:
    """The actions the request asks for, or the one question that is in the way."""

    nothing: Plan = {"actions": [], "question": None}
    creating = bool(_CREATE.search(query or ""))
    if not looks_like_action(query) or not await is_technician(user):
        return nothing
    if not ticket_ids and not creating:
        return {"actions": [], "question": WHICH_TICKET} if _ORDER.search(query) else nothing
    tickets: dict[int, Mapping[str, Any]] = {}
    for ticket_id in list(ticket_ids)[:5]:
        ticket = await tickets_repo.get_ticket(int(ticket_id))
        if ticket and await ai_consent.is_ai_allowed_for_ticket(ticket):
            tickets[int(ticket_id)] = ticket
    if not tickets and not creating:
        return nothing
    choices = await _choices()
    record = UntrustedRecord(
        "request", "technician request", {"text": str(query)[:1000]},
        "Use only to decide which ticket actions the technician asked for",
    )
    optional_text = {"type": ["string", "null"]}
    optional_number = {"type": ["integer", "null"]}
    action_shape = ai_json.shape(
        type=ai_json.one_of(ACTION_TYPES),
        ticket_id=ai_json.one_of(tickets, optional=True) if tickets else {"type": "null"},
        status=ai_json.one_of(sorted(choices["statuses"]), optional=True),
        priority=ai_json.one_of(PRIORITIES, optional=True),
        category=optional_text,
        technician_id=optional_number,
        minutes=optional_number,
        date=optional_text,
        subject=optional_text,
        company=optional_text,
        text=optional_text,
    )
    try:
        _, found = await ai_json.ask(
            {
                "prompt": build_action_prompt(record, tickets, choices),
                "temperature": 0.0,
                "max_tokens": 1200,
                "usage_feature": FEATURE,
            },
            lambda response: parse_plan(response, set(tickets), choices),
            schema=ai_json.shape(actions={"type": "array", "items": action_shape}, question=optional_text),
        )
    except ai_json.InvalidAnswer as exc:
        log_error("Agent returned invalid ticket actions", error=str(exc))
        return nothing
    if not found:
        return nothing
    user_id = int(user["id"])
    question = found["question"]
    proposals = []
    for action in found["actions"]:
        if action["type"] == "create_ticket":
            unclear = await _choose_company(action)
            if unclear:
                question = question or unclear
                continue
        proposals.append(
            {
                "type": action["type"],
                "label": ACTION_LABELS[action["type"]],
                "ticket_id": action["ticket_id"],
                "preview": describe(action, tickets.get(action["ticket_id"] or 0, {}), choices),
                "token": sign(action, user_id),
            }
        )
    return {"actions": proposals, "question": question}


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
    if action.get("type") == "create_ticket":
        return await _create_ticket(token, action, user)
    ticket_id = _whole_number(action.get("ticket_id")) or 0
    ticket = await tickets_repo.get_ticket(ticket_id)
    if not ticket:
        raise ActionError("ticket_gone")
    choices = await _choices()
    checked = _valid_action(action, {ticket_id}, choices)
    if checked is None:
        raise ActionError("invalid")
    tickets_service = _tickets_service()
    kind = checked["type"]
    if kind in ("add_note", "send_reply", "log_time"):
        if ticket.get("xero_invoice_number"):
            raise ActionError("billed")
        if tickets_service.reply_assignment_error(ticket, is_internal=kind != "send_reply"):
            raise ActionError("needs_people")
    _claim(token)
    user_id = int(user["id"])
    before: dict[str, Any] = {}
    after: dict[str, Any] = {}
    reply = None
    if kind in ("add_note", "send_reply"):
        reply = await tickets_repo.create_reply(
            ticket_id=ticket_id, author_id=user_id, body=_note_html(checked["text"]),
            is_internal=kind == "add_note",
        )
        after["note" if kind == "add_note" else "reply"] = True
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
    elif kind == "add_task":
        await ticket_tasks_repo.create_task(ticket_id=ticket_id, task_name=checked["text"])
        after["task"] = checked["text"]
    elif kind == "set_status":
        before["status"] = ticket.get("status")
        await tickets_repo.set_ticket_status(ticket_id, checked["status"])
        after["status"] = checked["status"]
        if checked["status"] in {"resolved", "closed"}:
            await tickets_service.refresh_ticket_resolution_steps(ticket_id)
    elif kind in ("assign_to_me", "assign_to"):
        assignee = user_id if kind == "assign_to_me" else int(checked["technician_id"])
        if not await membership_repo.user_has_role_permission(
            assignee, tickets_service.TICKET_ASSIGNEE_PERMISSION_KEY
        ):
            raise ActionError("not_assignable" if kind == "assign_to_me" else "person_not_assignable")
        before["assigned_user_id"] = ticket.get("assigned_user_id")
        await tickets_repo.update_ticket(ticket_id, assigned_user_id=assignee)
        after["assigned_user_id"] = assignee
    else:
        name, value = {
            "set_priority": lambda: ("priority", checked["priority"]),
            "set_category": lambda: ("category", checked["category"]),
            "set_review_date": lambda: ("review_date", date.fromisoformat(checked["date"])),
        }[kind]()
        before[name] = _plain(ticket.get(name))
        await tickets_repo.update_ticket(ticket_id, **{name: value})
        after[name] = _plain(value)
    tickets_service.schedule_ticket_ai_refresh(ticket_id)
    await tickets_service.broadcast_ticket_event(
        action="reply" if kind == "send_reply" else "updated", ticket_id=ticket_id
    )
    await tickets_service.emit_ticket_updated_event(
        ticket_id, actor_type="technician", actor=user, reply=reply
    )
    if "assigned_user_id" in after:
        await tickets_service.emit_ticket_assigned_event(
            ticket_id, before=before["assigned_user_id"], after=after["assigned_user_id"],
            actor_type="technician", actor=user,
        )
    if "status" in after:
        await tickets_service.emit_ticket_closed_event(
            ticket_id, before=before["status"], after=after["status"], actor_type="technician", actor=user
        )
    if kind == "send_reply":
        await tickets_service.emit_ticket_replied_event(
            ticket_id, actor_type="technician", actor=user, reply=reply
        )
    return {"type": kind, "ticket_id": ticket_id, "before": before, "after": after,
            "url": f"/admin/tickets/{ticket_id}"}


async def _create_ticket(token: str, action: Mapping[str, Any], user: Mapping[str, Any]) -> dict[str, Any]:
    checked = _valid_new_ticket(action)
    if checked is None or checked["company_id"] is None:
        raise ActionError("invalid")
    _claim(token)
    tickets_service = _tickets_service()
    user_id = int(user["id"])
    ticket = await tickets_service.create_ticket(
        subject=checked["subject"],
        description=_note_html(checked["text"]) if checked["text"] else None,
        requester_id=user_id,
        company_id=checked["company_id"],
        assigned_user_id=None,
        priority="normal",
        status=None,
        category=None,
        module_slug=None,
        external_reference=None,
        trigger_automations=True,
        initial_reply_author_id=user_id,
    )
    ticket_id = int(ticket["id"])
    await tickets_repo.add_watcher(ticket_id, user_id)
    tickets_service.schedule_ticket_ai_refresh(ticket_id)
    return {"type": "create_ticket", "ticket_id": ticket_id, "before": {},
            "after": {"subject": checked["subject"], "company_id": checked["company_id"]},
            "url": f"/admin/tickets/{ticket_id}"}


def _plain(value: Any) -> Any:
    return value.isoformat() if isinstance(value, date) else value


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
