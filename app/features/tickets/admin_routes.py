"""Admin ticket routes for the ``tickets`` feature pack.

Mirrors the routes that used to live in ``app/main.py``:

* ``GET  /admin/tickets``
* ``GET  /admin/tickets/{ticket_id}``
* ``POST /admin/tickets``
* ``POST /admin/tickets/{ticket_id}/status``
* ``POST /admin/tickets/statuses``
* ``POST /admin/tickets/labour-types``
* ``POST /admin/tickets/{ticket_id}/description``
* ``POST /admin/tickets/{ticket_id}/description/replace``
* ``POST /admin/tickets/{ticket_id}/details``
* ``POST /admin/tickets/{ticket_id}/ai/reprocess``
* ``POST /admin/tickets/{ticket_id}/delete``
* ``POST /admin/tickets/bulk-delete``
* ``POST /admin/tickets/bulk-edit``
* ``POST /admin/tickets/{ticket_id}/replies``
* ``POST /admin/tickets/canned-responses``
* ``POST /admin/tickets/{ticket_id}/suggest-reply``
* ``POST /admin/tickets/{ticket_id}/rewrite``
* ``POST /admin/tickets/{ticket_id}/replies/{reply_id}/translate``
* ``POST /admin/tickets/{ticket_id}/triage/apply``
* ``POST /admin/tickets/{ticket_id}/triage/dismiss``
* ``POST /admin/tickets/{ticket_id}/triage/run``
* ``POST /admin/tickets/{ticket_id}/time-entry-draft``
* ``GET /admin/tickets/at-risk``
* ``POST /admin/tickets/at-risk/sentiment``
"""

from __future__ import annotations

import base64
import re
from collections.abc import Sequence
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Literal, Mapping
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field

from app.core.database import db
from app.core.logging import log_debug, log_error, log_info
from app.features.tickets.form_helpers import get_last_form_value
from app.security.csrf import parse_csrf_form
from app.security.flash import _safe_redirect_target, flash_redirect, local_redirect
from app.repositories import assets as assets_repo
from app.repositories import automations as automation_repo
from app.services import automations as automations_service
from app.repositories import companies as company_repo
from app.repositories import company_memberships as membership_repo
from app.repositories import staff as staff_repo
from app.repositories import ticket_statuses as ticket_status_repo
from app.repositories import ticket_attachments as attachments_repo
from app.repositories import ticket_canned_responses as canned_responses_repo
from app.repositories import ticket_expenses as expenses_repo
from app.repositories import ticket_clocks as ticket_clocks_repo
from app.repositories import tickets as tickets_repo
from app.repositories import email_blocklist as email_blocklist_repo
from app.repositories import attachment_blocklist as attachment_blocklist_repo
from app.repositories import approval_matrix as approval_matrix_repo
from app.repositories import rag_index as rag_index_repo
from app.repositories import ai_quality as quality_repo
from app.repositories import rag_relationships as rag_relationship_repo
from app.services import ai_learning
from app.repositories import users as user_repo
from app.repositories import site_settings as site_settings_repo
from app.services import agent as agent_service
from app.services import ai_consent, ai_outcomes
from app.services import labour_types as labour_types_service
from app.services import ticket_attachments as attachments_service
from app.services import ticket_custom_fields as ticket_custom_fields_service
from app.repositories import ticket_custom_fields as ticket_custom_fields_repo
from app.services import rag_index as rag_index_service
from app.services import rag_retrieval
from app.services import tickets as tickets_service
from app.services import ticket_sms
from app.services.sms_gate import config as sms_gate_config
from app.services.sms_gate import ticket_replies as ticket_reply_sms
from app.services import modules as modules_service
from app.services import ticket_reply_suggestions as reply_suggestion_service
from app.services import ticket_writing
from app.services import ticket_shipment_tracking as shipment_watch_service
from app.services import message_templates as message_template_service
from app.services import unbill_tickets as unbill_tickets_service
from app.services import audit as audit_service
from app.services.sanitization import sanitize_rich_text


router = APIRouter(tags=["Tickets"])


@router.get("/admin/companies/{company_id:int}/change-approval-matrix", response_class=HTMLResponse)
async def admin_change_approval_matrix(company_id: int, request: Request):
    main_module = _main()
    current_user, redirect = await main_module._require_super_admin_page(request)
    if redirect:
        return redirect
    if not await company_repo.get_company_by_id(company_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found")
    return RedirectResponse("/admin/approvals", status_code=status.HTTP_303_SEE_OTHER)


def _approval_redirect(message: str, category: str = "success") -> RedirectResponse:
    return flash_redirect("/admin/approvals", message, category)


def _approval_form_values(form: Any) -> tuple[dict[str, Any], str | None]:
    name = str(form.get("name") or "").strip()
    description = str(form.get("description") or "").strip()[:500] or None
    values = {"name": name, "description": description, "technician_user_ids": [],
              "technical_role_ids": [], "contact_staff_ids": [], "company_roles": [],
              "job_titles": []}
    if not name or len(name) > 120:
        return values, "Enter a change type name of 120 characters or fewer."
    return values, None


@router.get("/admin/approvals", response_class=HTMLResponse)
async def admin_approvals(request: Request):
    main_module = _main()
    current_user, redirect = await main_module._require_super_admin_page(request)
    if redirect:
        return redirect
    company_id = getattr(request.state, "active_company_id", None)
    company = await company_repo.get_company_by_id(int(company_id)) if company_id else None
    configurations = []
    if company:
        configurations = await approval_matrix_repo.list_configurations(int(company_id), include_inactive=True)
    return await main_module._render_template(
        "admin/approvals.html", request, current_user,
        extra={"title": "Approvals", "company": company, "configurations": configurations,
               },
    )


@router.post("/admin/companies/{company_id:int}/change-approval-matrix", response_class=HTMLResponse)
async def admin_create_change_approval(company_id: int, request: Request):
    main_module = _main()
    current_user, redirect = await main_module._require_super_admin_page(request)
    if redirect:
        return redirect
    active_company_id = getattr(request.state, "active_company_id", None)
    if not active_company_id or int(active_company_id) != company_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Approval configurations are limited to the selected company")
    form = await parse_csrf_form(request)
    values, error = _approval_form_values(form)
    if error:
        return _approval_redirect(error, "error")
    if await approval_matrix_repo.configuration_name_exists(company_id, values["name"]):
        return _approval_redirect("An approval type with that name already exists for this company.", "error")
    await approval_matrix_repo.create_configuration(
        company_id=company_id, name=values.pop("name"), description=values.pop("description"),
        technician_user_id=int(current_user["id"]), **values,
    )
    return _approval_redirect("Approval type created.")


@router.post("/admin/approvals", response_class=HTMLResponse)
async def admin_create_approval(request: Request):
    company_id = getattr(request.state, "active_company_id", None)
    if not company_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Select a company first")
    return await admin_create_change_approval(int(company_id), request)


@router.post("/admin/approvals/{configuration_id:int}", response_class=HTMLResponse)
async def admin_update_approval(configuration_id: int, request: Request):
    main_module = _main()
    current_user, redirect = await main_module._require_super_admin_page(request)
    if redirect:
        return redirect
    company_id = getattr(request.state, "active_company_id", None)
    if not company_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Select a company first")
    form = await parse_csrf_form(request)
    values, error = _approval_form_values(form)
    if error:
        return _approval_redirect(error, "error")
    if await approval_matrix_repo.configuration_name_exists(int(company_id), values["name"], exclude_configuration_id=configuration_id):
        return _approval_redirect("An approval type with that name already exists for this company.", "error")
    updated = await approval_matrix_repo.update_configuration(
        configuration_id=configuration_id, company_id=int(company_id),
        name=values.pop("name"), description=values.pop("description"),
        technician_user_id=int(current_user["id"]), **values,
    )
    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Approval configuration not found")
    return _approval_redirect("Approval type updated.")


@router.post("/admin/approvals/{configuration_id:int}/status", response_class=HTMLResponse)
async def admin_set_approval_status(configuration_id: int, request: Request):
    main_module = _main()
    current_user, redirect = await main_module._require_super_admin_page(request)
    if redirect:
        return redirect
    company_id = getattr(request.state, "active_company_id", None)
    if not company_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Select a company first")
    form = await parse_csrf_form(request)
    is_active = str(form.get("isActive") or "").lower() == "true"
    if not await approval_matrix_repo.set_configuration_active(configuration_id, int(company_id), is_active):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Approval configuration not found")
    return _approval_redirect("Approval type activated." if is_active else "Approval type deactivated.")


@router.post("/admin/tickets/{ticket_id:int}/approval-configuration", response_class=HTMLResponse)
async def admin_assign_ticket_approval(ticket_id: int, request: Request):
    main_module = _main()
    current_user, redirect = await main_module._require_helpdesk_page(request)
    if redirect:
        return redirect
    form = await parse_csrf_form(request)
    try:
        configuration_id = int(form.get("approvalConfigurationId") or 0)
        await approval_matrix_repo.assign_to_ticket(
            ticket_id=ticket_id, configuration_id=configuration_id,
            assigned_by_user_id=int(current_user["id"]),
        )
    except (TypeError, ValueError) as exc:
        return flash_redirect(f"/admin/tickets/{ticket_id}", str(exc), "error")
    return flash_redirect(f"/admin/tickets/{ticket_id}", "Change approval requirements assigned.", "success")


@router.post("/admin/tickets/{ticket_id:int}/approvals/{decision_id:int}", response_class=HTMLResponse)
async def admin_set_ticket_approval(ticket_id: int, decision_id: int, request: Request):
    main_module = _main()
    current_user, redirect = await main_module._require_helpdesk_page(request)
    if redirect:
        return redirect
    form = await parse_csrf_form(request)
    try:
        updated = await approval_matrix_repo.set_decision(
            ticket_id=ticket_id, decision_id=decision_id,
            decision_status=str(form.get("decision") or "").lower(),
            decided_by_user_id=int(current_user["id"]),
        )
    except ValueError as exc:
        return flash_redirect(f"/admin/tickets/{ticket_id}", str(exc), "error")
    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Approval not found")
    return flash_redirect(f"/admin/tickets/{ticket_id}", "Approval decision updated.", "success")

_RELATED_STOP_WORDS = {
    "about", "after", "again", "also", "and", "are", "attachment", "attachments",
    "before", "below", "can", "cannot", "client", "customer", "description",
    "does", "error", "from", "have", "helpdesk", "internal", "issue", "known",
    "message", "messages", "need", "needs", "please", "public", "reply", "replace",
    "replacement", "request", "service", "setup", "subject", "support", "that",
    "the", "their", "there", "this", "ticket", "with", "without", "would", "you",
    "your",
}


def _main():
    from app import main as main_module

    return main_module


def _parse_mentioned_user_ids(form: Mapping[str, Any]) -> list[int]:
    raw_values: list[Any] = []
    getlist = getattr(form, "getlist", None)
    if callable(getlist):
        raw_values.extend(getlist("mentionedUserIds"))
    else:
        raw_values.append(form.get("mentionedUserIds"))
    user_ids: list[int] = []
    seen: set[int] = set()
    for raw in raw_values:
        for token in str(raw or "").replace(";", ",").split(","):
            token = token.strip()
            if not token:
                continue
            try:
                user_id = int(token)
            except (TypeError, ValueError):
                continue
            if user_id > 0 and user_id not in seen:
                seen.add(user_id)
                user_ids.append(user_id)
    return user_ids


async def _valid_mentioned_user_ids(ticket: Mapping[str, Any] | dict[str, Any], requested_ids: list[int]) -> list[int]:
    if not requested_ids:
        return []
    try:
        company_id = int(ticket.get("company_id")) if ticket.get("company_id") is not None else None
    except (TypeError, ValueError, AttributeError):
        company_id = None
    if company_id is None:
        return []
    allowed_ids: set[int] = set()
    for staff_user in await staff_repo.list_enabled_staff_users(company_id):
        try:
            user_id = int(staff_user.get("user_id")) if staff_user.get("user_id") is not None else None
        except (TypeError, ValueError):
            user_id = None
        if user_id is not None:
            allowed_ids.add(user_id)
    return [user_id for user_id in requested_ids if user_id in allowed_ids]


def _strip_external_links(text: str) -> str:
    return re.sub(r"https?://\S+|www\.\S+", " ", text or "")


def _compact_ticket_text(value: Any, *, limit: int = 700) -> str:
    sanitized = sanitize_rich_text(_strip_external_links(str(value or "")))
    text = re.sub(r"\s+", " ", sanitized.text_content).strip()
    return text[:limit]


def _ticket_related_text_parts(
    ticket: dict[str, Any],
    replies: Sequence[dict[str, Any]],
    attachments: Sequence[dict[str, Any]],
) -> list[str]:
    parts = [
        _compact_ticket_text(ticket.get("subject"), limit=220),
        _compact_ticket_text(ticket.get("description"), limit=900),
        _compact_ticket_text(ticket.get("category"), limit=120),
    ]
    parts.extend(_compact_ticket_text(reply.get("body"), limit=600) for reply in replies[-8:])
    parts.extend(
        _compact_ticket_text(attachment.get("original_filename") or attachment.get("filename"), limit=160)
        for attachment in attachments[:12]
    )
    return [part for part in parts if part]


def _related_search_terms(text_parts: Sequence[str], *, limit: int = 30) -> list[str]:
    terms: list[str] = []
    seen: set[str] = set()
    for text in text_parts:
        for token in re.findall(r"[a-z0-9][a-z0-9_.:-]{2,}", text.lower()):
            token = token.strip("._:-")
            if len(token) < 3 or token in _RELATED_STOP_WORDS or token in seen:
                continue
            seen.add(token)
            terms.append(token)
            if len(terms) >= limit:
                return terms
    return terms


def _build_related_ticket_query(
    ticket: dict[str, Any],
    replies: Sequence[dict[str, Any]],
    attachments: Sequence[dict[str, Any]],
) -> str:
    text_parts = _ticket_related_text_parts(ticket, replies, attachments)
    terms = _related_search_terms(text_parts)
    if terms:
        return " ".join(terms)[:2000]
    return " ".join(text_parts).strip()[:2000]


def _safe_related_url(url: str | None) -> str | None:
    candidate = str(url or "").strip()
    if not candidate:
        return None
    parsed = urlsplit(candidate)
    if parsed.scheme or parsed.netloc:
        return None
    if not candidate.startswith("/") or candidate.startswith("//"):
        return None
    return candidate


def _source_url(source_type: str, item: dict[str, Any]) -> str | None:
    from app.services.rag_urls import canonical_source_url

    identifier = item.get("id") or item.get("slug") or item.get("order_number")
    return canonical_source_url(
        source_type, identifier, metadata=item, supplied_url=item.get("url")
    )


def _source_relevance_score(item: dict[str, Any], search_terms: set[str]) -> int:
    if not search_terms:
        return 0
    source_text = " ".join(
        str(item.get(key) or "")
        for key in (
            "title", "subject", "name", "summary", "excerpt", "description",
            "serial_number", "os_name", "status", "order_number", "key",
        )
    ).lower()
    return sum(1 for term in search_terms if term in source_text)


def _related_items_from_agent_sources(
    sources: dict[str, Any],
    current_ticket_id: int,
    *,
    search_terms: Sequence[str] = (),
) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    meaningful_terms = {term for term in search_terms if len(term) >= 4}

    for source_type, values in sources.items():
        if source_type == "feature_packs" and isinstance(values, dict):
            iterable = [(f"feature:{slug}", item) for slug, records in values.items() for item in (records or [])]
        else:
            iterable = [(source_type, item) for item in (values or [])]
        for item_type, raw_item in iterable:
            if not isinstance(raw_item, dict):
                continue
            if item_type == "tickets":
                try:
                    if int(raw_item.get("id")) == current_ticket_id:
                        continue
                except (TypeError, ValueError):
                    continue
            if meaningful_terms and _source_relevance_score(raw_item, meaningful_terms) == 0:
                continue
            url = _source_url(item_type, raw_item)
            if not url:
                continue
            label = (
                raw_item.get("title") or raw_item.get("subject") or raw_item.get("name")
                or raw_item.get("order_number") or raw_item.get("key") or f"{item_type.title()} {raw_item.get('id', '')}"
            )
            items.append({"type": item_type, "label": str(label).strip()[:180], "url": url})
            if len(items) >= 12:
                return items
    return items


async def _retrieve_related_rag_candidates(
    query: str,
    current_user: Mapping[str, Any],
    *,
    active_company_id: int | None,
    memberships: Sequence[Mapping[str, Any]] | None,
    ticket_id: int,
) -> list[dict[str, Any]]:
    try:
        return await rag_retrieval.retrieve_candidates(
            query,
            current_user,
            active_company_id=active_company_id,
            memberships=memberships,
            limit=12,
            min_score=0.08,
        )
    except Exception as exc:  # pragma: no cover - defensive guard
        log_error(
            "Ticket related RAG retrieval failed",
            ticket_id=ticket_id,
            error=str(exc),
        )
        return []

def _parse_requester_value(raw: Any) -> tuple[str | None, int | None]:
    value = str(raw or "").strip()
    if not value:
        return None, None
    if ":" in value:
        prefix, identifier = value.split(":", 1)
        prefix = prefix.strip().lower()
    else:
        prefix, identifier = "user", value
    if prefix not in {"user", "staff"}:
        raise ValueError("Unsupported requester selector value.")
    numeric_id = int(identifier)
    if numeric_id <= 0:
        raise ValueError("Requester ID must be positive.")
    return prefix, numeric_id

def _safe_local_redirect_target(raw: str | None, *, fallback: str) -> str:
    return _safe_redirect_target(raw or "", fallback=fallback)




def _iso_utc(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return str(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


@router.get("/admin/tickets/email-blocklist", response_class=HTMLResponse)
async def admin_email_blocklist_page(request: Request, search: str | None = Query(default=None)):
    main_module = _main()
    current_user, redirect = await main_module._require_helpdesk_page(request)
    if redirect:
        return redirect
    if not current_user.get("is_super_admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Super admin access required")

    entries = await email_blocklist_repo.list_entries(search=search, limit=500, offset=0, sort="email", direction="asc")
    for entry in entries:
        entry["updated_iso"] = _iso_utc(entry.get("updated_at"))
    return await main_module._render_template(
        "admin/email_blocklist.html",
        request,
        current_user,
        extra={
            "title": "Email blocklist",
            "entries": entries,
            "search": search or "",
        },
    )


@router.post("/admin/tickets/email-blocklist", response_class=HTMLResponse)
async def admin_add_email_blocklist_entry(request: Request):
    main_module = _main()
    current_user, redirect = await main_module._require_helpdesk_page(request)
    if redirect:
        return redirect
    if not current_user.get("is_super_admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Super admin access required")
    form = await request.form()
    try:
        await email_blocklist_repo.upsert_entry(
            email=str(form.get("email") or ""),
            reason=str(form.get("reason") or "").strip() or None,
            source="manual",
            created_by_user_id=current_user.get("id"),
        )
    except ValueError as exc:
        return flash_redirect("/admin/tickets/email-blocklist", str(exc), "error")
    return flash_redirect("/admin/tickets/email-blocklist", "Email address added to the blocklist.", "success")


@router.post("/admin/tickets/email-blocklist/{entry_id:int}/delete", response_class=HTMLResponse)
async def admin_delete_email_blocklist_entry(entry_id: int, request: Request):
    main_module = _main()
    current_user, redirect = await main_module._require_helpdesk_page(request)
    if redirect:
        return redirect
    if not current_user.get("is_super_admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Super admin access required")
    await email_blocklist_repo.delete_entry(entry_id)
    return flash_redirect("/admin/tickets/email-blocklist", "Email address removed from the blocklist.", "success")


@router.get("/admin/tickets/attachment-blocklist", response_class=HTMLResponse)
async def admin_attachment_blocklist_page(request: Request):
    main_module = _main()
    current_user, redirect = await main_module._require_helpdesk_page(request)
    if redirect:
        return redirect
    entries = await attachment_blocklist_repo.list_entries()
    for entry in entries:
        entry["created_iso"] = _iso_utc(entry.get("created_at"))
        thumbnail_data = entry.pop("thumbnail_data", None)
        thumbnail_mime_type = entry.pop("thumbnail_mime_type", None)
        entry["thumbnail_data_uri"] = (
            f"data:{thumbnail_mime_type};base64,{base64.b64encode(thumbnail_data).decode('ascii')}"
            if thumbnail_data and thumbnail_mime_type == "image/jpeg"
            else None
        )
    return await main_module._render_template(
        "admin/attachment_blocklist.html",
        request,
        current_user,
        extra={"title": "Attachment blocklist", "entries": entries},
    )


@router.post("/admin/tickets/attachment-blocklist/{entry_id:int}/delete")
async def admin_delete_attachment_blocklist_entry(entry_id: int, request: Request):
    main_module = _main()
    current_user, redirect = await main_module._require_helpdesk_page(request)
    if redirect:
        return redirect
    await attachment_blocklist_repo.delete(entry_id)
    await audit_service.record(
        action="ticket.attachment_blocklist.remove",
        request=request,
        user_id=int(current_user["id"]),
        entity_type="ticket_attachment_blocklist",
        entity_id=entry_id,
    )
    return flash_redirect(
        "/admin/tickets/attachment-blocklist",
        "Attachment removed from the blocklist.",
        "success",
    )

@router.get("/admin/tickets/at-risk", response_class=HTMLResponse)
async def admin_tickets_at_risk_page(request: Request):
    """Open tickets most likely to breach SLA or upset the customer, worst first."""
    from app.services import ticket_risk

    main_module = _main()
    current_user, redirect = await main_module._require_helpdesk_page(request)
    if redirect:
        return redirect
    queue = await ticket_risk.build_queue()
    return await main_module._render_template(
        "admin/tickets_at_risk.html",
        request,
        current_user,
        extra={
            "title": "At-risk tickets",
            "risk_queue": queue,
            "risk_counts": {
                "total": len(queue),
                "breached": sum(1 for item in queue if (item.get("sla") or {}).get("state") == "breached"),
                "upset": sum(1 for item in queue if item.get("sentiment") in {"frustrated", "angry"}),
                "unchecked": sum(1 for item in queue if item.get("needs_sentiment")),
            },
        },
    )


@router.post("/admin/tickets/at-risk/sentiment", response_class=HTMLResponse)
async def admin_tickets_at_risk_sentiment(request: Request):
    """Ask the AI how customers sound in their latest replies."""
    from app.services import ticket_risk

    main_module = _main()
    current_user, redirect = await main_module._require_helpdesk_page(request)
    if redirect:
        return redirect
    queue = await ticket_risk.build_queue()
    checked = await ticket_risk.check_sentiment(queue)
    message = (
        f"Checked the customer's mood on {checked} ticket{'s' if checked != 1 else ''}."
        if checked
        else "No customer replies needed checking."
    )
    return flash_redirect("/admin/tickets/at-risk", message, "success")


@router.get("/admin/tickets", response_class=HTMLResponse)
async def admin_tickets_page(
    request: Request,
    status: list[str] = Query(default=[]),
    company_id: int | None = Query(default=None, alias="companyId"),
    assigned_user_id: int | None = Query(default=None, alias="assignedUserId"),
    search: str | None = Query(default=None),
    module: str | None = Query(default=None),
):
    main_module = _main()
    current_user, redirect = await main_module._require_helpdesk_page(request)
    if redirect:
        return redirect
    return await main_module._render_tickets_dashboard(
        request,
        current_user,
        status_filter=status if status else None,
        company_id=company_id,
        assigned_user_id=assigned_user_id,
        search=search,
        module_slug=module,
    )


@router.get("/admin/tickets/{ticket_id:int}", response_class=HTMLResponse)
async def admin_ticket_detail(
    ticket_id: int,
    request: Request,
):
    main_module = _main()
    current_user, redirect = await main_module._require_helpdesk_page(request)
    if redirect:
        return redirect
    return await main_module._render_ticket_detail(
        request,
        current_user,
        ticket_id=ticket_id,
    )


@router.get("/admin/tickets/{ticket_id:int}/requester-assets", response_class=JSONResponse)
async def admin_ticket_requester_assets(ticket_id: int, request: Request):
    """Find assets associated with this ticket's requester."""
    main_module = _main()
    _current_user, redirect = await main_module._require_helpdesk_page(request)
    if redirect:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
    ticket = await tickets_repo.get_ticket(ticket_id)
    if not ticket:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")
    assets = await assets_repo.list_assets_for_ticket_requester(ticket_id)
    from app.services import asset_presence

    await asset_presence.apply_tray_presence(assets, fields=("status",))
    return JSONResponse([
        {
            "id": asset.get("id"), "name": asset.get("name"),
            "serial_number": asset.get("serial_number"), "status": asset.get("status"),
            "tactical_asset_id": asset.get("tactical_asset_id"),
            "match_reasons": asset.get("match_reasons", []),
        }
        for asset in assets
    ])


async def _ticket_clock_user(request: Request, ticket_id: int) -> tuple[dict[str, Any], int]:
    main_module = _main()
    current_user, redirect = await main_module._require_helpdesk_page(request)
    if redirect:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
    ticket = await tickets_repo.get_ticket(ticket_id)
    if not ticket:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")
    user_id = int(current_user.get("id") or 0)
    if user_id <= 0:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
    return current_user, user_id


@router.post("/admin/tickets/{ticket_id:int}/page-clocks", response_class=JSONResponse)
async def admin_start_ticket_page_clock(ticket_id: int, request: Request):
    _, user_id = await _ticket_clock_user(request, ticket_id)
    clock_id = await ticket_clocks_repo.start_clock(ticket_id, user_id)
    return JSONResponse({"clockId": clock_id})


@router.post("/admin/tickets/{ticket_id:int}/page-clocks/{clock_id:int}/heartbeat", response_class=JSONResponse)
async def admin_heartbeat_ticket_page_clock(ticket_id: int, clock_id: int, request: Request):
    _, user_id = await _ticket_clock_user(request, ticket_id)
    if not await ticket_clocks_repo.touch_clock(clock_id, ticket_id, user_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Clock not found")
    return JSONResponse({"ok": True})


@router.post("/admin/tickets/{ticket_id:int}/page-clocks/{clock_id:int}/stop", response_class=JSONResponse)
async def admin_stop_ticket_page_clock(ticket_id: int, clock_id: int, request: Request):
    _, user_id = await _ticket_clock_user(request, ticket_id)
    await ticket_clocks_repo.stop_clock(clock_id, ticket_id, user_id)
    return JSONResponse({"ok": True})


@router.get("/admin/tickets/{ticket_id:int}/page-clocks", response_class=JSONResponse)
async def admin_list_ticket_page_clocks(ticket_id: int, request: Request):
    await _ticket_clock_user(request, ticket_id)
    clocks = await ticket_clocks_repo.list_clocks(ticket_id)
    for clock in clocks:
        for field in ("started_at", "last_seen_at", "ended_at"):
            value = clock.get(field)
            if isinstance(value, datetime):
                clock[field] = value.astimezone(timezone.utc).isoformat()
    return JSONResponse({"clocks": clocks})


@router.post("/admin/tickets/{ticket_id:int}/expenses", response_class=HTMLResponse)
async def admin_add_ticket_expense(ticket_id: int, request: Request):
    main_module = _main()
    current_user, redirect = await main_module._require_helpdesk_page(request)
    if redirect:
        return redirect
    form = await request.form()
    description = str(form.get("description") or "").strip()
    amount_raw = str(form.get("amount") or "").strip()
    if not description:
        return flash_redirect(f"/admin/tickets/{ticket_id}", "Enter an expense description.", "error")
    try:
        amount = Decimal(amount_raw).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        return flash_redirect(f"/admin/tickets/{ticket_id}", "Enter a valid expense amount.", "error")
    if amount <= 0:
        return flash_redirect(f"/admin/tickets/{ticket_id}", "Expense amount must be greater than zero.", "error")
    ticket = await tickets_repo.get_ticket(ticket_id)
    if not ticket:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")
    await expenses_repo.create_expense(ticket_id, description, amount, int(current_user.get("id") or 0) or None)
    return flash_redirect(f"/admin/tickets/{ticket_id}", "Expense added.", "success")


@router.post("/admin/tickets/{ticket_id:int}/expenses/{expense_id:int}/delete", response_class=HTMLResponse)
async def admin_delete_ticket_expense(ticket_id: int, expense_id: int, request: Request):
    main_module = _main()
    current_user, redirect = await main_module._require_helpdesk_page(request)
    if redirect:
        return redirect
    ticket = await tickets_repo.get_ticket(ticket_id)
    if not ticket:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")
    await expenses_repo.delete_expense(expense_id, ticket_id)
    return flash_redirect(f"/admin/tickets/{ticket_id}", "Expense removed.", "success")


@router.get("/admin/tickets/{ticket_id:int}/automation-history", response_class=JSONResponse)
async def admin_ticket_automation_history(
    ticket_id: int,
    request: Request,
    limit: int = Query(default=200, ge=1, le=1000),
):
    main_module = _main()
    _, redirect = await main_module._require_helpdesk_page(request)
    if redirect:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not permitted")
    ticket = await tickets_repo.get_ticket(ticket_id)
    if not ticket:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")

    rows = await automation_repo.list_history_for_ticket(ticket_id, limit=limit)
    check_rows = await automation_repo.list_event_checks_for_ticket(ticket_id, limit=limit)
    checks = [
        automations_service.describe_event_check(check) for check in check_rows
    ]

    def encode(value: Any) -> Any:
        if isinstance(value, datetime):
            return value.astimezone(timezone.utc).isoformat()
        if isinstance(value, Mapping):
            return {str(k): encode(v) for k, v in value.items()}
        if isinstance(value, list):
            return [encode(item) for item in value]
        return value

    return JSONResponse({
        "ticket": {
            "id": ticket_id,
            "ticket_number": ticket.get("ticket_number"),
            "subject": ticket.get("subject"),
        },
        "history": [encode(row) for row in rows],
        "checks": [encode(row) for row in checks],
    })

class ReplyDraftRequest(BaseModel):
    """What the drafted reply should do, and how it should sound."""

    kind: Literal["answer", "holding", "questions", "resolved", "follow_up"] = "answer"
    tone: Literal["friendly", "formal", "brief"] = "friendly"
    notes: str = Field(default="", max_length=reply_suggestion_service.MAX_NOTES_CHARS)


class RewriteRequest(BaseModel):
    text: str = Field(max_length=20000)
    change: str = Field(max_length=20)
    language: str = Field(default="", max_length=8)


class TranslateRequest(BaseModel):
    source: str = Field(default=ticket_writing.AUTO_DETECT, max_length=8)
    language: str = Field(default="en", max_length=8)


async def _rewritten(
    ticket: Mapping[str, Any], text: str, change: str, language: str, source: str = ""
) -> JSONResponse:
    try:
        result = await ticket_writing.rewrite(ticket, text, change, language=language, source=source)
    except ticket_writing.WritingError as exc:
        return JSONResponse(
            {"detail": ticket_writing.MESSAGES[exc.code]}, status_code=status.HTTP_422_UNPROCESSABLE_CONTENT
        )
    return JSONResponse({"text": result["text"], "detected_language": result["detected_language"]})


async def _ticket_for_technician(ticket_id: int, request: Request) -> Mapping[str, Any]:
    _, redirect = await _main()._require_helpdesk_page(request)
    if redirect:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not permitted")
    ticket = await tickets_repo.get_ticket(ticket_id)
    if not ticket:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")
    return ticket


@router.post("/admin/tickets/{ticket_id:int}/rewrite", response_class=JSONResponse)
async def admin_rewrite_ticket_text(ticket_id: int, request: Request, payload: RewriteRequest):
    """Make a reply being written clearer, shorter or correct, or translate it."""
    ticket = await _ticket_for_technician(ticket_id, request)
    return await _rewritten(ticket, payload.text, payload.change, payload.language)


@router.post("/admin/tickets/{ticket_id:int}/replies/{reply_id:int}/translate", response_class=JSONResponse)
async def admin_translate_ticket_reply(
    ticket_id: int, reply_id: int, request: Request, payload: TranslateRequest
):
    """Translate one message on the ticket; the ticket is not changed.

    ``source`` is a language code, or ``auto`` to have the language detected and
    returned as ``detected_language``.
    """
    ticket = await _ticket_for_technician(ticket_id, request)
    reply = await tickets_repo.get_reply_by_id(reply_id)
    if not reply or int(reply.get("ticket_id") or 0) != ticket_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Message not found")
    text = modules_service._ai_prompt_ticket_text(reply.get("body"), limit=ticket_writing.MAX_TEXT)
    return await _rewritten(ticket, text, "translate", payload.language, payload.source)


@router.post("/admin/tickets/{ticket_id:int}/suggest-reply", response_class=JSONResponse)
async def admin_suggest_ticket_reply(
    ticket_id: int, request: Request, options: ReplyDraftRequest | None = None
):
    """Draft a reply from the conversation, any linked known fix and the technician's notes, for review."""
    options = options or ReplyDraftRequest()
    main_module = _main()
    current_user, redirect = await main_module._require_helpdesk_page(request)
    if redirect:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not permitted")
    ticket = await tickets_repo.get_ticket(ticket_id)
    if not ticket:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")
    try:
        result = await reply_suggestion_service.suggest_reply(
            ticket,
            user=current_user,
            memberships=getattr(request.state, "available_companies", None) or [],
            kind=options.kind,
            tone=options.tone,
            notes=options.notes,
        )
    except reply_suggestion_service.ReplySuggestionError as exc:
        # Log the underlying cause server-side and return a generic message so
        # internal details (file paths, IDs, provider responses) never leak to
        # the client.
        log_error(
            "Failed to generate ticket reply suggestion",
            ticket_id=ticket_id,
            error=str(exc),
        )
        return JSONResponse(
            {"detail": "Could not generate a reply suggestion for this ticket."},
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )
    try:
        quality_response_id = await quality_repo.record_output(
            feature="ticket_reply_suggestions",
            user_id=int(current_user["id"]),
            company_id=ticket.get("company_id"),
            subject_type="ticket",
            subject_id=ticket_id,
            output_text=str(result.get("draft") or ""),
            model=result.get("model"),
        )
    except Exception as exc:  # the draft still goes back; it just can't be rated
        log_error("Failed to record reply suggestion for rating", ticket_id=ticket_id, error=str(exc))
        quality_response_id = None
    return JSONResponse({**result, "quality_response_id": quality_response_id})


async def _triage_ticket_or_404(request: Request, ticket_id: int):
    main_module = _main()
    current_user, redirect = await main_module._require_helpdesk_page(request)
    if redirect:
        return None, None, redirect
    ticket = await tickets_repo.get_ticket(ticket_id)
    if not ticket:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")
    return current_user, ticket, None


@router.post("/admin/tickets/{ticket_id:int}/triage/apply", response_class=HTMLResponse)
async def admin_apply_ticket_triage(ticket_id: int, request: Request):
    """Apply the AI triage suggestions the technician ticked."""
    from app.services import ticket_triage

    current_user, ticket, redirect = await _triage_ticket_or_404(request, ticket_id)
    if redirect:
        return redirect
    form = await request.form()
    fields = [str(value) for value in form.getlist("apply")] if hasattr(form, "getlist") else []
    destination = f"/admin/tickets/{ticket_id}"
    try:
        changes = await ticket_triage.apply(ticket_id, fields, user=current_user)
    except ticket_triage.TriageError as exc:
        return flash_redirect(destination, str(exc), "error")
    await audit_service.record(
        action="ticket.triage.apply",
        request=request,
        user_id=int(current_user["id"]),
        entity_type="ticket",
        entity_id=ticket_id,
        before=changes["before"],
        after=changes["after"],
    )
    if changes["after"]:
        tickets_service.schedule_ticket_ai_refresh(ticket_id)
        await tickets_service.broadcast_ticket_event(action="updated", ticket_id=ticket_id)
        await tickets_service.emit_ticket_details_updated_event(
            ticket_id, actor_type="technician", actor=current_user
        )
        await tickets_service.emit_ticket_assigned_event(
            ticket_id, before=ticket.get("assigned_user_id"), after=changes["after"].get("assigned_user_id"),
            actor_type="technician", actor=current_user,
        )
        return flash_redirect(destination, "Triage suggestions applied.", "success")
    return flash_redirect(destination, "Triage suggestions closed without changes.", "success")


@router.post("/admin/tickets/{ticket_id:int}/triage/dismiss", response_class=HTMLResponse)
async def admin_dismiss_ticket_triage(ticket_id: int, request: Request):
    """Hide the AI triage suggestions without changing the ticket."""
    from app.services import ticket_triage

    current_user, ticket, redirect = await _triage_ticket_or_404(request, ticket_id)
    if redirect:
        return redirect
    destination = f"/admin/tickets/{ticket_id}"
    try:
        await ticket_triage.dismiss(ticket_id, user=current_user)
    except ticket_triage.TriageError as exc:
        return flash_redirect(destination, str(exc), "error")
    await audit_service.record(
        action="ticket.triage.dismiss",
        request=request,
        user_id=int(current_user["id"]),
        entity_type="ticket",
        entity_id=ticket_id,
    )
    return flash_redirect(destination, "Triage suggestions dismissed.", "success")


@router.post("/admin/tickets/{ticket_id:int}/triage/run", response_class=HTMLResponse)
async def admin_run_ticket_triage(ticket_id: int, request: Request):
    """Ask the AI to triage the ticket now (again)."""
    from app.services import ticket_triage

    current_user, ticket, redirect = await _triage_ticket_or_404(request, ticket_id)
    if redirect:
        return redirect
    destination = f"/admin/tickets/{ticket_id}"
    try:
        result = await ticket_triage.triage_ticket(ticket_id, force=True)
    except Exception as exc:
        log_error("Ticket AI triage failed", ticket_id=ticket_id, error=str(exc))
        return flash_redirect(destination, "The AI model could not triage this ticket.", "error")
    if not result or result.get("status") != "pending":
        message = (result or {}).get("error") or "The AI model could not triage this ticket."
        return flash_redirect(destination, message, "error")
    return flash_redirect(destination, "Triage suggestions are ready to review.", "success")


@router.post("/admin/tickets/{ticket_id:int}/time-entry-draft", response_class=JSONResponse)
async def admin_draft_ticket_time_entry(ticket_id: int, request: Request):
    """Draft a time entry note, minutes and labour type from the technician's activity."""
    from app.services import time_entry_drafts

    main_module = _main()
    current_user, redirect = await main_module._require_helpdesk_page(request)
    if redirect:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not permitted")
    ticket = await tickets_repo.get_ticket(ticket_id)
    if not ticket:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")
    try:
        draft = await time_entry_drafts.draft_time_entry(ticket, user=current_user)
    except time_entry_drafts.DraftError as exc:
        return JSONResponse(
            {"detail": time_entry_drafts.message_for(exc.code)},
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )
    except Exception as exc:
        log_error("Failed to draft ticket time entry", ticket_id=ticket_id, error=str(exc))
        return JSONResponse(
            {"detail": time_entry_drafts.GENERIC_MESSAGE},
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )
    return JSONResponse({
        "note": draft["note"],
        "minutes": draft["minutes"],
        "labour_type_id": draft["labour_type_id"],
        "labour_type_name": draft["labour_type_name"],
        "basis": draft["basis"],
    })


async def _ticket_rag_document_id(ticket_id: int) -> int | None:
    try:
        document = await rag_index_repo.get_document_by_source(
            "tickets", str(ticket_id), rag_index_service.embedding_model()
        )
    except Exception as exc:  # pragma: no cover - defensive guard
        log_error("Failed to load ticket RAG document", ticket_id=ticket_id, error=str(exc))
        return None
    return int(document["id"]) if document else None


@router.post(
    "/admin/tickets/{ticket_id:int}/related/{relationship_id:int}/feedback",
    response_class=JSONResponse,
)
async def admin_ticket_related_feedback(ticket_id: int, relationship_id: int, request: Request):
    """Record a technician's 👍/👎 on one Related item for this ticket.

    Body: ``{"rating": "up" | "down" | null}``; ``null`` clears the vote.
    """
    main_module = _main()
    current_user, redirect = await main_module._require_helpdesk_page(request)
    if redirect:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not permitted")
    try:
        payload = await request.json()
    except ValueError:
        payload = None
    if not isinstance(payload, Mapping):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Expected a JSON object")
    rating = payload.get("rating")
    if rating is not None and rating not in rag_relationship_repo.FEEDBACK_RATINGS:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Rating must be up, down or null")
    ticket = await tickets_repo.get_ticket(ticket_id)
    if not ticket:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")
    document_id = await _ticket_rag_document_id(ticket_id)
    relationship = (
        await rag_relationship_repo.get_relationship_for_document(relationship_id, document_id)
        if document_id
        else None
    )
    if not relationship:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Related item not found")
    await rag_relationship_repo.save_relationship_feedback(
        relationship=relationship,
        ticket_id=ticket_id,
        user_id=int(current_user["id"]),
        rating=rating,
    )
    try:
        await rag_relationship_repo.mirror_feedback_to_quality(
            relationship,
            ticket_id=ticket_id,
            user_id=int(current_user["id"]),
            rating=rating,
            company_id=ticket.get("company_id"),
        )
    except Exception as exc:  # the vote is saved; shared feedback is best effort
        log_error("Failed to copy Related item vote to AI feedback", ticket_id=ticket_id, error=str(exc))
    ai_learning.invalidate_cache()
    await audit_service.record(
        action="tickets.related.feedback",
        request=request,
        user_id=int(current_user["id"]),
        entity_type="ticket",
        entity_id=ticket_id,
        metadata={"relationship_id": relationship_id, "rating": rating},
    )
    return JSONResponse({"relationship_id": relationship_id, "rating": rating, "hidden": rating == "down"})


@router.post("/admin/tickets/{ticket_id:int}/related/rescan", response_class=JSONResponse)
async def admin_rescan_ticket_related(ticket_id: int, request: Request):
    main_module = _main()
    current_user, redirect = await main_module._require_helpdesk_page(request)
    if redirect:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not permitted")
    ticket = await tickets_repo.get_ticket(ticket_id)
    if not ticket:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")
    if not await ai_consent.is_ai_allowed_for_ticket(ticket):
        return JSONResponse({
            "items": [],
            "scanned": False,
            "skipped": True,
            "reason": ai_consent.TICKET_OPTED_OUT_REASON,
            "generated_at": None,
        })

    replies = await tickets_repo.list_replies(ticket_id, include_internal=True)
    attachments = await attachments_repo.list_attachments(ticket_id)
    query = _build_related_ticket_query(ticket, replies, attachments)
    search_terms = _related_search_terms(_ticket_related_text_parts(ticket, replies, attachments))
    if not query:
        return JSONResponse({
            "items": [],
            "scanned": True,
            "skipped": False,
            "generated_at": None,
        })
    active_company_id = getattr(request.state, "active_company_id", None)
    available_companies = getattr(request.state, "available_companies", None)
    rag_candidates = await _retrieve_related_rag_candidates(
        query,
        current_user,
        active_company_id=active_company_id,
        memberships=available_companies,
        ticket_id=ticket_id,
    )

    ticket_document_id = await _ticket_rag_document_id(ticket_id)
    relationships: dict[int, dict[str, Any]] = {}
    if ticket_document_id:
        try:
            relationships = await rag_relationship_repo.relationships_for_targets(
                ticket_document_id,
                [int(c.get("document_id") or 0) for c in rag_candidates],
                ticket_id=ticket_id,
            )
        except Exception as exc:  # pragma: no cover - feedback must not break rescans
            log_error("Failed to load related item feedback", ticket_id=ticket_id, error=str(exc))

    items: list[dict[str, Any]] = []
    for candidate in rag_candidates:
        relationship = relationships.get(int(candidate.get("document_id") or 0))
        if relationship and relationship["voted_down"]:
            continue
        source_type = str(candidate.get("source_type") or "")
        source_id = candidate.get("source_id")
        if source_type == "tickets":
            try:
                if int(source_id) == ticket_id:
                    continue
            except (TypeError, ValueError):
                source_id = None
        url = _safe_related_url(candidate.get("url"))
        if not url:
            url = _source_url(source_type, {"id": source_id, "url": candidate.get("url")})
        if not url:
            continue
        label = str(candidate.get("title") or f"{source_type.title()} {source_id}").strip()[:180]
        items.append({
            "type": source_type,
            "label": label,
            "url": url,
            "score": str(candidate.get("score") or ""),
            "relationship_id": relationship["relationship_id"] if relationship else None,
        })
        if len(items) >= 12:
            break

    if not items:
        items = _related_items_from_agent_sources(
            await agent_service.search_portal_sources(
                query,
                current_user,
                active_company_id=active_company_id,
                memberships=available_companies,
            ),
            ticket_id,
            search_terms=search_terms,
        )
    return JSONResponse({
        "items": items,
        "scanned": True,
        "skipped": False,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    })

@router.post("/admin/tickets/next-number", response_class=HTMLResponse)
async def admin_update_next_ticket_number(request: Request):
    main_module = _main()
    current_user, redirect = await main_module._require_helpdesk_page(request)
    if redirect:
        return redirect
    if not current_user.get("is_super_admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Super admin access required")

    form = await request.form()
    raw_next_ticket_number = str(form.get("nextTicketNumber", "")).strip()
    try:
        next_ticket_number = int(raw_next_ticket_number)
    except (TypeError, ValueError):
        return flash_redirect("/admin/tickets", "Enter a valid next ticket number.", "error")
    if next_ticket_number <= 0:
        return flash_redirect("/admin/tickets", "Next ticket number must be a positive integer.", "error")

    await site_settings_repo.set_next_ticket_number(next_ticket_number)
    try:
        await db.execute(f"ALTER TABLE tickets AUTO_INCREMENT = {next_ticket_number}")
    except Exception as exc:  # pragma: no cover - SQLite and some MySQL versions may reject lower values
        log_debug("Failed to update ticket AUTO_INCREMENT from admin setting", error=str(exc))
    return flash_redirect("/admin/tickets", f"Next ticket number set to {next_ticket_number}.", "success")


@router.post("/admin/tickets/unbill-older-than", response_class=HTMLResponse)
async def admin_unbill_tickets_older_than(request: Request):
    main_module = _main()
    current_user, redirect = await main_module._require_helpdesk_page(request)
    if redirect:
        return redirect
    if not current_user.get("is_super_admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Super admin access required")

    form = await request.form()
    raw_cutoff = str(form.get("cutoffDate", "")).strip()
    try:
        cutoff_date = unbill_tickets_service.parse_unbill_cutoff_date(raw_cutoff)
    except ValueError as exc:
        return flash_redirect("/admin/tickets", str(exc), "error")

    result = await unbill_tickets_service.unbill_tickets_older_than(cutoff_date)
    level = "success" if result.get("status") == "succeeded" else "info"
    return flash_redirect("/admin/tickets", str(result.get("summary") or "Ticket un-bill completed."), level)

@router.post("/admin/tickets", response_class=HTMLResponse)
async def admin_create_ticket(request: Request):
    main_module = _main()
    current_user, redirect = await main_module._require_helpdesk_page(request)
    if redirect:
        return redirect
    form = await request.form()
    subject = str(form.get("subject", "")).strip()
    description = (str(form.get("description", "")).strip() or None)
    priority = (str(form.get("priority", "")).strip() or "normal")
    module_slug = (str(form.get("moduleSlug", "")).strip() or None)
    status_raw = str(form.get("status", "")).strip()
    company_raw = form.get("companyId")
    assigned_raw = form.get("assignedUserId")
    requester_raw = form.get("requesterId")
    try:
        company_id = int(company_raw) if company_raw else None
    except (TypeError, ValueError):
        company_id = None
    try:
        assigned_user_id = int(assigned_raw) if assigned_raw else None
    except (TypeError, ValueError):
        return await main_module._render_tickets_dashboard(
            request,
            current_user,
            error_message="Select a valid assignee.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    if assigned_user_id is not None:
        has_permission = await membership_repo.user_has_role_permission(
            assigned_user_id,
            tickets_service.TICKET_ASSIGNEE_PERMISSION_KEY,
        )
        if not has_permission:
            return await main_module._render_tickets_dashboard(
                request,
                current_user,
                error_message="Selected user cannot be assigned to tickets.",
                status_code=status.HTTP_400_BAD_REQUEST,
            )
    requester_id: int | None = None
    requester_staff_id: int | None = None
    if requester_raw:
        try:
            requester_kind, requester_identifier = _parse_requester_value(requester_raw)
        except (TypeError, ValueError):
            return await main_module._render_tickets_dashboard(
                request,
                current_user,
                error_message="Invalid requester selection.",
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        if requester_kind == "staff":
            requester_staff_id = requester_identifier
        elif requester_kind == "user":
            requester_id = requester_identifier
    else:
        requester_id = current_user.get("id")

    if requester_staff_id and company_id is None:
        return await main_module._render_tickets_dashboard(
            request,
            current_user,
            error_message="Link the ticket to a company before selecting a requester.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    if requester_staff_id and company_id:
        staff_member = await staff_repo.get_enabled_staff_requester(company_id, requester_staff_id)
        if not staff_member:
            return await main_module._render_tickets_dashboard(
                request,
                current_user,
                error_message="The selected requester is not an enabled staff member on the selected company's email domains.",
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        requester_id = staff_member.get("user_id")
    elif requester_id and company_id and requester_id != current_user.get("id"):
        allowed_requesters = await staff_repo.list_ticket_requester_options(company_id)
        matched = next((option for option in allowed_requesters if option.get("user_id") == requester_id), None)
        if not matched:
            return await main_module._render_tickets_dashboard(
                request,
                current_user,
                error_message="The selected requester is not an enabled staff member on the selected company's email domains.",
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        requester_staff_id = matched.get("staff_id")

    if not subject:
        return await main_module._render_tickets_dashboard(
            request,
            current_user,
            error_message="Enter a ticket subject.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    try:
        if status_raw:
            status_value = await tickets_service.validate_status_choice(status_raw, allow_hidden=bool(current_user.get("is_super_admin")))
        else:
            status_value = await tickets_service.resolve_status_or_default(None)
        created = await tickets_service.create_ticket(
            subject=subject,
            description=description,
            requester_id=requester_id,
            requester_staff_id=requester_staff_id,
            company_id=company_id,
            assigned_user_id=assigned_user_id,
            priority=priority,
            status=status_value,
            category=str(form.get("category", "")).strip() or None,
            module_slug=module_slug,
            external_reference=str(form.get("externalReference", "")).strip() or None,
            trigger_automations=True,
            initial_reply_author_id=current_user.get("id"),
        )
        await tickets_repo.add_watcher(created["id"], current_user.get("id"))
        tickets_service.schedule_ticket_ai_refresh(created["id"])
    except Exception as exc:  # pragma: no cover - defensive logging
        log_error("Failed to create ticket", error=str(exc))
        if isinstance(exc, ValueError):
            error_detail = str(exc)
            status_code_value = status.HTTP_400_BAD_REQUEST
        else:
            log_error("Failed to create ticket", error=str(exc))
            error_detail = "Unable to create ticket. Please try again."
            status_code_value = status.HTTP_500_INTERNAL_SERVER_ERROR
        return await main_module._render_tickets_dashboard(
            request,
            current_user,
            error_message=error_detail,
            status_code=status_code_value,
        )
    return flash_redirect("/admin/tickets", "Ticket created.", "success")


@router.post("/admin/tickets/{ticket_id:int}/status", response_class=HTMLResponse)
async def admin_update_ticket_status(ticket_id: int, request: Request):
    main_module = _main()
    current_user, redirect = await main_module._require_helpdesk_page(request)
    if redirect:
        return redirect
    form = await request.form()
    status_raw = str(form.get("status", "")).strip()
    return_url_raw = form.get("returnUrl")
    return_url = str(return_url_raw).strip() if isinstance(return_url_raw, str) else None
    try:
        status_value = await tickets_service.validate_status_choice(status_raw, allow_hidden=bool(current_user.get("is_super_admin")))
    except ValueError as exc:
        error_message = str(exc)
        if return_url and return_url.startswith(f"/admin/tickets/{ticket_id}"):
            return await main_module._render_ticket_detail(
                request,
                current_user,
                ticket_id=ticket_id,
                error_message=error_message,
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        return await main_module._render_tickets_dashboard(
            request,
            current_user,
            error_message=error_message,
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    ticket = await tickets_repo.get_ticket(ticket_id)
    if not ticket:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")
    await tickets_repo.set_ticket_status(ticket_id, status_value)
    if status_value in {"resolved", "closed"}:
        await tickets_service.refresh_ticket_resolution_steps(ticket_id)
    tickets_service.schedule_ticket_ai_refresh(ticket_id)
    await tickets_service.broadcast_ticket_event(action="updated", ticket_id=ticket_id)
    await tickets_service.emit_ticket_updated_event(
        ticket_id,
        actor_type="technician",
        actor=current_user,
    )
    await tickets_service.emit_ticket_closed_event(
        ticket_id,
        before=ticket.get("status"),
        after=status_value,
        actor_type="technician",
        actor=current_user,
    )
    message = f"Ticket {ticket_id} updated."
    destination = "/admin/tickets"
    safe_return_url = _safe_local_redirect_target(return_url, fallback="")
    if safe_return_url:
        destination = safe_return_url
    return flash_redirect(destination, message, "success")


def _build_ticket_status_payloads(
    tech_labels: Sequence[str],
    public_labels: Sequence[str],
    existing_slugs: Sequence[str],
    hidden_flags: Sequence[str],
    admin_hidden_flags: Sequence[str],
    default_status_value: str,
) -> list[dict[str, Any]]:
    statuses: list[dict[str, Any]] = []
    max_length = (
        max(
            len(tech_labels),
            len(public_labels),
            len(existing_slugs),
            len(hidden_flags),
            len(admin_hidden_flags),
        )
        if (tech_labels or public_labels or existing_slugs)
        else 0
    )
    for index in range(max_length):
        tech_label = tech_labels[index] if index < len(tech_labels) else ""
        public_status = public_labels[index] if index < len(public_labels) else ""
        existing_slug = existing_slugs[index] if index < len(existing_slugs) else None
        hide_from_technicians = index < len(hidden_flags) and str(hidden_flags[index]).strip().lower() in {
            "1",
            "true",
            "on",
            "yes",
        }
        hide_from_admins = index < len(admin_hidden_flags) and str(admin_hidden_flags[index]).strip().lower() in {
            "1",
            "true",
            "on",
            "yes",
        }
        if not tech_label and not public_status:
            continue
        candidate_slug = ticket_status_repo.slugify_status_label(tech_label)
        existing_slug_normalized = ticket_status_repo.slugify_status_label(str(existing_slug or ""))
        is_default = False
        if default_status_value:
            if existing_slug_normalized and existing_slug_normalized == default_status_value:
                is_default = True
            elif candidate_slug and candidate_slug == default_status_value:
                is_default = True
        statuses.append(
            {
                "techLabel": tech_label,
                "publicStatus": public_status,
                "existingSlug": existing_slug,
                "isDefault": is_default,
                "hideFromTechnicians": hide_from_technicians,
                "hideFromAdmins": hide_from_admins,
            }
        )
    return statuses


def _is_default_labour_type(identifier: Any, default_value: Any, index: int) -> bool:
    """Match the selected radio value to an existing or unsaved labour type."""
    return bool(
        (identifier and str(identifier) == str(default_value))
        or str(default_value) == f"new-{index}"
    )


@router.post("/admin/tickets/statuses", response_class=HTMLResponse)
async def admin_replace_ticket_statuses(request: Request):
    main_module = _main()
    current_user, redirect = await main_module._require_super_admin_page(request)
    if redirect:
        return redirect

    form = await request.form()
    tech_labels = form.getlist("techLabel")
    public_labels = form.getlist("publicLabel")
    existing_slugs = form.getlist("existingSlug")
    hidden_flags = form.getlist("hideFromTechnicians")
    admin_hidden_flags = form.getlist("hideFromAdmins")
    default_status_value = ticket_status_repo.slugify_status_label(str(form.get("defaultStatus") or ""))

    statuses = _build_ticket_status_payloads(
        tech_labels,
        public_labels,
        existing_slugs,
        hidden_flags,
        admin_hidden_flags,
        default_status_value,
    )

    try:
        await tickets_service.replace_ticket_statuses(statuses)
    except ValueError as exc:
        return await main_module._render_tickets_dashboard(
            request,
            current_user,
            error_message=str(exc),
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    return flash_redirect("/admin/tickets", "Ticket statuses updated.", "success")


@router.post("/admin/tickets/labour-types", response_class=HTMLResponse)
async def admin_replace_labour_types(request: Request):
    main_module = _main()
    current_user, redirect = await main_module._require_super_admin_page(request)
    if redirect:
        return redirect

    form = await request.form()
    ids = form.getlist("labourId")
    codes = form.getlist("labourCode")
    names = form.getlist("labourName")
    rates = form.getlist("labourRate")
    default_id = form.get("defaultLabourType")

    definitions: list[dict[str, Any]] = []
    max_length = max(len(ids), len(codes), len(names), len(rates))
    for index in range(max_length):
        identifier = ids[index] if index < len(ids) else None
        code = codes[index] if index < len(codes) else ""
        name = names[index] if index < len(names) else ""
        rate_str = rates[index] if index < len(rates) else ""
        if not code and not name:
            continue
        rate_value: float | None = None
        if rate_str and rate_str.strip():
            try:
                rate_value = float(rate_str.strip())
            except (ValueError, TypeError):
                rate_value = None
        is_default = _is_default_labour_type(identifier, default_id, index)
        definitions.append(
            {
                "id": identifier,
                "code": code,
                "name": name,
                "rate": rate_value,
                "is_default": is_default,
            }
        )

    try:
        await labour_types_service.replace_labour_types(definitions)
    except ValueError as exc:
        return await main_module._render_tickets_dashboard(
            request,
            current_user,
            error_message=str(exc),
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    return flash_redirect("/admin/tickets", "Labour types updated.", "success")


@router.post("/admin/tickets/{ticket_id:int}/description", response_class=HTMLResponse)
async def admin_update_ticket_description(ticket_id: int, request: Request):
    main_module = _main()
    current_user, redirect = await main_module._require_helpdesk_page(request)
    if redirect:
        return redirect

    ticket = await tickets_repo.get_ticket(ticket_id)
    if not ticket:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")

    form = await request.form()

    description_raw = form.get("description")
    description_value: str | None = None
    if isinstance(description_raw, str):
        normalised_description = description_raw.replace("\r\n", "\n").replace("\r", "\n")
        if normalised_description.strip():
            description_value = normalised_description
        else:
            description_value = None

    return_url_raw = form.get("returnUrl")
    return_url = str(return_url_raw).strip() if isinstance(return_url_raw, str) else ""

    await tickets_service.update_ticket_description(ticket_id, description_value)
    tickets_service.schedule_ticket_ai_refresh(ticket_id)

    message = "Ticket description updated."
    destination = f"/admin/tickets/{ticket_id}"
    safe_return_url = _safe_local_redirect_target(return_url, fallback="")
    if safe_return_url.startswith(f"/admin/tickets/{ticket_id}"):
        destination = safe_return_url

    return flash_redirect(destination, message, "success")


@router.post("/admin/tickets/{ticket_id:int}/description/replace", response_class=JSONResponse)
async def admin_replace_ticket_description(ticket_id: int, request: Request):
    main_module = _main()
    current_user, redirect = await main_module._require_helpdesk_page(request)
    if redirect:
        return redirect

    ticket = await tickets_repo.get_ticket(ticket_id)
    if not ticket:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")

    summary = ticket.get("ai_summary")
    summary_text = str(summary) if summary is not None else ""
    if not summary_text.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="AI summary is not available. Generate a summary before replacing the description.",
        )

    normalised_summary = summary_text.replace("\r\n", "\n").replace("\r", "\n")

    updated = await tickets_service.update_ticket_description(ticket_id, normalised_summary)
    if not updated:
        updated = await tickets_repo.get_ticket(ticket_id)

    sanitized = sanitize_rich_text(str((updated or {}).get("description") or ""))

    await tickets_service.emit_ticket_details_updated_event(
        ticket_id,
        actor_type="technician",
        actor=current_user,
    )

    return JSONResponse(
        {
            "status": "success",
            "message": "Ticket description replaced with the AI summary.",
            "description": str((updated or {}).get("description") or ""),
            "descriptionHtml": sanitized.html,
            "descriptionText": sanitized.text_content,
        }
    )


@router.post("/admin/tickets/{ticket_id:int}/details", response_class=HTMLResponse)
async def admin_update_ticket_details(ticket_id: int, request: Request):
    main_module = _main()
    current_user, redirect = await main_module._require_helpdesk_page(request)
    if redirect:
        return redirect

    ticket = await tickets_repo.get_ticket(ticket_id)
    if not ticket:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")

    form = await request.form()

    description_raw = form.get("description")
    description_value: str | None = None
    if isinstance(description_raw, str):
        normalised_description = description_raw.replace("\r\n", "\n").replace("\r", "\n")
        if normalised_description.strip():
            description_value = normalised_description
        else:
            description_value = None

    existing_company_id: int | None = None
    raw_existing_company = ticket.get("company_id")
    if raw_existing_company is not None:
        try:
            existing_company_id = int(raw_existing_company)
        except (TypeError, ValueError):
            existing_company_id = None

    def _clean_text(value: Any) -> str:
        return str(value).strip() if isinstance(value, str) else ""

    subject_value = _clean_text(form.get("subject"))
    status_raw = _clean_text(form.get("status"))
    priority_value = _clean_text(form.get("priority")).lower()
    requester_raw = form.get("requesterId")
    assigned_raw = form.get("assignedUserId")
    company_raw = form.get("companyId")
    category_value = _clean_text(form.get("category")) or None
    external_reference = _clean_text(form.get("externalReference")) or None
    sms_contact_raw = form.get("smsContact")
    sms_contact_value: str | None = None
    if sms_contact_raw is not None:
        try:
            sms_contact_value = ticket_sms.normalise_sms_contact(_clean_text(sms_contact_raw))
        except ValueError as exc:
            return await main_module._render_ticket_detail(
                request,
                current_user,
                ticket_id=ticket_id,
                error_message=f"SMS contact: {exc}",
                status_code=status.HTTP_400_BAD_REQUEST,
            )
    shipment_tracking_url = _clean_text(form.get("shipmentTrackingUrl")) or None
    shipment_poll_interval_raw = _clean_text(form.get("shipmentPollIntervalSeconds"))
    shipment_public_comments_raw = (_clean_text(form.get("shipmentPublicCommentsEnabled")) or "").lower()
    shipment_public_comments_enabled = shipment_public_comments_raw in {"1", "true", "on", "yes"}
    shipment_poll_interval_seconds = 900
    if shipment_poll_interval_raw:
        try:
            shipment_poll_interval_seconds = int(shipment_poll_interval_raw)
        except ValueError:
            return await main_module._render_ticket_detail(
                request,
                current_user,
                ticket_id=ticket_id,
                error_message="Shipment poll interval must be a whole number of seconds.",
                status_code=status.HTTP_400_BAD_REQUEST,
            )
    shipment_poll_interval_seconds = max(0, min(86_400, shipment_poll_interval_seconds))
    shipment_monitoring_enabled = shipment_poll_interval_seconds > 0
    review_date_raw = _clean_text(form.get("reviewDate"))
    review_date_value: date | None = None
    if review_date_raw:
        try:
            review_date_value = date.fromisoformat(review_date_raw)
        except ValueError:
            return await main_module._render_ticket_detail(
                request,
                current_user,
                ticket_id=ticket_id,
                error_message="Select a valid review date.",
                status_code=status.HTTP_400_BAD_REQUEST,
            )
    return_url_raw = form.get("returnUrl")
    return_url = _clean_text(return_url_raw)

    if status_raw:
        try:
            status_value = await tickets_service.validate_status_choice(
                status_raw,
                allow_hidden=bool(current_user.get("is_super_admin")) or status_raw == str(ticket.get("status") or "").strip().lower(),
            )
        except ValueError as exc:
            return await main_module._render_ticket_detail(
                request,
                current_user,
                ticket_id=ticket_id,
                error_message=str(exc),
                status_code=status.HTTP_400_BAD_REQUEST,
            )
    else:
        status_value = ticket.get("status") or await tickets_service.resolve_status_or_default(None)

    if not subject_value:
        return await main_module._render_ticket_detail(
            request,
            current_user,
            ticket_id=ticket_id,
            error_message="Enter a ticket subject.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    if len(subject_value) > 255:
        return await main_module._render_ticket_detail(
            request,
            current_user,
            ticket_id=ticket_id,
            error_message="Subject must be 255 characters or fewer.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    default_priorities = {"urgent", "high", "normal", "low"}
    ticket_priority = (ticket.get("priority") or "normal").lower()
    allowed_priorities = default_priorities | {ticket_priority}
    if not priority_value:
        return await main_module._render_ticket_detail(
            request,
            current_user,
            ticket_id=ticket_id,
            error_message="Select a priority.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    if priority_value not in allowed_priorities:
        return await main_module._render_ticket_detail(
            request,
            current_user,
            ticket_id=ticket_id,
            error_message="Select a valid priority.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    if category_value and len(category_value) > 64:
        return await main_module._render_ticket_detail(
            request,
            current_user,
            ticket_id=ticket_id,
            error_message="Category must be 64 characters or fewer.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    if external_reference and len(external_reference) > 128:
        return await main_module._render_ticket_detail(
            request,
            current_user,
            ticket_id=ticket_id,
            error_message="External reference must be 128 characters or fewer.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    if shipment_tracking_url and len(shipment_tracking_url) > 500:
        return await main_module._render_ticket_detail(
            request,
            current_user,
            ticket_id=ticket_id,
            error_message="Shipment tracking URL must be 500 characters or fewer.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    requester_id: int | None = None
    requester_staff_id: int | None = None
    requester_kind: str | None = None
    requester_identifier: int | None = None
    if requester_raw:
        try:
            requester_kind, requester_identifier = _parse_requester_value(requester_raw)
        except (TypeError, ValueError):
            return await main_module._render_ticket_detail(
                request,
                current_user,
                ticket_id=ticket_id,
                error_message="Select a valid requester.",
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        if requester_kind == "user":
            requester_id = requester_identifier
            requester = await user_repo.get_user_by_id(requester_id)
            if not requester:
                return await main_module._render_ticket_detail(
                    request,
                    current_user,
                    ticket_id=ticket_id,
                    error_message="Select a valid requester.",
                    status_code=status.HTTP_400_BAD_REQUEST,
                )
        elif requester_kind == "staff":
            requester_staff_id = requester_identifier

    assigned_user_id: int | None = None
    if assigned_raw:
        try:
            assigned_user_id = int(assigned_raw)
        except (TypeError, ValueError):
            return await main_module._render_ticket_detail(
                request,
                current_user,
                ticket_id=ticket_id,
                error_message="Select a valid assignee.",
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        has_permission = await membership_repo.user_has_role_permission(
            assigned_user_id,
            tickets_service.TICKET_ASSIGNEE_PERMISSION_KEY,
        )
        if not has_permission:
            return await main_module._render_ticket_detail(
                request,
                current_user,
                ticket_id=ticket_id,
                error_message="Selected user cannot be assigned to tickets.",
                status_code=status.HTTP_400_BAD_REQUEST,
            )

    company_id: int | None = None
    if company_raw:
        try:
            company_id = int(company_raw)
        except (TypeError, ValueError):
            return await main_module._render_ticket_detail(
                request,
                current_user,
                ticket_id=ticket_id,
                error_message="Select a valid company.",
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        company_record = await company_repo.get_company_by_id(company_id)
        if not company_record:
            return await main_module._render_ticket_detail(
                request,
                current_user,
                ticket_id=ticket_id,
                error_message="Select a valid company.",
                status_code=status.HTTP_400_BAD_REQUEST,
            )

    final_company_id = company_id
    if company_raw is None:
        final_company_id = existing_company_id

    if requester_id is not None or requester_staff_id is not None:
        if final_company_id is None:
            return await main_module._render_ticket_detail(
                request,
                current_user,
                ticket_id=ticket_id,
                error_message="Link the ticket to a company before selecting a requester.",
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        allowed_requesters = await staff_repo.list_ticket_requester_options(
            final_company_id,
            current_staff_id=ticket.get("requester_staff_id"),
            current_user_id=ticket.get("requester_id"),
        )
        matched: dict[str, Any] | None = None
        if requester_kind == "staff":
            matched = next((option for option in allowed_requesters if option.get("staff_id") == requester_staff_id), None)
        else:
            matched = next((option for option in allowed_requesters if option.get("user_id") == requester_id), None)
        if not matched:
            return await main_module._render_ticket_detail(
                request,
                current_user,
                ticket_id=ticket_id,
                error_message="Select an enabled staff member on the linked company's email domains as the requester.",
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        requester_id = matched.get("user_id")
        requester_staff_id = matched.get("staff_id")

    update_fields: dict[str, Any] = {
        "subject": subject_value,
        "priority": priority_value,
        "requester_id": requester_id,
        "requester_staff_id": requester_staff_id,
        "assigned_user_id": assigned_user_id,
        "company_id": company_id,
        "category": category_value,
        "external_reference": external_reference,
        "review_date": review_date_value,
    }
    if sms_contact_raw is not None:
        update_fields["sms_contact"] = sms_contact_value
        if sms_contact_value:
            try:
                stored_sms_contact = ticket_sms.normalise_sms_contact(ticket.get("sms_contact"))
            except ValueError:
                stored_sms_contact = None
            if sms_contact_value != stored_sms_contact:
                update_fields["sms_enabled"] = 1

    raw_asset_values = form.getlist("assetIds") if hasattr(form, "getlist") else []
    selected_asset_ids: list[int] = []
    for raw_value in raw_asset_values:
        try:
            asset_id_value = int(raw_value)
        except (TypeError, ValueError):
            continue
        if asset_id_value <= 0 or asset_id_value in selected_asset_ids:
            continue
        selected_asset_ids.append(asset_id_value)

    if selected_asset_ids and final_company_id is None:
        return await main_module._render_ticket_detail(
            request,
            current_user,
            ticket_id=ticket_id,
            error_message="Link the ticket to a company before assigning assets.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    validated_asset_ids: list[int] = []
    if selected_asset_ids and final_company_id is not None:
        for asset_id in selected_asset_ids:
            asset = await assets_repo.get_asset_by_id(asset_id)
            if not asset or asset.get("company_id") != final_company_id:
                continue
            validated_asset_ids.append(asset_id)

    await tickets_repo.update_ticket(ticket_id, **update_fields)
    await tickets_repo.set_ticket_status(ticket_id, status_value)
    approval_configuration_raw = form.get("approvalConfigurationId")
    if approval_configuration_raw:
        try:
            await approval_matrix_repo.assign_to_ticket(
                ticket_id=ticket_id,
                configuration_id=int(approval_configuration_raw),
                assigned_by_user_id=int(current_user["id"]),
            )
        except (TypeError, ValueError) as exc:
            return await main_module._render_ticket_detail(
                request, current_user, ticket_id=ticket_id,
                error_message=str(exc), status_code=status.HTTP_400_BAD_REQUEST,
            )
    if shipment_tracking_url:
        try:
            await shipment_watch_service.upsert_watch(
                ticket_id=ticket_id,
                tracking_url=shipment_tracking_url,
                poll_interval_seconds=shipment_poll_interval_seconds,
                active=shipment_monitoring_enabled,
                public_comments_enabled=shipment_public_comments_enabled,
            )
        except ValueError as exc:
            return await main_module._render_ticket_detail(
                request,
                current_user,
                ticket_id=ticket_id,
                error_message=str(exc),
                status_code=status.HTTP_400_BAD_REQUEST,
            )
    else:
        await shipment_watch_service.set_watch_active(ticket_id, False)
    if description_raw is not None:
        await tickets_service.update_ticket_description(ticket_id, description_value)
    tickets_service.schedule_ticket_ai_refresh(ticket_id)
    await tickets_service.broadcast_ticket_event(action="updated", ticket_id=ticket_id)
    await tickets_service.emit_ticket_details_updated_event(
        ticket_id,
        actor_type="technician",
        actor=current_user,
    )

    await tickets_repo.replace_ticket_assets(ticket_id, validated_asset_ids)
    await tickets_service.emit_ticket_assigned_event(
        ticket_id,
        before=ticket.get("assigned_user_id"),
        after=assigned_user_id,
        actor_type="technician",
        actor=current_user,
    )
    await tickets_service.emit_ticket_closed_event(
        ticket_id,
        before=ticket.get("status"),
        after=status_value,
        actor_type="technician",
        actor=current_user,
    )

    message = "Ticket details updated."
    destination = f"/admin/tickets/{ticket_id}"
    safe_return_url = _safe_local_redirect_target(return_url, fallback="")
    if safe_return_url.startswith(f"/admin/tickets/{ticket_id}"):
        destination = safe_return_url

    return flash_redirect(destination, message, "success")


@router.post(
    "/admin/tickets/{ticket_id:int}/assets/{asset_id:int}/confirm",
    response_class=HTMLResponse,
)
async def admin_confirm_suggested_asset(ticket_id: int, asset_id: int, request: Request):
    """Promote an automation suggestion to an explicitly linked ticket asset."""
    main_module = _main()
    _current_user, redirect = await main_module._require_helpdesk_page(request)
    if redirect:
        return redirect
    if not await tickets_repo.get_ticket(ticket_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")
    confirmed = await tickets_repo.confirm_ticket_suggested_asset(ticket_id, asset_id)
    if not confirmed:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Asset suggestion not found")
    await tickets_service.broadcast_ticket_event(action="updated", ticket_id=ticket_id)
    return flash_redirect(
        f"/admin/tickets/{ticket_id}", "Suggested asset linked to ticket.", "success"
    )


@router.post("/admin/tickets/{ticket_id:int}/ai/reprocess", response_class=JSONResponse)
async def admin_reprocess_ticket_ai(ticket_id: int, request: Request):
    main_module = _main()
    current_user, redirect = await main_module._require_super_admin_page(request)
    if redirect:
        return redirect

    ticket = await tickets_repo.get_ticket(ticket_id)
    if not ticket:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")

    is_closed = str(ticket.get("status") or "").strip().lower() == "closed"
    # An explicit reprocess runs now, so any debounced refresh is redundant.
    tickets_service.cancel_pending_ticket_ai_refresh(ticket_id)
    try:
        if is_closed:
            await tickets_service.refresh_ticket_ai_tags(ticket_id)
        else:
            await tickets_service.refresh_ticket_ai_insights(ticket_id)
    except Exception as exc:  # pragma: no cover - defensive against unexpected failures
        log_error(
            "Failed to queue ticket AI refresh",
            ticket_id=ticket_id,
            user_id=current_user.get("id"),
            error=str(exc),
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Unable to refresh AI tags." if is_closed else "Unable to refresh AI summary and tags.",
        ) from exc

    message = (
        "AI tags will be regenerated shortly."
        if is_closed
        else "AI summary and tags will be regenerated shortly."
    )
    return JSONResponse({"status": "queued", "message": message})


@router.post("/admin/tickets/{ticket_id:int}/resolution-steps", response_class=HTMLResponse)
async def admin_update_resolution_steps(ticket_id: int, request: Request):
    """Save technician-edited resolution steps and refresh their RAG document."""
    main_module = _main()
    current_user, redirect = await main_module._require_helpdesk_page(request)
    if redirect:
        return redirect
    ticket = await tickets_repo.get_ticket(ticket_id)
    if not ticket:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")
    form = await parse_csrf_form(request)
    sanitized = sanitize_rich_text(str(form.get("resolutionSteps") or ""))
    await tickets_repo.update_ticket(
        ticket_id,
        resolution_steps=sanitized.html if sanitized.has_rich_content else None,
        resolution_steps_status="succeeded",
        resolution_steps_source="manually_edited",
        resolution_steps_updated_at=datetime.now(timezone.utc),
    )
    from app.services import rag_outbox
    await rag_outbox.enqueue("tickets", ticket_id)
    return flash_redirect(f"/admin/tickets/{ticket_id}", "Resolution steps saved.", "success")


@router.post("/admin/tickets/{ticket_id:int}/resolution-steps/reprocess", response_class=JSONResponse)
async def admin_reprocess_resolution_steps(ticket_id: int, request: Request):
    main_module = _main()
    _current_user, redirect = await main_module._require_helpdesk_page(request)
    if redirect:
        return redirect
    ticket = await tickets_repo.get_ticket(ticket_id)
    if not ticket:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")
    if str(ticket.get("status") or "").casefold() not in {"resolved", "closed"}:
        raise HTTPException(status_code=409, detail="Resolution steps are available for resolved or closed tickets.")
    await tickets_service.refresh_ticket_resolution_steps(ticket_id, force=True)
    return JSONResponse({"status": "queued", "message": "Resolution steps will be regenerated shortly."})


@router.post("/admin/tickets/{ticket_id:int}/replies/{reply_id:int}/resolution-step", response_class=HTMLResponse)
async def admin_toggle_reply_resolution_step(ticket_id: int, reply_id: int, request: Request):
    main_module = _main()
    _current_user, redirect = await main_module._require_helpdesk_page(request)
    if redirect:
        return redirect
    form = await parse_csrf_form(request)
    requested_state = str(form.get("state") or "").casefold()
    if requested_state not in {"resolution", "excluded", "neutral"}:
        requested_state = "resolution" if str(form.get("flagged") or "").casefold() in {"1", "true", "on", "yes"} else "neutral"
    flagged = requested_state == "resolution"
    excluded = requested_state == "excluded"
    if not await tickets_repo.set_reply_resolution_step(reply_id, ticket_id, flagged, excluded):
        raise HTTPException(status_code=404, detail="Ticket reply not found")
    message = {
        "resolution": "Reply marked as a resolution step.",
        "excluded": "Reply excluded from resolution step generation.",
        "neutral": "Reply returned to normal resolution step consideration.",
    }[requested_state]
    return flash_redirect(f"/admin/tickets/{ticket_id}#conversation", message, "success")


@router.post("/admin/tickets/{ticket_id:int}/replies/{reply_id:int}/billable", response_class=HTMLResponse)
async def admin_set_reply_billable(ticket_id: int, reply_id: int, request: Request):
    """Mark a conversation entry's recorded time as billable or non-billable."""
    main_module = _main()
    current_user, redirect = await main_module._require_helpdesk_page(request)
    if redirect:
        return redirect
    form = await parse_csrf_form(request)
    requested_state = str(form.get("state") or "").casefold()
    if requested_state not in {"billable", "nonbillable"}:
        raise HTTPException(status_code=400, detail="Choose billable or non-billable.")
    ticket = await tickets_repo.get_ticket(ticket_id)
    if not ticket:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")
    destination = f"/admin/tickets/{ticket_id}#conversation"
    if ticket.get("xero_invoice_number"):
        return flash_redirect(
            destination,
            "This ticket has been invoiced, so its time entries can no longer be changed.",
            "error",
        )
    reply = await tickets_repo.get_reply_by_id(reply_id)
    if not reply or reply.get("ticket_id") != ticket_id:
        raise HTTPException(status_code=404, detail="Ticket reply not found")
    is_billable = requested_state == "billable"
    if not await tickets_repo.update_reply(reply_id, is_billable=is_billable):
        raise HTTPException(status_code=404, detail="Ticket reply not found")
    await tickets_service.emit_ticket_updated_event(
        ticket_id,
        actor_type="technician",
        actor=current_user,
    )
    try:
        from app.services import solidtime as solidtime_service

        solidtime_service.schedule_reply_sync(int(reply_id))
    except Exception as exc:  # pragma: no cover - defensive logging
        log_debug("Solidtime reply sync scheduling failed", reply_id=reply_id, error=str(exc))
    message = "Entry marked as billable." if is_billable else "Entry marked as non-billable."
    return flash_redirect(destination, message, "success")


@router.post("/admin/tickets/{ticket_id:int}/history/{entry_type}/{entry_id:int}/delete", response_class=HTMLResponse)
async def admin_delete_history_entry(ticket_id: int, entry_type: str, entry_id: int, request: Request):
    """Only super admins may remove entries from a ticket's conversation."""
    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    form = await parse_csrf_form(request)
    if not await tickets_repo.get_ticket(ticket_id):
        raise HTTPException(status_code=404, detail="Ticket not found")
    if entry_type == "reply":
        removed = await tickets_repo.delete_reply(entry_id, ticket_id)
    elif entry_type == "call_recording":
        from app.repositories import call_recordings as call_recordings_repo

        removed = await call_recordings_repo.remove_recording_from_ticket(entry_id, ticket_id)
    else:
        raise HTTPException(status_code=404, detail="Conversation entry not found")
    if not removed:
        raise HTTPException(status_code=404, detail="Conversation entry not found")
    await audit_service.record(
        action="ticket.history.delete",
        request=request,
        user_id=int(current_user["id"]),
        entity_type="ticket",
        entity_id=ticket_id,
        metadata={"entry_type": entry_type, "entry_id": entry_id},
    )
    await tickets_service.broadcast_ticket_event(action="updated", ticket_id=ticket_id)
    # Only allow the two known ticket pages as redirect destinations.
    destination = f"/tickets/{ticket_id}" if form.get("view") == "portal" else f"/admin/tickets/{ticket_id}"
    return flash_redirect(f"{destination}#conversation", "Conversation entry deleted.", "success")


@router.post("/admin/tickets/{ticket_id:int}/delete", response_class=HTMLResponse)
async def admin_delete_ticket(ticket_id: int, request: Request):
    main_module = _main()
    current_user, redirect = await main_module._require_super_admin_page(request)
    if redirect:
        return redirect

    ticket = await tickets_repo.get_ticket(ticket_id)
    if not ticket:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")

    try:
        await tickets_repo.delete_ticket(ticket_id)
    except Exception as exc:  # pragma: no cover - defensive logging
        log_error("Failed to delete ticket", ticket_id=ticket_id, error=str(exc))
        return await main_module._render_ticket_detail(
            request,
            current_user,
            ticket_id=ticket_id,
            error_message="Unable to delete the ticket. Please try again.",
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )

    log_info(
        "Ticket deleted",
        ticket_id=ticket_id,
        deleted_by=current_user.get("id") if current_user else None,
    )
    await tickets_service.broadcast_ticket_event(action="deleted", ticket_id=ticket_id)

    message = f"Ticket {ticket_id} deleted."
    return flash_redirect("/admin/tickets", message, "success")


@router.post("/admin/tickets/bulk-edit", response_class=HTMLResponse)
async def admin_bulk_edit_tickets(request: Request):
    main_module = _main()
    current_user, redirect = await main_module._require_helpdesk_page(request)
    if redirect:
        return redirect

    form = await request.form()
    raw_ids = form.getlist("ticketIds")
    ticket_ids: list[int] = []
    seen: set[int] = set()
    for raw in raw_ids:
        try:
            identifier = int(raw)
        except (TypeError, ValueError):
            continue
        if identifier <= 0 or identifier in seen:
            continue
        seen.add(identifier)
        ticket_ids.append(identifier)

    if not ticket_ids:
        return await main_module._render_tickets_dashboard(
            request,
            current_user,
            error_message="Select at least one ticket to update.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    status_raw = str(form.get("status", "")).strip()
    try:
        status_value = await tickets_service.validate_status_choice(
            status_raw,
            allow_hidden=bool(current_user.get("is_super_admin")),
        )
    except ValueError as exc:
        return await main_module._render_tickets_dashboard(
            request,
            current_user,
            error_message=str(exc),
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    try:
        before = {ticket_id: await tickets_repo.get_ticket(ticket_id) or {} for ticket_id in ticket_ids}
        updated_count = await tickets_repo.set_tickets_status(ticket_ids, status_value)
    except Exception as exc:  # pragma: no cover - defensive logging
        log_error("Failed to bulk edit tickets", ticket_ids=ticket_ids, status=status_value, error=str(exc))
        return await main_module._render_tickets_dashboard(
            request,
            current_user,
            error_message="Unable to update the selected tickets. Please try again.",
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )

    for ticket_id in ticket_ids:
        await tickets_service.broadcast_ticket_event(action="updated", ticket_id=ticket_id)
        await tickets_service.emit_ticket_updated_event(
            ticket_id,
            actor_type="technician",
            actor=current_user,
        )
        await tickets_service.emit_ticket_closed_event(
            ticket_id,
            before=before[ticket_id].get("status"),
            after=status_value,
            actor_type="technician",
            actor=current_user,
        )

    message_suffix = "ticket" if updated_count == 1 else "tickets"
    redirect_message = f"Updated {updated_count} {message_suffix}."
    if updated_count < len(ticket_ids):
        redirect_message += " Some selected tickets were not found."

    return_url_raw = form.get("returnUrl")
    return_url = str(return_url_raw) if isinstance(return_url_raw, str) else ""
    destination = _safe_local_redirect_target(return_url, fallback="") or "/admin/tickets"
    return flash_redirect(destination, redirect_message, "success")


@router.post("/admin/tickets/bulk-delete", response_class=HTMLResponse)
async def admin_bulk_delete_tickets(request: Request):
    main_module = _main()
    current_user, redirect = await main_module._require_super_admin_page(request)
    if redirect:
        return redirect

    form = await request.form()
    raw_ids = form.getlist("ticketIds")
    ticket_ids: list[int] = []
    seen: set[int] = set()
    for raw in raw_ids:
        try:
            identifier = int(raw)
        except (TypeError, ValueError):
            continue
        if identifier <= 0 or identifier in seen:
            continue
        seen.add(identifier)
        ticket_ids.append(identifier)

    if not ticket_ids:
        return await main_module._render_tickets_dashboard(
            request,
            current_user,
            error_message="Select at least one ticket to delete.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    try:
        deleted_count = await tickets_repo.delete_tickets(ticket_ids)
    except Exception as exc:  # pragma: no cover - defensive logging
        log_error(
            "Failed to bulk delete tickets",
            ticket_ids=ticket_ids,
            error=str(exc),
        )
        return await main_module._render_tickets_dashboard(
            request,
            current_user,
            error_message="Unable to delete the selected tickets. Please try again.",
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )

    if deleted_count == 0:
        return await main_module._render_tickets_dashboard(
            request,
            current_user,
            error_message="No matching tickets were found to delete.",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    log_info(
        "Tickets bulk deleted",
        deleted_count=deleted_count,
        deleted_by=current_user.get("id") if current_user else None,
        ticket_ids=ticket_ids,
    )
    await tickets_service.broadcast_ticket_event(action="deleted")

    message_suffix = "ticket" if deleted_count == 1 else "tickets"
    redirect_message = f"Deleted {deleted_count} {message_suffix}."
    if deleted_count < len(ticket_ids):
        redirect_message = (
            f"Deleted {deleted_count} {message_suffix}."
            " Some selected tickets were not found."
        )

    return_url_raw = form.get("returnUrl")
    return_url = str(return_url_raw) if isinstance(return_url_raw, str) else ""
    safe_return_url = _safe_local_redirect_target(return_url, fallback="")
    if safe_return_url:
        destination = safe_return_url
    else:
        destination = "/admin/tickets"

    return flash_redirect(destination, redirect_message, "success")



def _ticket_template_context(ticket: Mapping[str, Any], company_variables: Mapping[str, str] | None = None) -> dict[str, Any]:
    requester_name = str(ticket.get("requester_name") or ticket.get("requester_display_name") or "").strip()
    requester_email = str(ticket.get("requester_email") or "").strip()
    return {
        "ticket": dict(ticket),
        "requester": {"name": requester_name, "email": requester_email},
        "company": {
            "name": str(ticket.get("company_name") or "").strip(),
            "variables": dict(company_variables or {}),
        },
    }


async def _ticket_canned_response_form_values(request: Request) -> tuple[str | None, str | None, str | None]:
    form = await request.form()
    title = str(form.get("title") or "").strip()
    body = str(form.get("body") or "").strip()
    if not title or not body:
        return None, None, "Enter both a title and reply text for the canned response."
    if len(title) > 255:
        return None, None, "Canned response title cannot exceed 255 characters."
    return title, body, None


async def _create_ticket_canned_response_from_form(request: Request, current_user: Mapping[str, Any]) -> str | None:
    title, body, error_message = await _ticket_canned_response_form_values(request)
    if error_message:
        return error_message
    user_id = _main()._get_current_user_id(current_user)
    await canned_responses_repo.create_response(title=str(title), body=str(body), created_by_user_id=user_id)
    return None


@router.post("/admin/tickets/canned-responses", response_class=HTMLResponse)
async def admin_create_global_ticket_canned_response(request: Request):
    main_module = _main()
    current_user, redirect = await main_module._require_helpdesk_page(request)
    if redirect:
        return redirect
    error_message = await _create_ticket_canned_response_from_form(request, current_user)
    if error_message:
        return flash_redirect("/admin/tickets", error_message, "error")
    return flash_redirect("/admin/tickets", "Canned response created.", "success")


@router.post("/admin/tickets/canned-responses/{response_id:int}", response_class=HTMLResponse)
async def admin_update_global_ticket_canned_response(response_id: int, request: Request):
    main_module = _main()
    current_user, redirect = await main_module._require_helpdesk_page(request)
    if redirect:
        return redirect
    title, body, error_message = await _ticket_canned_response_form_values(request)
    if error_message:
        return flash_redirect("/admin/tickets", error_message, "error")
    updated = await canned_responses_repo.update_response(
        response_id=response_id,
        title=str(title),
        body=str(body),
    )
    if updated is None:
        return flash_redirect("/admin/tickets", "Canned response not found.", "error")
    return flash_redirect("/admin/tickets", "Canned response updated.", "success")


@router.post("/admin/tickets/canned-responses/{response_id:int}/delete", response_class=HTMLResponse)
async def admin_delete_global_ticket_canned_response(response_id: int, request: Request):
    main_module = _main()
    current_user, redirect = await main_module._require_helpdesk_page(request)
    if redirect:
        return redirect
    deleted = await canned_responses_repo.delete_response(response_id)
    if not deleted:
        return flash_redirect("/admin/tickets", "Canned response not found.", "error")
    return flash_redirect("/admin/tickets", "Canned response deleted.", "success")


@router.post("/admin/tickets/{ticket_id:int}/canned-responses", response_class=HTMLResponse)
async def admin_create_ticket_canned_response(ticket_id: int, request: Request):
    main_module = _main()
    current_user, redirect = await main_module._require_helpdesk_page(request)
    if redirect:
        return redirect
    error_message = await _create_ticket_canned_response_from_form(request, current_user)
    if error_message:
        return await main_module._render_ticket_detail(
            request,
            current_user,
            ticket_id=ticket_id,
            error_message=error_message,
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    return local_redirect(f"/admin/tickets/{ticket_id}")


@router.get("/admin/tickets/{ticket_id:int}/canned-responses", response_class=JSONResponse)
async def admin_list_ticket_canned_responses(ticket_id: int, request: Request):
    main_module = _main()
    current_user, redirect = await main_module._require_helpdesk_page(request)
    if redirect:
        return JSONResponse({"detail": "Authentication required"}, status_code=status.HTTP_401_UNAUTHORIZED)
    ticket = await tickets_repo.get_ticket(ticket_id)
    if not ticket:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")
    enriched_ticket = await tickets_service._enrich_ticket_context(ticket)
    from app.repositories import company_variables as company_variables_repo

    company_id = enriched_ticket.get("company_id")
    company_variables = (
        await company_variables_repo.value_map(int(company_id)) if company_id is not None else {}
    )
    context = _ticket_template_context(enriched_ticket, company_variables)
    responses = []
    for response in await canned_responses_repo.list_responses():
        body = str(response.get("body") or "")
        responses.append({
            "id": response["id"],
            "title": response["title"],
            "body": message_template_service.render_content(
                body, await message_template_service.with_tray_deployment_url(body, context)
            ),
        })
    return JSONResponse({"responses": responses})

def _reply_email_choice(form: Any, field: str) -> bool:
    """Read an "Email requester/watchers" tick box, defaulting to sending.

    The composer posts ``replyEmailChoices`` alongside the tick boxes, so an
    absent box only means "unticked" when that marker is present; other
    clients that never offered the choice keep emailing everyone.
    """

    if not form.get("replyEmailChoices"):
        return True
    return str(form.get(field, "")).lower() in {"1", "true", "on", "yes"}


_SMS_SKIPPED_PREFIX = "Reply posted, but it wasn't sent by SMS: "


async def _send_reply_by_sms(
    ticket: Mapping[str, Any],
    *,
    reply_id: int,
    reply_html: str,
    attachments: Sequence[Mapping[str, Any]],
    sent_by_user_id: int | None,
) -> tuple[str, bool]:
    """Schedule the SMS for a saved reply; returns ``(flash text, is_warning)``.

    The reply is already stored, so any problem here becomes a warning and
    never an error response. No numbers or message text are logged.
    """

    ticket_id = int(ticket["id"])
    try:
        option = await ticket_reply_sms.reply_sms_option(ticket)
        if not option.available:
            return (
                _SMS_SKIPPED_PREFIX + "this ticket has no SMS numbers or SMS Gate isn't set up.",
                True,
            )
        try:
            sms_gate_config.require_config()
        except sms_gate_config.SMSGateNotConfigured:
            return _SMS_SKIPPED_PREFIX + "SMS Gate isn't fully set up.", True
        from app.services.modules import _sms_plain_text

        text = _sms_plain_text(reply_html)
        pictures, not_sent = ticket_reply_sms.split_pictures(attachments)
        if not text and not pictures:
            return "Reply posted, but there was nothing to send by SMS.", True
        pending_log_ids = await ticket_reply_sms.queue_reply_sms(
            ticket_id=ticket_id,
            reply_id=reply_id,
            text=text,
            phone_numbers=option.numbers,
            sent_by_user_id=sent_by_user_id,
        )
        ticket_reply_sms.schedule_reply_sms(
            ticket_id=ticket_id,
            reply_id=reply_id,
            text=text,
            phone_numbers=option.numbers,
            attachment_ids=[int(item["id"]) for item in attachments if item.get("id") is not None],
            sent_by_user_id=sent_by_user_id,
            pending_log_ids=pending_log_ids,
        )
        if not ticket.get("sms_enabled"):
            await tickets_repo.update_ticket(ticket_id, sms_enabled=1)
    except Exception as exc:
        log_error(
            "Failed to send ticket reply by SMS",
            ticket_id=ticket_id,
            error_type=type(exc).__name__,
        )
        return _SMS_SKIPPED_PREFIX + "something went wrong while sending.", True
    message = "Reply posted and sending by SMS."
    names = [str(item.get("original_filename") or "file") for item in not_sent]
    if names:
        message += " These files stay on the ticket only: " + ", ".join(names) + "."
    return message, False


@router.post("/admin/tickets/{ticket_id:int}/replies", response_class=HTMLResponse)
async def admin_create_ticket_reply(ticket_id: int, request: Request):
    main_module = _main()
    current_user, redirect = await main_module._require_helpdesk_page(request)
    if redirect:
        return redirect
    form = await parse_csrf_form(request)
    body_value = form.get("body", "")
    body_raw = str(body_value) if isinstance(body_value, str) else ""
    is_internal = str(form.get("isInternal", "")).lower() in {"1", "true", "on", "yes"}
    is_resolution_step = str(form.get("isResolutionStep", "")).lower() in {"1", "true", "on", "yes"}
    is_not_resolution_step = str(form.get("isNotResolutionStep", "")).lower() in {"1", "true", "on", "yes"}
    if is_not_resolution_step:
        is_resolution_step = False
    send_sms = not is_internal and str(form.get("sendSms", "")).lower() in {"1", "true", "on", "yes"}
    email_requester = _reply_email_choice(form, "emailRequester")
    email_watchers = _reply_email_choice(form, "emailWatchers")
    minutes_input_raw = form.get("minutesSpent", "")
    minutes_input = str(minutes_input_raw).strip() if isinstance(minutes_input_raw, str) else ""
    minutes_spent: int | None = None
    if minutes_input:
        try:
            minutes_candidate = int(minutes_input)
        except (TypeError, ValueError):
            return await main_module._render_ticket_detail(
                request,
                current_user,
                ticket_id=ticket_id,
                error_message="Enter the time spent in minutes as a whole number.",
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        if minutes_candidate < 0:
            return await main_module._render_ticket_detail(
                request,
                current_user,
                ticket_id=ticket_id,
                error_message="Minutes cannot be negative.",
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        if minutes_candidate > 1440:
            return await main_module._render_ticket_detail(
                request,
                current_user,
                ticket_id=ticket_id,
                error_message="Minutes cannot exceed 1440 per reply.",
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        minutes_spent = minutes_candidate
    is_billable = str(form.get("isBillable", "")).lower() in {"1", "true", "on", "yes"}
    labour_type_raw = form.get("labourTypeId")
    labour_type_id: int | None = None
    if isinstance(labour_type_raw, str):
        labour_type_text = labour_type_raw.strip()
        if labour_type_text:
            try:
                labour_candidate = int(labour_type_text)
            except (TypeError, ValueError):
                return await main_module._render_ticket_detail(
                    request,
                    current_user,
                    ticket_id=ticket_id,
                    error_message="Select a valid labour type.",
                    status_code=status.HTTP_400_BAD_REQUEST,
                )
            if labour_candidate <= 0:
                return await main_module._render_ticket_detail(
                    request,
                    current_user,
                    ticket_id=ticket_id,
                    error_message="Select a valid labour type.",
                    status_code=status.HTTP_400_BAD_REQUEST,
                )
            labour_record = await labour_types_service.get_labour_type(labour_candidate)
            if not labour_record:
                return await main_module._render_ticket_detail(
                    request,
                    current_user,
                    ticket_id=ticket_id,
                    error_message="Selected labour type could not be found.",
                    status_code=status.HTTP_400_BAD_REQUEST,
                )
            labour_type_id = labour_candidate
    if minutes_spent and minutes_spent > 0 and labour_type_id is None:
        default_labour = await labour_types_service.get_default_labour_type()
        if default_labour:
            labour_type_id = default_labour.get("id")
    ticket = await tickets_repo.get_ticket(ticket_id)
    if not ticket:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")

    assignment_error = tickets_service.reply_assignment_error(
        ticket, is_internal=is_internal
    )
    if assignment_error:
        return await main_module._render_ticket_detail(
            request,
            current_user,
            ticket_id=ticket_id,
            reply_error=assignment_error,
            reply_body=body_raw,
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    status_definitions = await tickets_service.list_status_definitions()
    selectable_status_definitions = [
        definition
        for definition in status_definitions
        if (
            bool(current_user.get("is_super_admin"))
            and not definition.hide_from_admins
        ) or (
            not bool(current_user.get("is_super_admin"))
            and not definition.hide_from_technicians
        )
    ]
    valid_reply_statuses = {definition.tech_status for definition in selectable_status_definitions}
    selected_reply_status = get_last_form_value(form, "replyStatus")
    reply_status = str(selected_reply_status or "").strip().lower() or None
    if reply_status is not None and reply_status not in valid_reply_statuses:
        return await main_module._render_ticket_detail(
            request,
            current_user,
            ticket_id=ticket_id,
            error_message="Select a valid ticket status for the reply.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    if ticket.get("xero_invoice_number"):
        return await main_module._render_ticket_detail(
            request,
            current_user,
            ticket_id=ticket_id,
            error_message="Cannot add replies to a billed ticket. This ticket has been invoiced and closed.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    try:
        author_id_for_inline = current_user.get("id")
        if not isinstance(author_id_for_inline, int):
            try:
                author_id_for_inline = int(author_id_for_inline)
            except (TypeError, ValueError, AttributeError):
                author_id_for_inline = None
        body_raw, inline_attachments = await attachments_service.persist_inline_images_for_ticket_body(
            ticket_id,
            body_raw,
            access_level="closed",
            uploaded_by_user_id=author_id_for_inline,
        )
    except (ValueError, IOError) as exc:
        log_error("Failed to save inline image attachment", ticket_id=ticket_id, error=str(exc))
        return await main_module._render_ticket_detail(
            request,
            current_user,
            ticket_id=ticket_id,
            error_message="Unable to save one of the images in the reply. Please try a smaller supported image.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    sanitized_body = sanitize_rich_text(body_raw)
    if not sanitized_body.has_rich_content:
        return await main_module._render_ticket_detail(
            request,
            current_user,
            ticket_id=ticket_id,
            error_message="Enter a reply before submitting.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    has_failed_attachments = False
    sms_note: tuple[str, bool] | None = None
    try:
        author_id = current_user.get("id")
        if not isinstance(author_id, int):
            try:
                author_id = int(author_id)
            except (TypeError, ValueError, AttributeError):
                author_id = None
        created_reply = await tickets_repo.create_reply(
            ticket_id=ticket_id,
            author_id=author_id,
            body=sanitized_body.html,
            is_internal=is_internal,
            minutes_spent=minutes_spent,
            is_billable=is_billable,
            labour_type_id=labour_type_id,
            is_resolution_step=is_resolution_step,
            is_not_resolution_step=is_not_resolution_step,
        )
        created_reply_id = created_reply.get("id") if created_reply else None
        if not is_internal:
            await ai_outcomes.record_reply(ticket_id, user_id=author_id, body=sanitized_body.html)
        if created_reply_id is not None and inline_attachments:
            await attachments_repo.link_to_reply(
                [int(item["id"]) for item in inline_attachments if item.get("id") is not None],
                int(created_reply_id),
            )
        mentioned_user_ids = await _valid_mentioned_user_ids(ticket, _parse_mentioned_user_ids(form))
        if mentioned_user_ids:
            await tickets_repo.bulk_add_watchers(ticket_id, mentioned_user_ids)
        reply_attachments: list[dict[str, Any]] = []
        attachments = form.getlist("attachments")
        if attachments:
            for attachment in attachments:
                filename = (attachment.filename or "") if attachment else ""
                if filename:
                    try:
                        saved_attachment = await attachments_service.save_uploaded_file(
                            ticket_id=ticket_id,
                            file=attachment,
                            access_level="closed",
                            uploaded_by_user_id=author_id,
                            reply_id=int(created_reply_id) if created_reply_id is not None else None,
                        )
                        if saved_attachment:
                            reply_attachments.append(saved_attachment)
                    except Exception as exc:  # pragma: no cover - defensive logging
                        log_error(
                            "Failed to save attachment",
                            ticket_id=ticket_id,
                            filename=filename,
                            error=str(exc),
                        )
                        has_failed_attachments = True
                else:
                    # Browsers include an empty multipart field for the file input
                    # when no files are selected. That is not an upload failure;
                    # only named files that fail during save should affect the
                    # success message.
                    continue
        # Technicians should not be automatically added as ticket watchers when replying.
        if reply_status:
            await tickets_repo.set_ticket_status(ticket_id, reply_status)
            if reply_status in {"resolved", "closed"}:
                await tickets_service.refresh_ticket_resolution_steps(ticket_id)
        tickets_service.schedule_ticket_ai_refresh(ticket_id)
        await tickets_service.broadcast_ticket_event(action="reply", ticket_id=ticket_id)
        reply_event_payload = dict(created_reply)
        reply_event_payload["email_requester"] = email_requester
        reply_event_payload["email_watchers"] = email_watchers
        if reply_attachments:
            reply_event_payload["attachments"] = reply_attachments
        await tickets_service.emit_ticket_updated_event(
            ticket_id,
            actor_type="technician",
            actor=current_user,
            reply=reply_event_payload,
        )
        await tickets_service.emit_ticket_replied_event(
            ticket_id,
            actor_type="technician",
            actor=current_user,
            reply=reply_event_payload,
        )
        await tickets_service.emit_ticket_closed_event(
            ticket_id,
            before=ticket.get("status"),
            after=reply_status,
            actor_type="technician",
            actor=current_user,
        )
        if send_sms and created_reply_id is not None:
            sms_note = await _send_reply_by_sms(
                ticket,
                reply_id=int(created_reply_id),
                reply_html=sanitized_body.html,
                attachments=[*inline_attachments, *reply_attachments],
                sent_by_user_id=author_id,
            )
    except Exception as exc:  # pragma: no cover - defensive logging
        log_error("Failed to create ticket reply", error=str(exc))
        return await main_module._render_ticket_detail(
            request,
            current_user,
            ticket_id=ticket_id,
            error_message="Unable to save the reply. Please try again.",
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )
    message_text = "Reply posted."
    variant: Literal["success", "warning"] = "success"
    if sms_note is not None:
        note_text, note_is_warning = sms_note
        message_text = note_text
        if note_is_warning:
            variant = "warning"
        if has_failed_attachments:
            message_text += " Some attachments also failed to upload."
    elif has_failed_attachments:
        message_text = "Reply posted, but some attachments failed to upload."
    return flash_redirect(f"/admin/tickets/{ticket_id}", message_text, variant)


# ---------------------------------------------------------------------------
# Custom ticket details
# ---------------------------------------------------------------------------

_CUSTOM_FIELDS_PAGE = "/admin/tickets/custom-fields"


async def _require_custom_field_admin(request: Request):
    main_module = _main()
    current_user, redirect = await main_module._require_helpdesk_page(request)
    if redirect:
        return None, redirect
    if not current_user.get("is_super_admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Super admin access required")
    return current_user, None


@router.get("/admin/tickets/custom-fields", response_class=HTMLResponse)
async def admin_ticket_custom_fields_page(request: Request):
    current_user, redirect = await _require_custom_field_admin(request)
    if redirect:
        return redirect
    definitions = await ticket_custom_fields_repo.list_definitions()
    usage = await ticket_custom_fields_repo.count_values_by_field()
    for definition in definitions:
        definition["usage_count"] = usage.get(definition["id"], 0)
    return await _main()._render_template(
        "admin/ticket_custom_fields.html",
        request,
        current_user,
        extra={
            "title": "Custom ticket details",
            "definitions": definitions,
            "field_types": ticket_custom_fields_service.FIELD_TYPES,
            "field_type_help": ticket_custom_fields_service.FIELD_TYPE_HELP,
            "visibilities": ticket_custom_fields_service.VISIBILITIES,
            "visibility_help": ticket_custom_fields_service.VISIBILITY_HELP,
            "option_types": sorted(ticket_custom_fields_service.OPTION_TYPES),
            "max_rating": ticket_custom_fields_service.custom_forms.MAX_RATING,
        },
    )


@router.post("/admin/tickets/custom-fields", response_class=HTMLResponse)
async def admin_save_ticket_custom_field(request: Request):
    current_user, redirect = await _require_custom_field_admin(request)
    if redirect:
        return redirect
    form = await request.form()
    raw_id = str(form.get("field_id") or "").strip()
    definition_id = int(raw_id) if raw_id.isdigit() else None
    data = {key: form.get(key) for key in (
        "label", "field_key", "help_text", "field_type", "visibility", "sort_order", "rating_max",
    )}
    data["options"] = form.get("options_json") or ""
    for flag in ("editable", "show_in_list", "is_active"):
        data[flag] = bool(form.get(flag))
    previous = await ticket_custom_fields_repo.get_definition(definition_id) if definition_id else None
    saved_id, errors = await ticket_custom_fields_service.save_definition(data, definition_id=definition_id)
    if errors:
        return flash_redirect(_CUSTOM_FIELDS_PAGE, " ".join(errors), "error")
    await audit_service.log_action(
        action="ticket_custom_field.update" if previous else "ticket_custom_field.create",
        user_id=current_user.get("id"),
        entity_type="ticket_custom_field",
        entity_id=saved_id,
        previous_value=previous,
        new_value=await ticket_custom_fields_repo.get_definition(saved_id) if saved_id else None,
        request=request,
    )
    return flash_redirect(_CUSTOM_FIELDS_PAGE, "Custom ticket detail saved.", "success")


@router.post("/admin/tickets/custom-fields/{field_id:int}/delete", response_class=HTMLResponse)
async def admin_delete_ticket_custom_field(field_id: int, request: Request):
    current_user, redirect = await _require_custom_field_admin(request)
    if redirect:
        return redirect
    previous = await ticket_custom_fields_repo.get_definition(field_id)
    if not previous:
        return flash_redirect(_CUSTOM_FIELDS_PAGE, "That field no longer exists.", "error")
    await ticket_custom_fields_repo.delete_definition(field_id)
    await audit_service.log_action(
        action="ticket_custom_field.delete",
        user_id=current_user.get("id"),
        entity_type="ticket_custom_field",
        entity_id=field_id,
        previous_value=previous,
        request=request,
    )
    return flash_redirect(_CUSTOM_FIELDS_PAGE, f"Deleted “{previous['label']}” and its saved values.", "success")


def _submitted_custom_field_values(form: Any, fields: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Read ``cf__<key>`` inputs for the keys the page listed in ``cf_keys``."""
    listed = {str(key) for key in form.getlist("cf_keys")}
    submitted: dict[str, Any] = {}
    for field in fields:
        key = field["field_key"]
        if key not in listed:
            continue
        values = [str(value) for value in form.getlist("cf__" + key)]
        if field["field_type"] == "multiselect":
            submitted[key] = values
        else:
            submitted[key] = values[-1] if values else ""
    for key in listed - {field["field_key"] for field in fields}:
        submitted[key] = ""
    return submitted


@router.post("/admin/tickets/{ticket_id:int}/custom-fields", response_class=HTMLResponse)
async def admin_save_ticket_custom_field_values(ticket_id: int, request: Request):
    main_module = _main()
    current_user, redirect = await main_module._require_helpdesk_page(request)
    if redirect:
        return redirect
    if not await tickets_repo.get_ticket(ticket_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")
    is_super_admin = bool(current_user.get("is_super_admin"))
    fields = await ticket_custom_fields_service.build_ticket_fields(
        ticket_id, is_super_admin=is_super_admin, is_staff=True
    )
    form = await request.form()
    editable = [field for field in fields if field["can_edit"]]
    submitted = _submitted_custom_field_values(form, editable)
    target = f"/admin/tickets/{ticket_id}#ticket-custom-details"
    changes, errors = await ticket_custom_fields_service.save_ticket_values(
        ticket_id,
        submitted,
        is_super_admin=is_super_admin,
        is_staff=True,
        user_id=current_user.get("id"),
    )
    if errors:
        return flash_redirect(target, " ".join(errors), "error")
    if not changes:
        return flash_redirect(target, "No custom details changed.", "info")
    await audit_service.log_action(
        action="ticket.custom_fields.update",
        user_id=current_user.get("id"),
        entity_type="ticket",
        entity_id=ticket_id,
        previous_value={change["field_key"]: change["previous"] for change in changes},
        new_value={change["field_key"]: change["value"] for change in changes},
        request=request,
    )
    try:
        await tickets_service.emit_ticket_updated_event(
            ticket_id, actor_type="technician", actor=current_user
        )
    except Exception as exc:  # pragma: no cover - the values are already saved
        log_error("Failed to emit ticket update after custom detail change", ticket_id=int(ticket_id), error=str(exc))
    return flash_redirect(target, "Custom details saved.", "success")


__all__ = ["router"]
