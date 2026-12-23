"""Public-portal ticket routes for the ``tickets`` feature pack.

Mirrors the routes that used to live in ``app/main.py``:

* ``GET  /tickets/new``           — redirect to ``/tickets#new`` (opens the create modal).
* ``GET  /tickets``               — portal ticket list.
* ``POST /tickets``               — create a ticket from the portal.
* ``GET  /tickets/{ticket_id}``   — portal ticket detail.
* ``POST /tickets/{ticket_id}/replies`` — post a reply from the portal.
* ``POST /tickets/{ticket_id}/resolve`` — end user marks their issue resolved.
* ``POST /tickets/suggestions``   — KB articles and resolved tickets for a draft.
* ``POST /tickets/suggestions/answer`` — an answer, a form and missing details for a draft.
* ``POST /tickets/suggestions/feedback`` — record "Did this fix it?" answers.

URLs and behaviour are intentionally identical to the previous in-line
handlers so external links, bookmarks, and tests keep working after
the migration.  Helpers and service dependencies are imported lazily
from ``app.main`` and the existing service modules; see the pack
``__init__`` for the rationale.
"""

from __future__ import annotations

from typing import Any, Mapping

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from app.core.logging import log_error
from app.features.tickets.form_helpers import get_last_form_value
from app.security.csrf import parse_csrf_form
from app.security.flash import flash_redirect
from app.repositories import ticket_views as ticket_views_repo
from app.repositories import staff as staff_repo
from app.repositories import tickets as tickets_repo
from app.services import audit as audit_service
from app.services import company_access
from app.services import ticket_attachments as attachments_service
from app.services import ai_outcomes
from app.services import ticket_deflection
from app.services import ticket_form_help
from app.services import tickets as tickets_service
from app.services.sanitization import sanitize_rich_text


router = APIRouter(tags=["Tickets"])


def _parse_mentioned_user_ids(form) -> list[int]:
    raw_values: list[object] = []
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


def _main():
    """Return the ``app.main`` module.

    The helpers we depend on (``_require_authenticated_user`` etc.) are
    defined there.  We import lazily so the pack file can be imported
    in isolation by tests without dragging in the full app.
    """

    from app import main as main_module

    return main_module


async def _require_portal_ticket_write_access(
    request: Request,
    user: Mapping[str, Any],
    ticket: Mapping[str, Any],
    user_id: int,
) -> tuple[bool, bool, bool]:
    """Raise 404 unless ``user`` may reply to or update ``ticket`` from the portal.

    Returns ``(has_helpdesk_access, is_super_admin, is_requester)``.
    """

    main_module = _main()
    has_helpdesk_access = await main_module._has_admin_technician_access(user, request)
    is_super_admin = bool(user.get("is_super_admin"))
    is_requester = ticket.get("requester_id") == user_id

    has_company_ticket_access = False
    if not (has_helpdesk_access or is_super_admin or is_requester):
        has_all_ticket_access = await main_module._has_menu_page_access(
            request, user, "menu.tickets", write=True
        )
        if has_all_ticket_access:
            available_companies = await main_module.company_access.list_accessible_companies(user)
            active_company_id = getattr(request.state, "active_company_id", None)
            allowed_company_ids: set[int] = set()
            parsed_active_company_id = tickets_service.parse_company_id(active_company_id)
            if parsed_active_company_id is not None:
                allowed_company_ids.add(parsed_active_company_id)
            if not allowed_company_ids:
                for entry in available_companies:
                    try:
                        allowed_company_ids.add(int(entry.get("company_id")))
                    except (AttributeError, TypeError, ValueError):
                        continue
            try:
                ticket_company_id = int(ticket.get("company_id"))
            except (TypeError, ValueError):
                ticket_company_id = 0
            has_company_ticket_access = ticket_company_id in allowed_company_ids

    if not (has_helpdesk_access or is_super_admin or is_requester or has_company_ticket_access):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found"
        )
    return has_helpdesk_access, is_super_admin, is_requester


@router.get("/tickets/new", response_class=HTMLResponse)
async def portal_tickets_new_redirect(request: Request):
    user, redirect = await _main()._require_menu_page_access(request, "menu.tickets")
    if redirect:
        return redirect
    return RedirectResponse(url="/tickets#new", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/tickets", response_class=HTMLResponse)
async def portal_tickets_page(request: Request):
    user, redirect = await _main()._require_menu_page_access(request, "menu.tickets")
    if redirect:
        return redirect

    params = request.query_params
    status_filter = (params.get("status") or "").strip() or None
    search_term = (params.get("q") or "").strip() or None
    success_message = params.get("success")
    error_message = params.get("error")

    # If no explicit filters are provided, try to load the default view
    if not status_filter and not search_term:
        filters: dict[str, Any] = {}
        try:
            user_id = int(user.get("id"))
            default_view = await ticket_views_repo.get_default_view(user_id)
            if default_view:
                loaded_filters = default_view.get("filters")
                if isinstance(loaded_filters, dict):
                    filters = loaded_filters
        except (TypeError, ValueError, RuntimeError):
            # If we can't load the default view, just continue without it
            pass
        status_list = filters.get("status")
        if isinstance(status_list, list) and status_list:
            status_filter = ",".join(str(s) for s in status_list)
        search_value = filters.get("search")
        if search_value:
            search_term = str(search_value)

    return await _main()._render_portal_tickets_page(
        request,
        user,
        status_filter=status_filter,
        search_term=search_term,
        success_message=success_message,
        error_message=error_message,
    )


@router.post("/tickets", response_class=HTMLResponse)
async def portal_create_ticket(request: Request):
    main_module = _main()
    user, redirect = await main_module._require_menu_page_access(request, "menu.tickets")
    if redirect:
        return redirect

    params = request.query_params
    status_filter = (params.get("status") or "").strip() or None
    search_term = (params.get("q") or "").strip() or None

    form = await request.form()
    subject = str(form.get("subject") or "").strip()
    description = str(form.get("description") or "").strip()
    form_values = {"subject": subject, "description": description}

    if not subject:
        return await main_module._render_portal_tickets_page(
            request,
            user,
            status_filter=status_filter,
            search_term=search_term,
            error_message="Provide a subject for your ticket.",
            form_values=form_values,
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    sanitized_description = sanitize_rich_text(description)
    description_payload = sanitized_description.html

    try:
        requester_id = int(user.get("id"))
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Access denied"
        ) from None

    company_raw = user.get("company_id")
    try:
        company_id = int(company_raw) if company_raw is not None else None
    except (TypeError, ValueError):
        company_id = None
    if company_id is None:
        return await main_module._render_portal_tickets_page(
            request,
            user,
            status_filter=status_filter,
            search_term=search_term,
            error_message="Select a company before creating a ticket.",
            form_values=form_values,
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    try:
        status_value = await tickets_service.resolve_status_or_default(None)
        ticket = await tickets_service.create_ticket(
            subject=subject,
            description=description_payload,
            requester_id=requester_id,
            company_id=company_id,
            assigned_user_id=None,
            priority="normal",
            status=status_value,
            category=None,
            module_slug=None,
            external_reference=None,
            trigger_automations=True,
            initial_reply_author_id=requester_id,
        )
        await tickets_repo.add_watcher(ticket["id"], requester_id)

        # Handle file attachments
        attachments = form.getlist("attachments")
        if attachments:
            for attachment in attachments:
                if hasattr(attachment, "filename") and attachment.filename:
                    try:
                        await attachments_service.save_uploaded_file(
                            ticket_id=ticket["id"],
                            file=attachment,
                            access_level="closed",  # Users can only create closed-access attachments
                            uploaded_by_user_id=requester_id,
                        )
                    except (ValueError, IOError) as attach_error:
                        log_error(f"Failed to save attachment: {attach_error}")
                        # Continue processing ticket even if attachment fails

        tickets_service.schedule_ticket_ai_refresh(ticket["id"])
    except Exception as exc:  # pragma: no cover - defensive logging
        log_error("Failed to create portal ticket", error=str(exc))
        return await main_module._render_portal_tickets_page(
            request,
            user,
            status_filter=status_filter,
            search_term=search_term,
            error_message="We couldn't create your ticket right now. Please try again.",
            form_values=form_values,
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )

    return flash_redirect(f"/tickets/{ticket['id']}", "Ticket created.", "success")


async def _suggestion_ticket_scope(
    request: Request, user: Mapping[str, Any]
) -> tuple[bool, set[int]]:
    """Return the portal ticket detail access rule for suggested tickets."""

    main_module = _main()
    if user.get("is_super_admin") or await main_module._has_admin_technician_access(
        user, request
    ):
        return True, set()
    if not await main_module._has_menu_page_access(
        request, user, "menu.tickets", write=True
    ):
        return False, set()
    active_company_id = tickets_service.parse_company_id(
        getattr(request.state, "active_company_id", None)
    )
    if active_company_id is not None:
        return False, {active_company_id}
    company_ids: set[int] = set()
    for entry in await company_access.list_accessible_companies(user):
        try:
            company_ids.add(int(entry.get("company_id")))
        except (TypeError, ValueError):
            continue
    return False, company_ids


async def _read_json_object(request: Request) -> dict[str, Any]:
    try:
        payload = await request.json()
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


@router.post("/tickets/suggestions")
async def portal_ticket_suggestions(request: Request):
    user, redirect = await _main()._require_menu_page_access(request, "menu.tickets")
    if redirect:
        return JSONResponse({"suggestions": []}, status_code=status.HTTP_403_FORBIDDEN)
    payload = await _read_json_object(request)
    full_access, company_ids = await _suggestion_ticket_scope(request, user)
    suggestions = await ticket_deflection.suggest_for_new_ticket(
        str(payload.get("subject") or ""),
        str(payload.get("description") or ""),
        user,
        active_company_id=tickets_service.parse_company_id(
            getattr(request.state, "active_company_id", None)
        ),
        full_ticket_access=full_access,
        company_ticket_ids=company_ids,
    )
    return JSONResponse({"suggestions": suggestions})


@router.post("/tickets/suggestions/answer", summary="Answer a request before it is sent")
async def portal_ticket_answer(request: Request):
    """An answer citing articles, the right form and missing details for a draft request."""

    user, redirect = await _main()._require_menu_page_access(request, "menu.tickets")
    if redirect:
        return JSONResponse({}, status_code=status.HTTP_403_FORBIDDEN)
    payload = await _read_json_object(request)
    subject, description = str(payload.get("subject") or ""), str(payload.get("description") or "")
    suggestions = await ticket_deflection.suggest_for_new_ticket(
        subject, description, user,
        active_company_id=tickets_service.parse_company_id(getattr(request.state, "active_company_id", None)),
    )
    return JSONResponse(await ticket_form_help.help_with_draft(subject, description, user, suggestions))


@router.post("/tickets/suggestions/feedback")
async def portal_ticket_suggestion_feedback(request: Request):
    user, redirect = await _main()._require_menu_page_access(request, "menu.tickets")
    if redirect:
        return JSONResponse({"ok": False}, status_code=status.HTTP_403_FORBIDDEN)
    payload = await _read_json_object(request)
    suggestion_type = str(payload.get("type") or "")
    try:
        suggestion_id = int(payload.get("id"))
    except (TypeError, ValueError):
        suggestion_id = 0
    if suggestion_type not in {"knowledge_base", "ticket"} or suggestion_id <= 0:
        return JSONResponse({"ok": False}, status_code=status.HTTP_400_BAD_REQUEST)
    helpful = payload.get("helpful") is True
    try:
        user_id = int(user.get("id"))
    except (TypeError, ValueError):
        user_id = None
    await audit_service.record(
        action="tickets.suggestion.feedback",
        request=request,
        user_id=user_id,
        entity_type=suggestion_type,
        entity_id=suggestion_id,
        metadata={"helpful": helpful},
    )
    await ai_outcomes.record(
        "ticket_deflection", ai_outcomes.USED if helpful else ai_outcomes.NOT_USED
    )
    return JSONResponse({"ok": True})


@router.get("/tickets/{ticket_id}", response_class=HTMLResponse)
async def portal_ticket_detail(request: Request, ticket_id: int):
    main_module = _main()
    user, redirect = await main_module._require_menu_page_access(request, "menu.tickets")
    if redirect:
        return redirect

    params = request.query_params
    success_message = params.get("success")
    error_message = params.get("error")

    return await main_module._render_portal_ticket_detail(
        request,
        user,
        ticket_id=ticket_id,
        success_message=success_message,
        error_message=error_message,
    )


@router.post("/tickets/{ticket_id}/replies", response_class=HTMLResponse)
async def portal_ticket_reply(request: Request, ticket_id: int):
    main_module = _main()
    user, redirect = await main_module._require_menu_page_access(request, "menu.tickets")
    if redirect:
        return redirect

    try:
        user_id = int(user.get("id"))
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Access denied"
        ) from None

    ticket = await tickets_repo.get_ticket(ticket_id)
    if not ticket:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found"
        )

    has_helpdesk_access, is_super_admin, _is_requester = await _require_portal_ticket_write_access(
        request, user, ticket, user_id
    )

    form = await parse_csrf_form(request)
    body = str(form.get("body") or "").strip()
    try:
        body, _inline_attachments = await attachments_service.persist_inline_images_for_ticket_body(
            ticket_id,
            body,
            access_level="closed",
            uploaded_by_user_id=user_id,
        )
    except (ValueError, IOError) as exc:
        log_error(
            "Failed to save inline image attachment",
            ticket_id=ticket_id,
            error=str(exc),
        )
        return await main_module._render_portal_ticket_detail(
            request,
            user,
            ticket_id=ticket_id,
            error_message="We couldn't save one of the images in your reply. Please try a smaller supported image.",
            reply_body=body,
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    sanitized_body = sanitize_rich_text(body)
    if not sanitized_body.has_rich_content:
        return await main_module._render_portal_ticket_detail(
            request,
            user,
            ticket_id=ticket_id,
            reply_error="Reply message cannot be empty.",
            reply_body=body,
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    reply_status: str | None = None
    if has_helpdesk_access or is_super_admin:
        status_definitions = await tickets_service.list_status_definitions()
        valid_reply_statuses = {definition.tech_status for definition in status_definitions}
        selected_reply_status = get_last_form_value(form, "replyStatus")
        reply_status = str(selected_reply_status or "").strip().lower() or None
        if reply_status is not None and reply_status not in valid_reply_statuses:
            return await main_module._render_portal_ticket_detail(
                request,
                user,
                ticket_id=ticket_id,
                reply_error="Select a valid ticket status for the reply.",
                reply_body=body,
                status_code=status.HTTP_400_BAD_REQUEST,
            )

    try:
        created_reply = await tickets_repo.create_reply(
            ticket_id=ticket_id,
            author_id=user_id,
            body=sanitized_body.html,
            is_internal=False,
            minutes_spent=None,
            is_billable=False,
        )
        if has_helpdesk_access or is_super_admin:
            mentioned_user_ids = await _valid_mentioned_user_ids(ticket, _parse_mentioned_user_ids(form))
            if mentioned_user_ids:
                await tickets_repo.bulk_add_watchers(ticket_id, mentioned_user_ids)
        if reply_status:
            await tickets_repo.set_ticket_status(ticket_id, reply_status)

        # Handle file attachments
        reply_attachments: list[dict[str, Any]] = []
        attachments = form.getlist("attachments")
        if attachments:
            for attachment in attachments:
                if hasattr(attachment, "filename") and attachment.filename:
                    try:
                        saved_attachment = await attachments_service.save_uploaded_file(
                            ticket_id=ticket_id,
                            file=attachment,
                            access_level="closed",
                            uploaded_by_user_id=user_id,
                        )
                        if saved_attachment:
                            reply_attachments.append(saved_attachment)
                    except Exception as exc:
                        log_error(
                            "Failed to save attachment",
                            ticket_id=ticket_id,
                            filename=attachment.filename,
                            error=str(exc),
                        )
    except Exception as exc:  # pragma: no cover - defensive logging
        log_error(
            "Failed to create portal ticket reply",
            ticket_id=ticket_id,
            error=str(exc),
        )
        return await main_module._render_portal_ticket_detail(
            request,
            user,
            ticket_id=ticket_id,
            error_message="We couldn't post your reply. Please try again.",
            reply_body=body,
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )

    tickets_service.schedule_ticket_ai_refresh(ticket_id)
    actor_type = "technician" if has_helpdesk_access or is_super_admin else "requester"
    reply_event_payload = dict(created_reply)
    if reply_attachments:
        reply_event_payload["attachments"] = reply_attachments
    await tickets_service.emit_ticket_updated_event(
        ticket_id,
        actor_type=actor_type,
        actor=user,
        reply=reply_event_payload,
    )
    await tickets_service.emit_ticket_replied_event(
        ticket_id,
        actor_type=actor_type,
        actor=user,
        reply=reply_event_payload,
    )
    await tickets_service.emit_ticket_closed_event(
        ticket_id, before=ticket.get("status"), after=reply_status, actor_type=actor_type, actor=user
    )
    await tickets_service.broadcast_ticket_event(action="reply", ticket_id=ticket_id)

    return flash_redirect(f"/tickets/{ticket_id}", "Reply posted.", "success")


@router.post("/tickets/{ticket_id}/resolve", response_class=HTMLResponse)
async def portal_ticket_mark_resolved(request: Request, ticket_id: int):
    """Let the requester (or anyone who may reply) mark the ticket resolved."""

    main_module = _main()
    user, redirect = await main_module._require_menu_page_access(request, "menu.tickets")
    if redirect:
        return redirect

    try:
        user_id = int(user.get("id"))
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Access denied"
        ) from None

    ticket = await tickets_repo.get_ticket(ticket_id)
    if not ticket:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found"
        )

    has_helpdesk_access, is_super_admin, _is_requester = await _require_portal_ticket_write_access(
        request, user, ticket, user_id
    )
    await parse_csrf_form(request)

    resolved_status = await tickets_service.resolve_user_resolved_status()
    previous_status = str(ticket.get("status") or "").strip().lower()
    if previous_status in {resolved_status, "closed"}:
        return flash_redirect(
            f"/tickets/{ticket_id}", "This ticket is already resolved.", "info"
        )

    try:
        updated = await tickets_repo.set_ticket_status(ticket_id, resolved_status)
    except Exception as exc:  # pragma: no cover - defensive logging
        log_error(
            "Failed to mark portal ticket resolved",
            ticket_id=ticket_id,
            error=str(exc),
        )
        return flash_redirect(
            f"/tickets/{ticket_id}",
            "We couldn't update your ticket. Please try again.",
            "error",
        )

    await audit_service.record(
        action="tickets.resolved_by_user",
        request=request,
        user_id=user_id,
        entity_type="ticket",
        entity_id=ticket_id,
        before={"status": previous_status or None},
        after={"status": resolved_status},
    )

    actor_type = "technician" if has_helpdesk_access or is_super_admin else "requester"
    await tickets_service.emit_ticket_updated_event(
        updated or ticket_id,
        actor_type=actor_type,
        actor=user,
    )
    await tickets_service.emit_ticket_closed_event(
        updated or ticket_id, before=previous_status, after=resolved_status, actor_type=actor_type, actor=user
    )
    await tickets_service.broadcast_ticket_event(action="updated", ticket_id=ticket_id)

    return flash_redirect(
        f"/tickets/{ticket_id}",
        "Thanks for letting us know. Your ticket has been marked as resolved.",
        "success",
    )


__all__ = ["router"]
