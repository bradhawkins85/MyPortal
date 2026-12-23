"""Live figures for the Agent: counts and lists read from the database now.

Search finds passages of text, so it can't answer "how many tickets are open
for Acme?" or "which PCs haven't been seen for a month?". When a question
sounds like that, the configured language model (the shared AI module) picks up
to three searches from a fixed catalogue and fills in their filters. MyPortal
checks the filters, applies the user's own access and runs the searches; the
model never writes SQL and never decides what somebody may see.

* Technicians and super admins can count and list every ticket. Everyone else
  gets the tickets they asked for or watch.
* Devices and backup jobs need the matching company permission.
* A ticket whose requester opted out of AI is counted but never described.
"""

from __future__ import annotations

import re
from importlib import import_module
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Sequence

from app.core.database import db
from app.core.logging import log_error
from app.services import ai_consent, ai_json
from app.services import backup_jobs as backup_jobs_service
from app.services import service_status as service_status_service
from app.services.ai_prompt_security import UntrustedRecord, build_prompt, validate_object
from app.services.rag_retrieval import is_staff

FEATURE = "agent_lookups"
SOURCE_TYPE = "live_data"
MAX_LOOKUPS = 3
MAX_ROWS = 15
MAX_DAYS = 3650
TYPES = ("tickets", "devices", "backups", "services")
PRIORITIES = ("urgent", "high", "normal", "low")
FIELDS = (
    "status", "priority", "assigned", "company", "text", "created_within_days", "older_than_days",
    "operating_system", "not_seen_days", "warranty_within_days", "failed_only",
)
_DAY_FIELDS = ("created_within_days", "older_than_days", "not_seen_days", "warranty_within_days")
_TEXT_FIELDS = ("company", "text", "operating_system")
_CHOICES = {
    "status": ("open", "closed", "any"),
    "priority": PRIORITIES,
    "assigned": ("me", "nobody", "anyone"),
}
# A question must sound like a count, a list or a current state before the
# model is asked at all.
_INTENT = re.compile(
    r"\b(how many|number of|count|total|list|show( me)?|which|who has|any|my (open )?(tickets?|queue|devices?)|"
    r"(open|overdue|outstanding|unassigned|urgent|recent|new|oldest|failed|failing|offline|expir\w+|down)\b.*"
    r"\b(tickets?|jobs?|backups?|devices?|computers?|pcs?|laptops?|servers?|assets?|services?|warrant\w+)|"
    r"(tickets?|jobs?|backups?|devices?|computers?|pcs?|laptops?|servers?|assets?|services?|warrant\w+)\b.*"
    r"\b(open|overdue|outstanding|unassigned|urgent|failed|failing|offline|expir\w+|down))\b",
    re.IGNORECASE,
)
_SUBJECT = re.compile(
    r"\b(tickets?|jobs?|backups?|devices?|computers?|pcs?|laptops?|servers?|assets?|machines?|workstations?|"
    r"services?|warrant\w+|queue|windows|macos|outages?)\b",
    re.IGNORECASE,
)

_INSTRUCTIONS = (
    "Decide which live searches would answer the question record. Return an empty list when the "
    f"question asks how or why, or doesn't need current counts or lists. At most {MAX_LOOKUPS} "
    "searches. Set every filter the question doesn't mention to null.\n"
    "Types and their filters:\n"
    "- tickets: status (open, closed, any), priority, assigned (me = the person asking, nobody, anyone), "
    "company (a customer's name), text (words in the subject), created_within_days, older_than_days\n"
    "- devices: company, text (words in the device name), operating_system (for example Windows 10), "
    "not_seen_days (not seen for at least this many days), warranty_within_days (warranty ends within "
    "this many days)\n"
    "- backups: company, failed_only (true when asking about failures)\n"
    "- services: failed_only (true when asking what is down or degraded)"
)


@dataclass(frozen=True)
class _Scope:
    user_id: int
    super_admin: bool
    technician: bool
    # Companies the person belongs to, and those whose devices they may see.
    companies: dict[int, str] = field(default_factory=dict)
    device_company_ids: tuple[int, ...] = ()

    @property
    def sees_every_ticket(self) -> bool:
        return self.super_admin or self.technician


def looks_like_lookup(query: str) -> bool:
    return bool(_INTENT.search(query or "") and _SUBJECT.search(query or ""))


def _schema() -> dict[str, Any]:
    text = {"type": ["string", "null"]}
    number = {"type": ["integer", "null"]}
    item = ai_json.shape(
        type=ai_json.one_of(TYPES),
        **{name: ai_json.one_of(values, optional=True) for name, values in _CHOICES.items()},
        **{name: text for name in _TEXT_FIELDS},
        **{name: number for name in _DAY_FIELDS},
        failed_only={"type": ["boolean", "null"]},
    )
    return ai_json.shape(lookups={"type": "array", "items": item})


def _clean(item: Any) -> dict[str, Any]:
    if not isinstance(item, Mapping) or item.get("type") not in TYPES:
        raise ValueError(f"type must be one of {', '.join(TYPES)}")
    cleaned: dict[str, Any] = {"type": item["type"]}
    for name, allowed in _CHOICES.items():
        value = item.get(name)
        if value is not None and value not in allowed:
            raise ValueError(f"{name} must be one of {', '.join(allowed)} or null")
        cleaned[name] = value
    for name in _TEXT_FIELDS:
        value = item.get(name)
        cleaned[name] = (value.strip()[:100] or None) if isinstance(value, str) else None
    for name in _DAY_FIELDS:
        value = item.get(name)
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_DAYS):
            raise ValueError(f"{name} must be a whole number of days or null")
        cleaned[name] = value
    cleaned["failed_only"] = item.get("failed_only") is True
    return cleaned


def parse_lookups(response: Any) -> list[dict[str, Any]]:
    modules_service = import_module("app.services.modules")

    parsed = validate_object(
        modules_service._ai_response_object(response, {"lookups"}),
        {"lookups": lambda value: isinstance(value, list)},
    )
    lookups: list[dict[str, Any]] = []
    for item in parsed["lookups"][:MAX_LOOKUPS]:
        cleaned = _clean(item)
        if cleaned not in lookups:
            lookups.append(cleaned)
    return lookups


async def _choose(query: str) -> list[dict[str, Any]]:
    record = UntrustedRecord(
        "question", "portal user's question", {"text": str(query)[:1000]},
        "Use only to choose searches and their filters",
    )
    _, lookups = await ai_json.ask(
        {
            "prompt": build_prompt(
                _INSTRUCTIONS, [record], task='Return only a JSON object: {"lookups": [...]}.'
            ),
            "temperature": 0.0,
            "max_tokens": 600,
            "usage_feature": FEATURE,
        },
        parse_lookups,
        schema=_schema(),
    )
    return lookups or []


async def _scope(user: Mapping[str, Any], memberships: Sequence[Mapping[str, Any]]) -> _Scope:
    super_admin = bool(user.get("is_super_admin"))
    technician = super_admin or await is_staff(user)
    company_ids = {int(row["company_id"]) for row in memberships if row.get("company_id")}
    if technician:
        rows = await db.fetch_all("SELECT id, name FROM companies ORDER BY name")
    elif company_ids:
        marks = ", ".join(["%s"] * len(company_ids))
        rows = await db.fetch_all(
            "SELECT id, name FROM companies WHERE id IN (" + marks + ") ORDER BY name",  # nosec B608
            tuple(sorted(company_ids)),
        )
    else:
        rows = []
    return _Scope(
        user_id=int(user.get("id") or 0),
        super_admin=super_admin,
        technician=technician,
        companies={int(row["id"]): str(row.get("name") or "") for row in rows},
        device_company_ids=tuple(
            sorted(int(row["company_id"]) for row in memberships
                   if row.get("company_id") and row.get("can_manage_assets"))
        ),
    )


def match_company(name: str, companies: Mapping[int, str]) -> list[int]:
    wanted = name.casefold()
    exact = [cid for cid, label in companies.items() if label.casefold() == wanted]
    return exact or [cid for cid, label in companies.items() if wanted in label.casefold()]


def _cutoff(days: int) -> str:
    moment = datetime.now(timezone.utc) - timedelta(days=days)
    return moment.strftime("%Y-%m-%d %H:%M:%S")


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}{'' if count == 1 else 's'}"


def _day(value: Any) -> str:
    return str(value or "")[:10] or "unknown"


def _like(text: str) -> str:
    escaped = text.replace("!", "!!").replace("%", "!%").replace("_", "!_")
    return f"%{escaped}%"


def _result(
    title: str, total: int, noun: str, lines: Sequence[str], *, records: Sequence[Mapping[str, Any]] = (),
    hidden: int = 0,
) -> dict[str, Any]:
    parts = [f"Exact total right now: {_plural(total, noun)}."]
    if lines:
        shown = f"First {len(lines)}:" if total > len(lines) + hidden else "They are:"
        parts.append(shown)
        parts.extend(f"- {line}" for line in lines)
    if hidden:
        parts.append(f"{hidden} more can't be described because the requester asked not to have AI read their requests.")
    return {"title": title, "excerpt": "\n".join(parts), "records": [dict(record) for record in records]}


async def _tickets(lookup: Mapping[str, Any], scope: _Scope, company_id: int | None) -> dict[str, Any] | None:
    if scope.user_id <= 0:
        return None
    where = ["t.merged_into_ticket_id IS NULL"]
    params: list[Any] = []
    words = []
    if not scope.sees_every_ticket:
        where.append(
            "(t.requester_id = %s OR EXISTS (SELECT 1 FROM ticket_watchers w "
            "WHERE w.ticket_id = t.id AND w.user_id = %s))"
        )
        params.extend([scope.user_id, scope.user_id])
    status = lookup["status"] or "open"
    if status == "open":
        where.append("t.closed_at IS NULL AND LOWER(t.status) NOT IN ('closed', 'resolved')")
    elif status == "closed":
        where.append("(t.closed_at IS NOT NULL OR LOWER(t.status) IN ('closed', 'resolved'))")
    words.append("Tickets" if status == "any" else f"{status.title()} tickets")
    if lookup["priority"]:
        where.append("LOWER(t.priority) = %s")
        params.append(lookup["priority"])
        words.append(f"with {lookup['priority']} priority")
    if lookup["assigned"] == "me":
        where.append("t.assigned_user_id = %s")
        params.append(scope.user_id)
        words.append("assigned to the person asking")
    elif lookup["assigned"] == "nobody":
        where.append("t.assigned_user_id IS NULL")
        words.append("not assigned to anyone")
    if company_id is not None:
        where.append("t.company_id = %s")
        params.append(company_id)
        words.append(f"for {scope.companies[company_id]}")
    if lookup["text"]:
        where.append("t.subject LIKE %s ESCAPE '!'")
        params.append(_like(lookup["text"]))
        words.append(f"with “{lookup['text']}” in the subject")
    if lookup["created_within_days"] is not None:
        where.append("t.created_at >= %s")
        params.append(_cutoff(lookup["created_within_days"]))
        words.append(f"created in the last {_plural(lookup['created_within_days'], 'day')}")
    if lookup["older_than_days"] is not None:
        where.append("t.created_at < %s")
        params.append(_cutoff(lookup["older_than_days"]))
        words.append(f"created more than {_plural(lookup['older_than_days'], 'day')} ago")
    condition = " AND ".join(where)
    total = await db.fetch_one(
        "SELECT COUNT(*) AS total FROM tickets t WHERE " + condition, tuple(params)  # nosec B608
    )
    rows = await db.fetch_all(
        "SELECT t.id, t.ticket_number, t.subject, t.status, t.priority, t.created_at, t.updated_at, "
        "t.company_id, t.requester_id, t.requester_staff_id FROM tickets t WHERE "  # nosec B608
        + condition + " ORDER BY t.created_at ASC, t.id ASC LIMIT %s",
        (*params, MAX_ROWS),
    )
    lines, records, hidden = [], [], 0
    for row in rows:
        if not await ai_consent.is_ai_allowed_for_ticket(row):
            hidden += 1
            continue
        company = scope.companies.get(int(row.get("company_id") or 0))
        lines.append(
            f"[Ticket:#{row['id']}] {str(row.get('subject') or '').strip()[:120]} "
            f"({row.get('status')}, {row.get('priority')}{', ' + company if company else ''}, "
            f"created {_day(row.get('created_at'))})"
        )
        records.append(
            {
                "source_type": "tickets",
                "source_id": int(row["id"]),
                "title": row.get("subject"),
                "excerpt": f"{row.get('status')}, {row.get('priority')} priority",
                "metadata": {"status": row.get("status"), "priority": row.get("priority"),
                             "company_id": row.get("company_id")},
            }
        )
    return _result(" ".join(words), int((total or {}).get("total") or 0), "ticket", lines,
                   records=records, hidden=hidden)


async def _devices(lookup: Mapping[str, Any], scope: _Scope, company_id: int | None) -> dict[str, Any] | None:
    where = ["a.archived_at IS NULL"]
    params: list[Any] = []
    words = ["Devices"]
    if not scope.super_admin:
        if not scope.device_company_ids:
            return None
        marks = ", ".join(["%s"] * len(scope.device_company_ids))
        where.append("a.company_id IN (" + marks + ")")
        params.extend(scope.device_company_ids)
        if not scope.technician:
            where.append("a.customer_visible = 1")
    if company_id is not None:
        where.append("a.company_id = %s")
        params.append(company_id)
        words.append(f"for {scope.companies[company_id]}")
    if lookup["text"]:
        where.append("a.name LIKE %s ESCAPE '!'")
        params.append(_like(lookup["text"]))
        words.append(f"with “{lookup['text']}” in the name")
    if lookup["operating_system"]:
        where.append("a.os_name LIKE %s ESCAPE '!'")
        params.append(_like(lookup["operating_system"]))
        words.append(f"running {lookup['operating_system']}")
    if lookup["not_seen_days"] is not None:
        where.append("a.last_sync < %s")
        params.append(_cutoff(lookup["not_seen_days"]))
        words.append(f"not seen for {_plural(lookup['not_seen_days'], 'day')} or more")
    if lookup["warranty_within_days"] is not None:
        today = datetime.now(timezone.utc).date()
        where.append("a.warranty_end_date >= %s AND a.warranty_end_date <= %s")
        params.extend([today.isoformat(), (today + timedelta(days=lookup["warranty_within_days"])).isoformat()])
        words.append(f"whose warranty ends within {_plural(lookup['warranty_within_days'], 'day')}")
    condition = " AND ".join(where)
    total = await db.fetch_one(
        "SELECT COUNT(*) AS total FROM assets a WHERE " + condition, tuple(params)  # nosec B608
    )
    rows = await db.fetch_all(
        "SELECT a.id, a.name, a.os_name, a.last_sync, a.warranty_end_date, a.company_id FROM assets a WHERE "  # nosec B608
        + condition + " ORDER BY a.name ASC, a.id ASC LIMIT %s",
        (*params, MAX_ROWS),
    )
    lines = []
    for row in rows:
        details = [str(row["os_name"])] if row.get("os_name") else []
        company = scope.companies.get(int(row.get("company_id") or 0))
        if company:
            details.append(company)
        details.append(f"last seen {_day(row.get('last_sync'))}")
        if lookup["warranty_within_days"] is not None:
            details.append(f"warranty ends {_day(row.get('warranty_end_date'))}")
        lines.append(f"{row.get('name')} ({', '.join(details)})")
    return _result(" ".join(words), int((total or {}).get("total") or 0), "device", lines)


async def _backups(lookup: Mapping[str, Any], scope: _Scope, company_id: int | None) -> dict[str, Any] | None:
    if company_id is not None:
        company_ids: list[int | None] = [company_id]
    elif scope.super_admin:
        company_ids = [None]
    else:
        company_ids = list(scope.device_company_ids)
    if not scope.super_admin:
        company_ids = [cid for cid in company_ids if cid in scope.device_company_ids]
    if not company_ids:
        return None
    jobs = []
    for cid in company_ids:
        jobs.extend(await backup_jobs_service.list_jobs_with_latest(company_id=cid, include_inactive=False))
    title = "Backup jobs"
    if lookup["failed_only"]:
        jobs = [job for job in jobs if str(job.get("latest_status")) in ("fail", "warn")]
        title = "Backup jobs whose last run failed or had warnings"
    if company_id is not None:
        title += f" for {scope.companies[company_id]}"
    lines = [
        f"{job.get('name')} ({scope.companies.get(int(job.get('company_id') or 0)) or 'no company'}, "
        f"last result: {backup_jobs_service.status_label(job.get('latest_status'))})"
        for job in jobs[:MAX_ROWS]
    ]
    return _result(title, len(jobs), "backup job", lines)


async def _services(lookup: Mapping[str, Any], scope: _Scope, company_id: int | None) -> dict[str, Any] | None:
    if scope.technician:
        services = await service_status_service.list_services()
    else:
        found: dict[Any, dict[str, Any]] = {}
        for cid in scope.companies:
            for service in await service_status_service.list_services_for_company(cid):
                found[service.get("id")] = service
        services = list(found.values())
    title = "Monitored services"
    if lookup["failed_only"]:
        services = [service for service in services if str(service.get("status")) != "operational"]
        title = "Monitored services that are not fully working"
    lines = [
        f"{service.get('name')} ({service_status_service.describe_status(str(service.get('status')))['label']}"
        f"{': ' + str(service['status_message'])[:160] if service.get('status_message') else ''})"
        for service in services[:MAX_ROWS]
    ]
    return _result(title, len(services), "service", lines)


_RUNNERS = {"tickets": _tickets, "devices": _devices, "backups": _backups, "services": _services}


async def _run_one(lookup: Mapping[str, Any], scope: _Scope) -> dict[str, Any] | None:
    company_id = None
    if lookup["company"] and lookup["type"] != "services":
        matches = match_company(lookup["company"], scope.companies)
        if len(matches) != 1:
            names = ", ".join(scope.companies[cid] for cid in matches[:5])
            return {
                "title": "Company not clear",
                "excerpt": (
                    f"Several companies match that name: {names}. Ask which one is meant."
                    if matches
                    else "The person asking has no company with that name. Ask them to check the name."
                ),
                "records": [],
            }
        company_id = matches[0]
    return await _RUNNERS[lookup["type"]](lookup, scope, company_id)


async def run(
    query: str, user: Mapping[str, Any], *, memberships: Sequence[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """Live results as Agent evidence; empty when the question needs none."""

    if not looks_like_lookup(query):
        return []
    try:
        lookups = await _choose(query)
        if not lookups:
            return []
        scope = await _scope(user, memberships)
        results = [await _run_one(lookup, scope) for lookup in lookups]
    except ai_json.InvalidAnswer as exc:
        log_error("Agent live lookup returned an invalid answer", error=str(exc))
        return []
    except Exception as exc:  # noqa: BLE001 - the Agent can still answer from its index
        log_error("Agent live lookup failed", error=type(exc).__name__)
        return []
    checked_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    return [
        {
            "source_type": SOURCE_TYPE,
            "source_id": f"{lookup['type']}-{number}",
            "title": f"{result['title']} (checked {checked_at})",
            "excerpt": result["excerpt"],
            "records": result["records"],
            "full_excerpt": True,
            "score": 1.0,
        }
        for number, (lookup, result) in enumerate(zip(lookups, results), start=1)
        if result
    ]
