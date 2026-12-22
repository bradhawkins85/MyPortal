"""How an AI report is made.

A report gathers records and works out its own figures from the database. The
model only explains what it was given: it writes a short summary and findings,
each naming the records it came from. Records are passed as untrusted data
(:mod:`app.services.ai_prompt_security`); a finding that names no record it was
given is dropped, so every finding links to something a person can check.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, replace  # noqa: F401 - replace is used by callers
from typing import Any, Awaitable, Callable, Iterable, Mapping, Sequence

from app.core.logging import log_error
from app.repositories import ai_insights as repo
from app.services import ai_json
from app.services.ai_prompt_security import UntrustedRecord, fit_prompt, validate_object

FEATURE = "ai_insights"
SCOPES = ("portal", "company", "person", "ticket")
GROUPS = ("Every day", "Tickets", "Devices", "Security", "Customers", "Knowledge", "Business")
IMPORTANCE = ("high", "medium", "low")
MAX_FINDINGS = 25
MAX_PROMPT_CHARS = 24_000
MAX_REQUEST = 4000


@dataclass(frozen=True)
class Source:
    """One record the model may use and name. ``id`` is only for the caller."""

    id: str
    label: str
    provenance: str
    data: Mapping[str, Any]
    url: str | None = None
    company_id: int | None = None


@dataclass
class Evidence:
    """The most useful sources come first: the last ones are left out when there are too many."""

    figures: list[tuple[str, Any]] = field(default_factory=list)
    sources: list[Source] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Subject:
    """What a report is about: nothing, a company, a ticket or the person asking."""

    id: int | None = None
    user: Mapping[str, Any] = field(default_factory=dict)
    request: str = ""


@dataclass(frozen=True)
class Section:
    key: str
    title: str
    guide: str


@dataclass(frozen=True)
class Report:
    key: str
    label: str
    description: str
    scope: str
    group: str
    instructions: str
    sections: tuple[Section, ...]
    gather: Callable[[Subject], Awaitable[Evidence]]
    super_admin_only: bool = False
    # Shown instead of asking the model when there is nothing to look at.
    nothing: str = "There is nothing to report."
    # Asked for on the page when the person has to say what they want.
    request_label: str = ""
    # Findings can be made into a ticket.
    makes_tickets: bool = True
    # A document (a scope, a plan) may contain points that no record states.
    needs_sources: bool = True


REPORTS: dict[str, Report] = {}
_running: set[asyncio.Task[Any]] = set()


class InsightError(Exception):
    """The report can't be started; the message is for the person."""


def register(*reports: Report) -> None:
    for report in reports:
        REPORTS[report.key] = report


def may_see(insight: Mapping[str, Any], user: Mapping[str, Any]) -> bool:
    """Whether a technician may open a stored report."""

    report = REPORTS.get(str(insight.get("report_key")))
    if report is None:
        return False
    owner = insight.get("for_user_id")
    if owner is not None and int(owner) != int(user.get("id") or 0):
        return False
    return bool(user.get("is_super_admin")) or not report.super_admin_only


def _prompt(report: Report, evidence: Evidence, request: str) -> tuple[str, list[Source]]:
    names = {f"S{number}": source for number, source in enumerate(evidence.sources, start=1)}
    records = [
        UntrustedRecord(name, source.provenance, {"title": source.label, **source.data}, "Use as evidence and name it")
        for name, source in names.items()
    ]
    if evidence.figures:
        records.insert(0, UntrustedRecord(
            "figures", "figures MyPortal counted", {str(key): value for key, value in evidence.figures},
            "Use as facts; never work out other numbers",
        ))
    if request:
        records.insert(0, UntrustedRecord(
            "request", "what the technician asked for", {"text": request}, "Use to decide what the report covers",
        ))
    sections = "; ".join(f"{section.key} = {section.title}: {section.guide}" for section in report.sections)
    rule = (
        "Every finding must name at least one record (S1, S2 and so on) that shows it."
        if report.needs_sources else
        "Name the records (S1, S2 and so on) a point comes from; leave sources empty for a point none of them states, "
        "and never present such a point as a fact about the customer."
    )
    prompt, kept = fit_prompt(
        "You help an IT support provider. " + report.instructions + " Write plain English for a busy technician. "
        "Use only the records and figures given; never invent names, numbers, dates or events. " + rule + " "
        "Put the most important findings first and leave out anything routine. An empty list is a good answer when "
        f"nothing matters. At most {MAX_FINDINGS} findings. Sections: {sections}.",
        records,
        fits=lambda text: len(text) <= MAX_PROMPT_CHARS,
        drop_first=list(reversed(names)),
        task=(
            'Return only a JSON object: {"summary": string (two or three sentences), "findings": [{"section": '
            + " | ".join(f'"{section.key}"' for section in report.sections)
            + ', "title": string, "detail": string, "importance": "high" | "medium" | "low", '
            '"sources": ["S1", ...]}]}.'
        ),
    )
    used = {record.record_id for record in kept}
    return prompt, [source for name, source in names.items() if name in used]


def _text(value: Any) -> bool:
    return isinstance(value, str)


def parse(response: Any, report: Report, sources: Sequence[Source]) -> dict[str, Any]:
    from app.services import modules as modules_service

    names = {f"S{number}": source for number, source in enumerate(sources, start=1)}
    parsed = validate_object(
        modules_service._ai_response_object(response, {"summary", "findings"}),
        {"summary": lambda value: _text(value) and bool(value.strip()), "findings": lambda value: isinstance(value, list)},
    )
    sections = {section.key for section in report.sections}
    findings = []
    for item in parsed["findings"][:MAX_FINDINGS]:
        if not isinstance(item, Mapping) or not all(_text(item.get(key)) for key in ("section", "title", "detail")):
            raise ValueError("Each finding needs a section, title and detail")
        if item["section"] not in sections:
            raise ValueError(f"Unknown section: {item['section'][:40]}")
        named = item.get("sources") if isinstance(item.get("sources"), list) else []
        used = [names[name] for name in dict.fromkeys(str(value).strip("[] ") for value in named) if name in names]
        if (report.needs_sources and not used) or not item["title"].strip():
            continue
        companies = {source.company_id for source in used if source.company_id is not None}
        findings.append({
            "section": item["section"],
            "title": item["title"].strip()[:200],
            "detail": item["detail"].strip()[:2000],
            "importance": item.get("importance") if item.get("importance") in IMPORTANCE else "medium",
            "sources": [{"id": source.id, "label": source.label, "url": source.url} for source in used],
            "company_id": next(iter(companies)) if len(companies) == 1 else None,
        })
    findings.sort(key=lambda finding: IMPORTANCE.index(finding["importance"]))
    return {"summary": parsed["summary"].strip()[:3000], "findings": findings}


def _schema(report: Report) -> dict[str, Any]:
    finding = ai_json.shape(
        section=ai_json.one_of([section.key for section in report.sections]),
        title=ai_json.STRING, detail=ai_json.STRING, importance=ai_json.one_of(IMPORTANCE), sources=ai_json.STRINGS,
    )
    return ai_json.shape(summary=ai_json.STRING, findings={"type": "array", "items": finding})


async def write(report: Report, subject: Subject, *, someone_waits: bool = True) -> tuple[str, dict[str, Any], str | None, str | None]:
    """Return ``(status, content, error, model)``."""

    try:
        evidence = await report.gather(subject)
    except InsightError as exc:
        return "failed", {}, str(exc), None
    except Exception as exc:
        log_error("AI report could not gather its records", report=report.key, error=str(exc))
        return "failed", {}, "MyPortal could not read the records for this report.", None
    content: dict[str, Any] = {
        "figures": [[label, value] for label, value in evidence.figures],
        "notes": list(evidence.notes), "summary": "", "findings": [],
    }
    if not evidence.sources and (report.needs_sources or not subject.request):
        return "ready", {**content, "summary": report.nothing}, None, None
    prompt, used = _prompt(report, evidence, subject.request)
    if len(used) < len(evidence.sources):
        missing = len(evidence.sources) - len(used)
        content["notes"].append(f"{missing} of {len(evidence.sources)} records were left out because there were too many.")
    try:
        result, answer = await ai_json.ask(
            {"prompt": prompt, "temperature": 0.2, "max_tokens": 4000, "usage_feature": FEATURE, "interactive": someone_waits},
            lambda response: parse(response, report, used),
            schema=_schema(report),
        )
    except ai_json.InvalidAnswer:
        return "failed", content, "The AI model returned an answer that could not be used. Try again.", None
    except Exception as exc:
        log_error("AI report could not be written", report=report.key, error=str(exc))
        return "failed", content, "The AI model could not be reached.", None
    model = str(result.get("model") or "") or None
    if answer is None:
        paused = result.get("status") == "skipped" and result.get("reason")
        return "failed", content, str(paused or "The AI model could not write this report."), model
    return "ready", {**content, **answer}, None, model


async def create(
    report_key: str, *, user: Mapping[str, Any] | None, subject_id: int | None = None, company_id: int | None = None,
    title: str = "", request: str = "",
) -> int:
    report = REPORTS[report_key]
    user_id = int(user["id"]) if user and user.get("id") else None
    return await repo.create(
        report_key=report_key, title=title or report.label, subject_id=subject_id, company_id=company_id,
        for_user_id=user_id if report.scope == "person" else None,
        request_text=request.strip()[:MAX_REQUEST] or None, user_id=user_id,
    )


async def run(insight_id: int, *, user: Mapping[str, Any] | None = None) -> dict[str, Any] | None:
    """Write a stored report and return it."""

    insight = await repo.get(insight_id)
    report = REPORTS.get(str((insight or {}).get("report_key")))
    if not insight or report is None:
        return None
    subject = Subject(
        id=insight.get("subject_id"), user=user or {"id": insight.get("for_user_id") or insight.get("created_by")},
        request=str(insight.get("request_text") or ""),
    )
    status, content, error, model = await write(report, subject, someone_waits=insight.get("created_by") is not None)
    await repo.finish(insight_id, status=status, content=content, error=error, model=model)
    return await repo.get(insight_id)


async def subject_details(report: Report, subject_id: int | None) -> tuple[int | None, str]:
    """The company a report belongs to and its title; raise when the subject is missing."""

    if report.scope in ("portal", "person"):
        return None, report.label
    if not subject_id:
        raise InsightError("Choose a company." if report.scope == "company" else "Open this from a ticket.")
    if report.scope == "company":
        from app.repositories import companies as companies_repo

        company = await companies_repo.get_company_by_id(subject_id)
        if not company:
            raise InsightError("That company does not exist.")
        return subject_id, f"{report.label}: {company.get('name')}"
    from app.repositories import tickets as tickets_repo
    from app.services import ai_consent

    ticket = await tickets_repo.get_ticket(subject_id)
    if not ticket:
        raise InsightError("That ticket does not exist.")
    if not await ai_consent.is_ai_allowed_for_ticket(ticket):
        raise InsightError("The requester asked not to have their requests processed by AI.")
    return ticket.get("company_id"), f"{report.label}: #{ticket.get('ticket_number') or subject_id}"


async def start(
    report_key: str, *, user: Mapping[str, Any], subject_id: int | None = None, request: str = ""
) -> int:
    """Create a report and write it in the background."""

    report = REPORTS[report_key]
    company_id, title = await subject_details(report, subject_id)
    if report.request_label and not request.strip():
        raise InsightError(f"Fill in \u201c{report.request_label}\u201d first.")
    insight_id = await create(
        report_key, user=user, subject_id=subject_id if company_id is not None or report.scope == "ticket" else None,
        company_id=company_id, title=title, request=request,
    )

    async def _write() -> None:
        try:
            await run(insight_id, user=user)
        except Exception as exc:
            log_error("AI report stopped", insight_id=insight_id, error=str(exc))
            await repo.finish(insight_id, status="failed", content={}, error="This report stopped before it was finished.")

    task = asyncio.create_task(_write())
    _running.add(task)
    task.add_done_callback(_running.discard)
    return insight_id


def text(value: Any, limit: int = 300) -> str:
    """Record text for a prompt: no markup, quoted history or signatures."""

    from app.services import modules as modules_service

    return modules_service._ai_prompt_ticket_text(value, limit=limit).strip()


def day(value: Any) -> str:
    return str(value or "")[:16].replace("T", " ")


def compact(values: Mapping[str, Any]) -> dict[str, Any]:
    """Leave out empty values, which only make the prompt longer."""

    return {key: value for key, value in values.items() if value not in (None, "", [], {})}


async def without_opted_out(rows: Iterable[Mapping[str, Any]], key: str = "requester_id") -> list[Mapping[str, Any]]:
    from app.services import ai_consent

    rows = list(rows)
    blocked = await ai_consent.opted_out_user_ids(row.get(key) for row in rows)
    return [row for row in rows if row.get(key) is None or int(row[key]) not in blocked]
