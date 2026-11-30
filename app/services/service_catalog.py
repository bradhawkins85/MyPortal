"""Service catalog: standard requests with their own form, defaults and checklist.

A request type (:mod:`app.repositories.service_catalog`) such as "New starter"
or "New laptop" has fields built one by one (:data:`FIELD_TYPES`), the new
ticket's category, priority and optional assignee, a list of tasks added to
every ticket raised from it, and optionally the company's change approval.

Customers choose a request type at ``/service-catalog`` and fill in its form;
:func:`submit` raises an ordinary ticket whose description sets out the
answers (escaped), adds the tasks and, when the request type needs approval,
assigns the company's first active change approval configuration
(:mod:`app.repositories.approval_matrix`).
"""

from __future__ import annotations

import html
import re
from datetime import date
from typing import Any, Mapping, Sequence

MAX_FIELDS = 12
MAX_TASKS = 15
MAX_OPTIONS = 50
MAX_ANSWER = 4000
FIELD_TYPES = {
    "text": "Short text",
    "textarea": "Long text",
    "select": "Choose one",
    "date": "Date",
    "checkbox": "Yes or no",
    "email": "Email address",
}
PRIORITIES = {"low": "Low", "normal": "Normal", "high": "High", "urgent": "Urgent"}


class CatalogError(Exception):
    def __init__(self, errors: dict[str, str]):
        super().__init__("; ".join(errors.values()))
        self.errors = errors


def _int(value: Any) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _key(label: str, taken: set[str]) -> str:
    base = re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_")[:40] or "field"
    key, number = base, 2
    while key in taken:
        key, number = f"{base}_{number}", number + 1
    taken.add(key)
    return key


def is_email(value: str) -> bool:
    """A plausible email address, checked without a backtracking regular expression."""

    if len(value) > 254 or any(char.isspace() for char in value) or value.count("@") != 1:
        return False
    local, domain = value.split("@")
    labels = domain.split(".")
    return bool(local) and len(labels) >= 2 and all(labels)


def _true(value: Any) -> bool:
    return str(value or "").lower() in ("1", "on", "true", "yes")


def parse_item(form: Mapping[str, Any], *, technician_ids: set[int]) -> dict[str, Any]:
    """A request type from the editor, or :class:`CatalogError`."""

    errors: dict[str, str] = {}
    name = str(form.get("name") or "").strip()
    if not name or len(name) > 255:
        errors["name"] = "Name the request, such as New starter."
    priority = str(form.get("priority") or "normal")
    if priority not in PRIORITIES:
        errors["priority"] = "Choose a priority."
    assigned = _int(form.get("assigned_user_id"))
    if assigned is not None and assigned not in technician_ids:
        errors["assigned_user_id"] = "Choose a technician, or leave it unassigned."
    fields: list[dict[str, Any]] = []
    taken: set[str] = set()
    for index in range(MAX_FIELDS):
        label = str(form.get(f"field_{index}_label") or "").strip()
        if not label:
            continue
        kind = str(form.get(f"field_{index}_type") or "text")
        if kind not in FIELD_TYPES:
            errors[f"field_{index}"] = "Choose what kind of answer this field takes."
            continue
        options = [line.strip()[:200] for line in str(form.get(f"field_{index}_options") or "").splitlines()
                   if line.strip()][:MAX_OPTIONS]
        if kind == "select" and len(options) < 2:
            errors[f"field_{index}"] = "A choice field needs at least two options, one per line."
        fields.append({"key": _key(label, taken), "label": label[:200], "type": kind,
                       "options": options if kind == "select" else [],
                       "required": _true(form.get(f"field_{index}_required")),
                       "help": str(form.get(f"field_{index}_help") or "").strip()[:300]})
    tasks = [str(form.get(f"task_{index}") or "").strip()[:255] for index in range(MAX_TASKS)]
    if errors:
        raise CatalogError(errors)
    return {
        "name": name, "description": str(form.get("description") or "").strip()[:2000] or None,
        "category": str(form.get("category") or "").strip()[:100] or None, "priority": priority,
        "assigned_user_id": assigned, "fields": fields, "tasks": [task for task in tasks if task],
        "requires_approval": _true(form.get("requires_approval")), "is_enabled": _true(form.get("is_enabled")),
        "sort_order": max(0, min(9999, _int(form.get("sort_order")) or 0)),
    }


def parse_answers(item: Mapping[str, Any], form: Mapping[str, Any]) -> dict[str, Any]:
    """The customer's answers by field key, or :class:`CatalogError`."""

    errors: dict[str, str] = {}
    answers: dict[str, Any] = {}
    for field in item.get("fields") or []:
        key, kind = field["key"], field.get("type", "text")
        raw = form.get(f"answer_{key}")
        if kind == "checkbox":
            answers[key] = _true(raw)
            continue
        value = str(raw or "").strip()[:MAX_ANSWER]
        if not value:
            if field.get("required"):
                errors[key] = f"{field['label']} is required."
            answers[key] = ""
            continue
        if kind == "select" and value not in (field.get("options") or []):
            errors[key] = f"Choose one of the options for {field['label']}."
        elif kind == "date":
            try:
                date.fromisoformat(value)
            except ValueError:
                errors[key] = f"Enter {field['label']} as a date."
        elif kind == "email" and not is_email(value):
            errors[key] = f"Enter a valid email address for {field['label']}."
        elif kind != "textarea":
            value = " ".join(value.split())[:500]
        answers[key] = value
    if errors:
        raise CatalogError(errors)
    return answers


def subject_for(item: Mapping[str, Any], answers: Mapping[str, Any]) -> str:
    """The request type's name, then the first short answer, such as "New starter: Sam Lee"."""

    first = next((str(answers.get(field["key"]) or "") for field in item.get("fields") or []
                  if field.get("type") in ("text", "email", "select", "date") and answers.get(field["key"])), "")
    return (f"{item['name']}: {first}" if first else str(item["name"]))[:255]


def ticket_body(item: Mapping[str, Any], answers: Mapping[str, Any]) -> str:
    """The answers as escaped HTML for the ticket description."""

    rows = []
    for field in item.get("fields") or []:
        value = answers.get(field["key"])
        if field.get("type") == "checkbox":
            shown = "Yes" if value else "No"
        else:
            shown = html.escape(str(value or "—")).replace("\n", "<br>")
        rows.append(f"<tr><th scope=\"row\">{html.escape(field['label'])}</th><td>{shown}</td></tr>")
    intro = f"<p>Requested through the service catalog: <strong>{html.escape(str(item['name']))}</strong>.</p>"
    return intro + (f"<table><tbody>{''.join(rows)}</tbody></table>" if rows else "")


async def submit(item: Mapping[str, Any], answers: Mapping[str, Any], *, user: Mapping[str, Any],
                 company_id: int) -> dict[str, Any]:
    """Raise the request's ticket with its tasks and approval. Returns the ticket."""

    from app.repositories import approval_matrix as approval_repo
    from app.repositories import ticket_tasks as tasks_repo
    from app.repositories import tickets as tickets_repo
    from app.services import tickets as tickets_service

    requester_id = int(user["id"])
    status_value = await tickets_service.resolve_status_or_default(None)
    ticket = await tickets_service.create_ticket(
        subject=subject_for(item, answers), description=ticket_body(item, answers), requester_id=requester_id,
        company_id=company_id, assigned_user_id=item.get("assigned_user_id"), priority=item.get("priority") or "normal",
        status=status_value, category=item.get("category"), module_slug=None,
        external_reference=f"service-catalog:{int(item['id'])}", trigger_automations=True,
        initial_reply_author_id=requester_id,
    )
    ticket_id = int(ticket["id"])
    await tickets_repo.add_watcher(ticket_id, requester_id)
    for order, task in enumerate(item.get("tasks") or []):
        await tasks_repo.create_task(ticket_id=ticket_id, task_name=task, sort_order=order)
    if item.get("requires_approval"):
        configurations = await approval_repo.list_configurations(company_id, workflow_type="change")
        if configurations:
            await approval_repo.assign_to_ticket(ticket_id=ticket_id, configuration_id=int(configurations[0]["id"]))
    tickets_service.schedule_ticket_ai_refresh(ticket_id)
    return ticket


def editor_rows(item: Mapping[str, Any] | None) -> dict[str, Any]:
    """The editor's fixed rows of fields and tasks, filled from a saved request type."""

    fields = list((item or {}).get("fields") or [])
    tasks = list((item or {}).get("tasks") or [])
    return {
        "fields": fields + [{} for _ in range(MAX_FIELDS - len(fields))],
        "tasks": tasks + ["" for _ in range(MAX_TASKS - len(tasks))],
    }


def posted_item(form: Any, item_id: int | None) -> dict[str, Any]:
    """The editor as posted, to show it again with errors."""

    fields: list[dict[str, Any]] = []
    for index in range(MAX_FIELDS):
        label = str(form.get(f"field_{index}_label") or "")
        fields.append({"label": label, "type": form.get(f"field_{index}_type") or "text",
                       "options": str(form.get(f"field_{index}_options") or "").splitlines(),
                       "required": _true(form.get(f"field_{index}_required")),
                       "help": form.get(f"field_{index}_help") or ""} if label else {})
    return {"id": item_id, "name": form.get("name") or "", "description": form.get("description") or "",
            "category": form.get("category") or "", "priority": form.get("priority") or "normal",
            "assigned_user_id": _int(form.get("assigned_user_id")), "requires_approval": _true(form.get("requires_approval")),
            "is_enabled": _true(form.get("is_enabled")), "sort_order": form.get("sort_order") or 0,
            "rows": {"fields": fields, "tasks": [form.get(f"task_{index}") or "" for index in range(MAX_TASKS)]}}


def summary_chips(item: Mapping[str, Any]) -> list[str]:
    chips = [f"{len(item.get('fields') or [])} field{'s' if len(item.get('fields') or []) != 1 else ''}"]
    if item.get("tasks"):
        chips.append(f"{len(item['tasks'])} task{'s' if len(item['tasks']) != 1 else ''}")
    chips.append(f"{PRIORITIES.get(item.get('priority') or 'normal', 'Normal')} priority")
    if item.get("category"):
        chips.append(f"Category: {item['category']}")
    if item.get("requires_approval"):
        chips.append("Needs approval")
    if item.get("assigned_email"):
        chips.append(f"Assigned to {item['assigned_email']}")
    return chips


__all__: Sequence[str] = ("parse_item", "parse_answers", "submit", "ticket_body", "subject_for", "CatalogError")
