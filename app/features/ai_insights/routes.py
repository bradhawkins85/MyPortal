"""Routes for AI Insights (:mod:`app.services.ai_insights`)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from app.api.dependencies.auth import require_helpdesk_technician, require_super_admin
from app.repositories import ai_insights as repo
from app.repositories import companies as companies_repo
from app.security.flash import flash_redirect
from app.services import ai_insights, ai_options, ai_outcomes
from app.services import audit as audit_service
from app.services import tickets as tickets_service

router = APIRouter(tags=["AI Insights"])
PAGE_PATH = "/admin/ai-insights"
# A report still "working" after this long belongs to a process that stopped.
STALLED_SECONDS = 1800
_PRIORITY = {"high": "high", "medium": "normal", "low": "low"}


class ReportRequest(BaseModel):
    report: str = Field(description="The report's key, from GET /api/ai-insights")
    subject_id: int | None = Field(default=None, description="The company or ticket the report is about")
    request: str = Field(default="", max_length=4000, description="What you want, for reports that ask")


class OptionsUpdate(BaseModel):
    values: dict[str, Any] = Field(description="Option key to its new value; keys left out do not change")


def _main():
    from app import main as main_module

    return main_module


async def _page_user(request: Request) -> tuple[dict[str, Any] | None, Any]:
    user, redirect = await _main()._require_helpdesk_page(request)
    return (None, redirect) if redirect else (user, None)


def _reports_for(user: dict[str, Any]) -> list[ai_insights.Report]:
    return [report for report in ai_insights.REPORTS.values() if user.get("is_super_admin") or not report.super_admin_only]


def _allowed_report(key: str, user: dict[str, Any]) -> ai_insights.Report:
    report = ai_insights.REPORTS.get(key)
    if report is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "There is no such report")
    if report.super_admin_only and not user.get("is_super_admin"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only super admins can use this report")
    return report


async def _allowed_insight(insight_id: int, user: dict[str, Any]) -> dict[str, Any]:
    insight = await repo.get(insight_id)
    if not insight or not ai_insights.may_see(insight, user):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "There is no such report")
    return _checked(insight)


def _checked(insight: dict[str, Any]) -> dict[str, Any]:
    from app.services.ai_insights.common import as_datetime, now

    created = as_datetime(insight.get("created_at"))
    if insight["status"] == "working" and created and (now() - created).total_seconds() > STALLED_SECONDS:
        return {**insight, "status": "failed", "error": "This report stopped before it was finished. Write it again."}
    return insight


def _public(insight: dict[str, Any]) -> dict[str, Any]:
    made = {key: value.isoformat() + "Z" if isinstance(value, datetime) else value for key, value in insight.items()
            if key not in {"request_text", "for_user_id"}}
    if made.get("content") == {}:
        made.pop("content")
    return made


async def _visible(user: dict[str, Any], limit: int = 200) -> list[dict[str, Any]]:
    return [_checked(row) for row in await repo.recent(limit=limit) if ai_insights.may_see(row, user)]


@router.get(PAGE_PATH, response_class=HTMLResponse, summary="AI Insights")
async def insights_page(request: Request):
    user, redirect = await _page_user(request)
    if redirect:
        return redirect
    recent = await _visible(user)
    latest: dict[str, dict[str, Any]] = {}
    for insight in recent:
        latest.setdefault(insight["report_key"], insight)
    groups: dict[str, list[ai_insights.Report]] = {group: [] for group in ai_insights.GROUPS}
    for report in _reports_for(user):
        if report.scope != "ticket":
            groups.setdefault(report.group, []).append(report)
    is_admin = bool(user.get("is_super_admin"))
    return await _main()._render_template(
        "ai_insights/index.html", request, user,
        extra={
            "title": "AI Insights", "groups": groups, "latest": latest, "recent": recent[:60],
            "reports": ai_insights.REPORTS, "companies": await companies_repo.list_companies(),
            "ai_options": ai_options.OPTIONS if is_admin else (),
            "ai_option_values": await ai_options.values() if is_admin else {},
            "outcomes": [row for row in await ai_outcomes.summary() if row["total"]] if is_admin else [],
        },
    )


@router.post(f"{PAGE_PATH}/run", summary="Write a report")
async def run_report(request: Request):
    user, redirect = await _page_user(request)
    if redirect:
        return redirect
    form = await request.form()
    report = _allowed_report(str(form.get("report") or request.query_params.get("report") or ""), user)
    subject = str(form.get("subject_id") or request.query_params.get("subject_id") or "")
    try:
        insight_id = await ai_insights.start(
            report.key, user=user, subject_id=int(subject) if subject.isdigit() else None, request=str(form.get("request") or ""))
    except ai_insights.InsightError as exc:
        return flash_redirect(PAGE_PATH, str(exc), "error")
    await audit_service.record(action="ai_insight.create", request=request, user_id=int(user["id"]), entity_type="ai_insight",
                               entity_id=insight_id, metadata={"report": report.key, "subject_id": subject or None})
    return flash_redirect(f"{PAGE_PATH}/{insight_id}", f"Writing \u201c{report.label}\u201d. This page updates when it is ready.", "info")


@router.post(f"{PAGE_PATH}/options", summary="Save what the AI may do by itself")
async def save_options(request: Request):
    user, redirect = await _page_user(request)
    if redirect:
        return redirect
    if not user.get("is_super_admin"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only super admins change the AI options")
    form = await request.form()
    chosen = {option.key: form.getlist(option.key) if option.choices else form.get(option.key) == "1" for option in ai_options.OPTIONS}
    await _store_options(request, user, chosen)
    return flash_redirect(f"{PAGE_PATH}#ai-insights-options", "AI options saved.", "success")


async def _store_options(request: Request, user: dict[str, Any], chosen: dict[str, Any]) -> dict[str, Any]:
    before = await ai_options.values()
    after = await ai_options.save(chosen, user_id=int(user["id"]))
    await audit_service.record(action="ai_options.update", request=request, user_id=int(user["id"]), entity_type="ai_options",
                               before=before, after=after)
    return after


@router.get(f"{PAGE_PATH}/{{insight_id:int}}", response_class=HTMLResponse, summary="An AI report")
async def insight_page(insight_id: int, request: Request):
    user, redirect = await _page_user(request)
    if redirect:
        return redirect
    insight = await _allowed_insight(insight_id, user)
    report = ai_insights.REPORTS[insight["report_key"]]
    findings = list(enumerate(insight["content"].get("findings") or []))
    return await _main()._render_template(
        "ai_insights/detail.html", request, user,
        extra={
            "title": insight["title"], "insight": insight, "report": report,
            "sections": [(section, [item for item in findings if item[1]["section"] == section.key]) for section in report.sections],
            "finding_count": len(findings),
            "can_delete": bool(user.get("is_super_admin")) or insight.get("created_by") == user.get("id"),
        },
    )


@router.post(f"{PAGE_PATH}/{{insight_id:int}}/findings/{{number:int}}/ticket", summary="Make a finding into a ticket")
async def finding_to_ticket(insight_id: int, number: int, request: Request):
    user, redirect = await _page_user(request)
    if redirect:
        return redirect
    insight = await _allowed_insight(insight_id, user)
    findings = insight["content"].get("findings") or []
    report = ai_insights.REPORTS[insight["report_key"]]
    if not report.makes_tickets or number >= len(findings):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "There is no such finding")
    finding = findings[number]
    if finding.get("ticket_id"):
        return flash_redirect(f"{PAGE_PATH}/{insight_id}", "This finding already has a ticket.", "info")
    lines = [finding["detail"], "", "Based on:", *(f"- {source['label']}" for source in finding["sources"]),
             "", f"Created from the AI report \u201c{insight['title']}\u201d. Check it before acting."]
    ticket = await tickets_service.create_ticket(
        subject=finding["title"], description="\n".join(lines), requester_id=None,
        company_id=finding.get("company_id") or insight.get("company_id"), assigned_user_id=None,
        priority=_PRIORITY[finding["importance"]], status=None, category=None, module_slug="ai_insights", external_reference=None,
    )
    finding["ticket_id"] = int(ticket["id"])
    await repo.save_content(insight_id, insight["content"])
    await audit_service.record(action="ai_insight.ticket", request=request, user_id=int(user["id"]), entity_type="ticket",
                               entity_id=int(ticket["id"]), metadata={"ai_insight_id": insight_id, "finding": number})
    return flash_redirect(f"{PAGE_PATH}/{insight_id}", f"Ticket #{ticket.get('ticket_number') or ticket['id']} created.", "success")


@router.post(f"{PAGE_PATH}/{{insight_id:int}}/delete", summary="Delete an AI report")
async def delete_insight(insight_id: int, request: Request):
    user, redirect = await _page_user(request)
    if redirect:
        return redirect
    insight = await _allowed_insight(insight_id, user)
    if not user.get("is_super_admin") and insight.get("created_by") != user.get("id"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only super admins delete other people's reports")
    await repo.delete(insight_id)
    await audit_service.record(action="ai_insight.delete", request=request, user_id=int(user["id"]), entity_type="ai_insight",
                               entity_id=insight_id, before={"title": insight["title"]})
    return flash_redirect(PAGE_PATH, "Report deleted.", "success")


@router.get("/api/ai-insights", summary="AI reports: the kinds you can ask for and the latest ones")
async def api_list(user: dict = Depends(require_helpdesk_technician)):
    return {
        "reports": [{"key": report.key, "label": report.label, "description": report.description, "about": report.scope,
                     "asks_for": report.request_label or None} for report in _reports_for(user)],
        "recent": [_public(row) for row in await _visible(user, 100)],
    }


@router.post("/api/ai-insights", status_code=status.HTTP_202_ACCEPTED, summary="Write a report in the background")
async def api_create(payload: ReportRequest, request: Request, user: dict = Depends(require_helpdesk_technician)):
    report = _allowed_report(payload.report, user)
    try:
        insight_id = await ai_insights.start(report.key, user=user, subject_id=payload.subject_id, request=payload.request)
    except ai_insights.InsightError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    await audit_service.record(action="ai_insight.create", request=request, user_id=int(user["id"]), entity_type="ai_insight",
                               entity_id=insight_id, metadata={"report": report.key, "subject_id": payload.subject_id})
    return {"id": insight_id, "status": "working"}


@router.get("/api/ai-insights/options", summary="What the AI may do by itself")
async def api_options(_: dict = Depends(require_super_admin)):
    values = await ai_options.values()
    return [{"key": option.key, "label": option.label, "help": option.help, "value": values[option.key],
             "choices": [key for key, _ in option.choices] or None} for option in ai_options.OPTIONS]


@router.put("/api/ai-insights/options", summary="Change what the AI may do by itself")
async def api_save_options(payload: OptionsUpdate, request: Request, user: dict = Depends(require_super_admin)):
    unknown = set(payload.values) - {option.key for option in ai_options.OPTIONS}
    if unknown:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Unknown option: " + ", ".join(sorted(unknown)))
    return await _store_options(request, user, payload.values)


@router.get("/api/ai-insights/{insight_id:int}", summary="An AI report")
async def api_get(insight_id: int, user: dict = Depends(require_helpdesk_technician)):
    return _public(await _allowed_insight(insight_id, user))
