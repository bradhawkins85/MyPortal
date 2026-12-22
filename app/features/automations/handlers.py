"""Automations handlers for the ``automations`` feature pack."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import HTTPException, Query, Request, status
from fastapi.responses import JSONResponse, Response
from starlette.datastructures import FormData

from app.security.flash import flash_redirect


def _main():
    from app import main as main_module

    return main_module


async def _render_automations_dashboard(
    request: Request,
    user: dict[str, Any],
    *,
    status_filter: str | None = None,
    kind_filter: str | None = None,
    success_message: str | None = None,
    error_message: str | None = None,
    status_code: int = status.HTTP_200_OK,
):
    from app.repositories import automations as automation_repo

    automations = await automation_repo.list_automations(
        status=status_filter,
        kind=kind_filter,
        limit=200,
    )
    status_counts = Counter(
        (automation.get("status") or "inactive").lower() for automation in automations
    )
    kind_counts = Counter(
        (automation.get("kind") or "scheduled").lower() for automation in automations
    )
    extra = {
        "title": "Automation orchestration",
        "automations": automations,
        "automation_status_counts": status_counts,
        "automation_kind_counts": kind_counts,
        "automation_filters": {"status": status_filter, "kind": kind_filter},
        "success_message": success_message,
        "error_message": error_message,
    }
    response = await _main()._render_template(
        "admin/automations.html", request, user, extra=extra
    )
    response.status_code = status_code
    return response


async def _render_automation_form(
    request: Request,
    user: dict[str, Any],
    *,
    kind: str,
    form_values: Mapping[str, Any] | None = None,
    success_message: str | None = None,
    error_message: str | None = None,
    status_code: int = status.HTTP_200_OK,
    mode: str = "create",
    automation_id: int | None = None,
    draft: Mapping[str, Any] | None = None,
):
    from app.services import automation_draft
    from app.services import automations as automations_service
    from app.services import modules as modules_service

    kind_normalised = "event" if str(kind).lower() == "event" else "scheduled"
    modules = await modules_service.list_trigger_action_modules()
    modules_payload = _main()._serialise_for_json(modules)
    trigger_options = automations_service.list_trigger_events()
    mode_normalised = "edit" if str(mode).lower() == "edit" else "create"
    is_edit_mode = mode_normalised == "edit"
    base_values: dict[str, Any] = {
        "name": "",
        "description": "",
        "status": "inactive",
        "cadence": "",
        "cronExpression": "",
        "triggerEvent": "",
        "triggerFiltersRaw": "",
        "actionModule": "",
        "actionPayloadRaw": "",
        "businessHoursMode": "",
        "businessHoursSource": "company",
    }
    if form_values:
        for key, value in form_values.items():
            if value is None:
                continue
            base_values[key] = value
    trigger_event = str(base_values.get("triggerEvent") or "").strip()
    option_values = {str(option.get("value") or "") for option in trigger_options}
    if trigger_event and trigger_event not in option_values:
        trigger_select_value = "__custom__"
        trigger_custom_value = trigger_event
    else:
        trigger_select_value = trigger_event
        trigger_custom_value = ""
    base_values["triggerSelectValue"] = trigger_select_value
    base_values["triggerCustomValue"] = trigger_custom_value
    if automation_id is not None:
        base_values.setdefault("id", automation_id)
    template_name = (
        "admin/automations_create_event.html"
        if kind_normalised == "event"
        else "admin/automations_create_scheduled.html"
    )
    if kind_normalised == "event":
        page_title = (
            "Edit event automation" if is_edit_mode else "Create event automation"
        )
        page_subtitle = "Link webhook payloads and application events to integration modules for immediate processing."
        alternate_link = None
        if not is_edit_mode:
            alternate_link = {
                "url": "/admin/automations/create/scheduled",
                "label": "Switch to scheduled automation",
            }
    else:
        page_title = (
            "Edit scheduled automation"
            if is_edit_mode
            else "Create scheduled automation"
        )
        page_subtitle = "Configure cadence, triggers, and action payloads to run on a predictable rhythm."
        alternate_link = None
        if not is_edit_mode:
            alternate_link = {
                "url": "/admin/automations/create/event",
                "label": "Switch to event automation",
            }
    form_action = (
        f"/admin/automations/{automation_id}"
        if is_edit_mode and automation_id is not None
        else "/admin/automations"
    )
    submit_label = "Update automation" if is_edit_mode else "Save automation"
    extra = {
        "title": page_title,
        "automation_modules": modules_payload,
        "automation_trigger_options": trigger_options,
        "form_values": base_values,
        "kind": kind_normalised,
        "success_message": success_message,
        "error_message": error_message,
        "page_title": page_title,
        "page_subtitle": page_subtitle,
        "alternate_link": alternate_link,
        "form_action": form_action,
        "submit_label": submit_label,
        "is_edit_mode": is_edit_mode,
        "draft": draft or {},
        "can_draft": not is_edit_mode and await automation_draft.is_available(),
        "automation_id": automation_id,
        "schedule_timezone": _portal_zone().key,
    }
    response = await _main()._render_template(template_name, request, user, extra=extra)
    response.status_code = status_code
    return response


def _portal_zone() -> ZoneInfo:
    from app.services import business_hours as business_hours_service

    return business_hours_service.resolve_zone(None)


def _automation_to_form_values(automation: Mapping[str, Any]) -> dict[str, Any]:
    values: dict[str, Any] = {
        "name": str(automation.get("name") or ""),
        "description": str(automation.get("description") or ""),
        "status": str(automation.get("status") or "inactive"),
        "executionOrder": int(automation.get("execution_order") or 0),
        "cadence": str(automation.get("cadence") or ""),
        "cronExpression": str(automation.get("cron_expression") or ""),
        "runOnce": bool(automation.get("run_once", False)),
        "scheduledTime": "",
        "triggerEvent": str(automation.get("trigger_event") or ""),
        "triggerFiltersRaw": "",
        "actionModule": str(automation.get("action_module") or ""),
        "actionPayloadRaw": "",
        "businessHoursMode": str(automation.get("business_hours_mode") or ""),
        "businessHoursSource": str(automation.get("business_hours_source") or "company"),
    }
    scheduled_time = automation.get("scheduled_time")
    if scheduled_time and isinstance(scheduled_time, datetime):
        local_time = scheduled_time.astimezone(_portal_zone())
        values["scheduledTime"] = local_time.strftime("%Y-%m-%dT%H:%M")
    filters = automation.get("trigger_filters")
    if filters is not None:
        try:
            values["triggerFiltersRaw"] = json.dumps(filters, indent=2, sort_keys=True)
        except (TypeError, ValueError):
            values["triggerFiltersRaw"] = json.dumps(filters, default=str)
    payload = automation.get("action_payload")
    if payload is not None:
        try:
            values["actionPayloadRaw"] = json.dumps(payload, indent=2, sort_keys=True)
        except (TypeError, ValueError):
            values["actionPayloadRaw"] = json.dumps(payload, default=str)
    return values


def _parse_automation_form_submission(
    form: FormData,
    *,
    kind: str,
) -> tuple[dict[str, Any] | None, dict[str, Any], str | None, int]:
    from app.services import automations as automations_service
    from app.services import modules as modules_service
    from app.services.component_availability import get_component_availability

    def _get_str_value(key: str) -> str:
        value = form.get(key)
        if value is None:
            return ""
        return str(value)

    kind_normalised = "event" if str(kind).lower() == "event" else "scheduled"
    name = _get_str_value("name").strip()
    description_value = _get_str_value("description").strip()
    status_raw = _get_str_value("status").strip().lower()
    status_value = "active" if status_raw == "active" else "inactive"
    execution_order_raw = _get_str_value("executionOrder").strip()
    try:
        execution_order = max(0, int(execution_order_raw)) if execution_order_raw else 0
    except (ValueError, TypeError):
        execution_order = 0
    cadence_raw = _get_str_value("cadence").strip()
    cron_raw = _get_str_value("cronExpression").strip()
    run_once_raw = _get_str_value("runOnce").strip().lower()
    run_once = run_once_raw in ("true", "1", "yes", "on") or cadence_raw == "once"
    scheduled_time_raw = _get_str_value("scheduledTime").strip()
    trigger_event_raw = _get_str_value("triggerEvent").strip()
    trigger_filters_raw = _get_str_value("triggerFilters").strip()
    trigger_filters_mode_raw = _get_str_value("triggerFiltersMode").strip().lower()
    trigger_filters_mode = (
        "advanced" if trigger_filters_mode_raw == "advanced" else "builder"
    )
    action_module_raw = _get_str_value("actionModule").strip()
    action_payload_raw = _get_str_value("actionPayload").strip()
    business_hours_mode_raw = _get_str_value("businessHoursMode").strip().lower()
    allowed_modes = {"pause", "skip"} if kind_normalised == "event" else {"skip"}
    business_hours_mode = (
        business_hours_mode_raw if business_hours_mode_raw in allowed_modes else None
    )
    business_hours_source_raw = _get_str_value("businessHoursSource").strip().lower()
    business_hours_source = (
        ("global" if business_hours_source_raw == "global" else "company")
        if business_hours_mode
        else None
    )

    form_state = {
        "name": name,
        "description": description_value,
        "status": status_value,
        "executionOrder": execution_order,
        "cadence": cadence_raw,
        "cronExpression": cron_raw,
        "runOnce": run_once,
        "scheduledTime": scheduled_time_raw,
        "triggerEvent": trigger_event_raw,
        "triggerFiltersRaw": trigger_filters_raw,
        "triggerFiltersMode": trigger_filters_mode,
        "actionModule": action_module_raw,
        "actionPayloadRaw": action_payload_raw,
        "businessHoursMode": business_hours_mode or "",
        "businessHoursSource": business_hours_source or "company",
    }

    if not name:
        return (
            None,
            form_state,
            "Enter an automation name.",
            status.HTTP_400_BAD_REQUEST,
        )

    cadence = cadence_raw or None
    cron_expression = cron_raw or None
    trigger_event = trigger_event_raw or None
    action_module = action_module_raw or None

    scheduled_time = None
    if kind_normalised == "scheduled" and run_once:
        if not scheduled_time_raw:
            return (
                None,
                form_state,
                "Scheduled time is required for one-time automations.",
                status.HTTP_400_BAD_REQUEST,
            )
        try:
            scheduled_time = datetime.fromisoformat(scheduled_time_raw)
            if scheduled_time.tzinfo is None:
                scheduled_time = scheduled_time.replace(
                    tzinfo=_portal_zone()
                ).astimezone(timezone.utc)
        except (ValueError, TypeError):
            return (
                None,
                form_state,
                "Invalid scheduled time format. Use YYYY-MM-DDTHH:MM format.",
                status.HTTP_400_BAD_REQUEST,
            )

    try:
        trigger_filters = (
            json.loads(trigger_filters_raw) if trigger_filters_raw else None
        )
    except json.JSONDecodeError:
        invalid_section = (
            "Advanced JSON trigger filters"
            if trigger_filters_mode == "advanced"
            else "Trigger filter builder payload"
        )
        return (
            None,
            form_state,
            f"{invalid_section} is invalid JSON.",
            status.HTTP_400_BAD_REQUEST,
        )
    if trigger_filters is not None:
        if not isinstance(trigger_filters, dict):
            invalid_section = (
                "Advanced JSON trigger filters"
                if trigger_filters_mode == "advanced"
                else "Trigger filter builder payload"
            )
            return (
                None,
                form_state,
                f"{invalid_section} must be a JSON object.",
                status.HTTP_400_BAD_REQUEST,
            )
        if not trigger_filters:
            trigger_filters = None
            form_state["triggerFiltersRaw"] = ""

    try:
        action_payload = json.loads(action_payload_raw) if action_payload_raw else None
    except json.JSONDecodeError:
        return (
            None,
            form_state,
            "Action payload must be valid JSON.",
            status.HTTP_400_BAD_REQUEST,
        )

    normalised_actions: list[dict[str, Any]] = []
    if isinstance(action_payload, dict) and "actions" in action_payload:
        actions_value = action_payload.get("actions")
        if not isinstance(actions_value, list):
            return (
                None,
                form_state,
                "Trigger actions must be provided as a list.",
                status.HTTP_400_BAD_REQUEST,
            )
        for index, entry in enumerate(actions_value, start=1):
            if not isinstance(entry, dict):
                return (
                    None,
                    form_state,
                    f"Trigger action {index} is invalid.",
                    status.HTTP_400_BAD_REQUEST,
                )
            module_value = str(entry.get("module") or "").strip()
            if not module_value:
                return (
                    None,
                    form_state,
                    f"Select an action module for trigger action {index}.",
                    status.HTTP_400_BAD_REQUEST,
                )
            if not get_component_availability().module_available(module_value):
                return (
                    None,
                    form_state,
                    f"Trigger action {index} uses a module unavailable in this deployment.",
                    status.HTTP_400_BAD_REQUEST,
                )
            payload_value = entry.get("payload") or {}
            if not isinstance(payload_value, dict):
                return (
                    None,
                    form_state,
                    f"Trigger action {index} payload must be an object.",
                    status.HTTP_400_BAD_REQUEST,
                )
            try:
                modules_service.validate_action_payload(module_value, payload_value)
            except ValueError as exc:
                return (
                    None,
                    form_state,
                    f"Trigger action {index}: {exc}",
                    status.HTTP_400_BAD_REQUEST,
                )
            action_entry: dict[str, Any] = {
                "module": module_value,
                "payload": payload_value,
            }
            raw_order = entry.get("order")
            if raw_order is not None:
                try:
                    action_entry["order"] = int(raw_order)
                except (TypeError, ValueError):
                    action_entry.pop("order", None)
            note_value = str(entry.get("note") or "").strip()
            if note_value:
                action_entry["note"] = note_value
            try:
                output_var = automations_service.normalise_step_output_var(
                    entry.get("output_var")
                )
                run_if = automations_service.normalise_step_condition(entry.get("run_if"))
            except ValueError as exc:
                return (
                    None,
                    form_state,
                    f"Trigger action {index}: {exc}",
                    status.HTTP_400_BAD_REQUEST,
                )
            if output_var:
                action_entry["output_var"] = output_var
            if run_if:
                action_entry["run_if"] = run_if
            normalised_actions.append(action_entry)
        try:
            # Validate in run order: the same order _normalise_actions uses.
            automations_service.validate_step_flow(
                [
                    item
                    for _, item in sorted(
                        enumerate(normalised_actions),
                        key=lambda pair: pair[1].get("order", pair[0]),
                    )
                ]
            )
        except ValueError as exc:
            return (None, form_state, str(exc), status.HTTP_400_BAD_REQUEST)
        updated_payload = dict(action_payload)
        updated_payload["actions"] = normalised_actions
        action_payload = updated_payload
        action_module = normalised_actions[0]["module"] if normalised_actions else None
        form_state["actionPayloadRaw"] = json.dumps(action_payload)
        form_state["actionModule"] = action_module or ""
    elif action_module and isinstance(action_payload, dict):
        if not get_component_availability().module_available(action_module):
            return (
                None,
                form_state,
                "The selected action module is unavailable in this deployment.",
                status.HTTP_400_BAD_REQUEST,
            )
        try:
            modules_service.validate_action_payload(action_module, action_payload)
        except ValueError as exc:
            return (
                None,
                form_state,
                str(exc),
                status.HTTP_400_BAD_REQUEST,
            )

    data = {
        "name": name,
        "description": description_value or None,
        "kind": kind_normalised,
        "execution_order": execution_order,
        "cadence": cadence if kind_normalised == "scheduled" else None,
        "cron_expression": cron_expression if kind_normalised == "scheduled" else None,
        "scheduled_time": scheduled_time,
        "run_once": run_once,
        "trigger_event": trigger_event,
        "trigger_filters": trigger_filters,
        "action_module": action_module,
        "action_payload": action_payload,
        "status": status_value,
        "business_hours_mode": business_hours_mode,
        "business_hours_source": business_hours_source,
    }

    try:
        automations_service.validate_schedule(data)
    except ValueError as exc:
        return (None, form_state, str(exc), status.HTTP_400_BAD_REQUEST)

    return data, form_state, None, status.HTTP_200_OK


async def admin_automations_page(
    request: Request,
    status: str | None = Query(default=None),
    kind: str | None = Query(default=None),
):
    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    return await _render_automations_dashboard(
        request,
        current_user,
        status_filter=status,
        kind_filter=kind,
    )


async def admin_reorder_automations(request: Request):
    from app.repositories import automations as automation_repo

    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return JSONResponse(
            {"detail": "Authentication required"},
            status_code=status.HTTP_401_UNAUTHORIZED,
        )
    try:
        payload = await request.json()
    except json.JSONDecodeError:
        return JSONResponse(
            {"detail": "Invalid JSON payload."}, status_code=status.HTTP_400_BAD_REQUEST
        )
    ordered_ids = payload.get("ordered_ids") if isinstance(payload, Mapping) else None
    if not isinstance(ordered_ids, list):
        return JSONResponse(
            {"detail": "ordered_ids must be a list."},
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    updated = await automation_repo.update_automation_order(ordered_ids)
    return JSONResponse(
        {
            "success": True,
            "automations": [
                {
                    "id": int(record["id"]),
                    "execution_order": int(record.get("execution_order") or 0),
                }
                for record in updated
            ],
        }
    )


async def admin_create_scheduled_automation_page(
    request: Request,
):
    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    return await _render_automation_form(
        request,
        current_user,
        kind="scheduled",
    )


async def admin_create_event_automation_page(
    request: Request,
):
    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    return await _render_automation_form(
        request,
        current_user,
        kind="event",
    )


async def admin_draft_automation(request: Request):
    """Fill in the automation editor from a description. Nothing is saved."""

    from app.services import automation_draft

    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    form = await request.form()
    text = str(form.get("request") or "")[: automation_draft.MAX_REQUEST]
    try:
        draft = await automation_draft.write(text)
    except automation_draft.DraftUnavailable as exc:
        message = automation_draft.MESSAGES.get(exc.code, automation_draft.MESSAGES["unusable"])
        return await _render_automation_form(
            request, current_user, kind="event", draft={"request": text, "error": message}
        )
    return await _render_automation_form(
        request,
        current_user,
        kind=draft.automation["kind"],
        form_values=_automation_to_form_values(draft.automation),
        draft={
            "request": text,
            "ready": True,
            "todo": draft.todo,
            "trial": await automation_draft.test_run(draft.automation),
        },
    )


async def admin_create_automation(request: Request):
    from app.core.logging import log_error
    from app.repositories import automations as automation_repo
    from app.services import automations as automations_service

    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    form = await request.form()
    kind_raw = str(form.get("kind", "")).strip()
    kind = "event" if kind_raw.lower() == "event" else "scheduled"
    data, form_state, error_message, error_status = _parse_automation_form_submission(
        form, kind=kind
    )
    if error_message:
        return await _render_automation_form(
            request,
            current_user,
            kind=kind,
            form_values=form_state,
            error_message=error_message,
            status_code=error_status,
        )
    next_run = None
    if data.get("status") == "active":
        next_run = automations_service.calculate_next_run(data)
    try:
        record = await automation_repo.create_automation(next_run_at=next_run, **data)
    except Exception as exc:  # pragma: no cover - defensive logging
        log_error("Failed to create automation", error=str(exc))
        return await _render_automation_form(
            request,
            current_user,
            kind=kind,
            form_values=form_state,
            error_message="Unable to create automation. Please try again.",
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )
    if record and record.get("status") == "active":
        await automations_service.refresh_schedule(int(record["id"]))
    return flash_redirect("/admin/automations", "Automation created.", "success")


async def admin_edit_automation_page(automation_id: int, request: Request):
    from app.repositories import automations as automation_repo

    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    automation = await automation_repo.get_automation(automation_id)
    if not automation:
        return flash_redirect("/admin/automations", "Automation not found.", "error")
    kind = str(automation.get("kind") or "scheduled")
    form_defaults = _automation_to_form_values(automation)
    return await _render_automation_form(
        request,
        current_user,
        kind=kind,
        form_values=form_defaults,
        mode="edit",
        automation_id=automation_id,
    )


async def admin_update_automation(automation_id: int, request: Request):
    from app.core.logging import log_error
    from app.repositories import automations as automation_repo
    from app.services import automations as automations_service

    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    automation = await automation_repo.get_automation(automation_id)
    if not automation:
        return flash_redirect("/admin/automations", "Automation not found.", "error")
    form = await request.form()
    kind = str(automation.get("kind") or "scheduled")
    data, form_state, error_message, error_status = _parse_automation_form_submission(
        form, kind=kind
    )
    if error_message:
        return await _render_automation_form(
            request,
            current_user,
            kind=kind,
            form_values=form_state,
            error_message=error_message,
            status_code=error_status,
            mode="edit",
            automation_id=automation_id,
        )
    update_fields = dict(data)
    if update_fields.get("status") != "active":
        update_fields["next_run_at"] = None
    try:
        await automation_repo.update_automation(automation_id, **update_fields)
    except Exception as exc:  # pragma: no cover - defensive logging
        log_error(
            "Failed to update automation", automation_id=automation_id, error=str(exc)
        )
        return await _render_automation_form(
            request,
            current_user,
            kind=kind,
            form_values=form_state,
            error_message="Unable to update automation. Please try again.",
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            mode="edit",
            automation_id=automation_id,
        )
    if update_fields.get("status") == "active":
        await automations_service.refresh_schedule(automation_id, previous=automation)
    else:
        await automation_repo.set_next_run(automation_id, None)
    return flash_redirect("/admin/automations", "Automation updated.", "success")


async def admin_update_automation_status(automation_id: int, request: Request):
    from app.repositories import automations as automation_repo
    from app.services import automations as automations_service

    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    form = await request.form()
    status_value = str(form.get("status", "")).strip()
    if status_value not in {"active", "inactive"}:
        return await _render_automations_dashboard(
            request,
            current_user,
            error_message="Select a valid automation status.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    automation = await automation_repo.get_automation(automation_id)
    if not automation:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Automation not found"
        )
    try:
        automations_service.validate_schedule({**automation, "status": status_value})
    except ValueError as exc:
        if status_value == "active":
            return await _render_automations_dashboard(
                request,
                current_user,
                error_message=str(exc),
                status_code=status.HTTP_400_BAD_REQUEST,
            )
    await automation_repo.update_automation(automation_id, status=status_value)
    await automations_service.refresh_schedule(automation_id, previous=automation)
    return flash_redirect(
        "/admin/automations", f"Automation {automation_id} updated.", "success"
    )


async def admin_preview_automation(
    automation_id: int,
    request: Request,
    limit: int = Query(default=1000, ge=1, le=5000),
):
    from app.repositories import automations as automation_repo
    from app.services import automations as automations_service

    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    automation = await automation_repo.get_automation(automation_id)
    if not automation:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Automation not found"
        )
    try:
        preview = await automations_service.preview_scheduled_ticket_automation(
            automation, limit=limit
        )
    except ValueError as exc:
        return flash_redirect("/admin/automations", str(exc), "error")
    extra = {
        "title": f"Preview automation #{automation_id}",
        "automation": automation,
        "preview": preview,
        "limit": limit,
    }
    return await _main()._render_template(
        "admin/automations_preview.html", request, current_user, extra=extra
    )


async def admin_simulate_automation(
    automation_id: int,
    request: Request,
    limit: int = Query(default=1000, ge=1, le=5000),
):
    from app.repositories import automations as automation_repo
    from app.services import automations as automations_service

    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    automation = await automation_repo.get_automation(automation_id)
    if not automation:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Automation not found"
        )
    try:
        preview = await automations_service.simulate_event_ticket_automation(
            automation, limit=limit
        )
    except ValueError as exc:
        return flash_redirect("/admin/automations", str(exc), "error")
    extra = {
        "title": f"Simulate automation #{automation_id}",
        "automation": automation,
        "preview": preview,
        "limit": limit,
        "is_simulation": True,
    }
    return await _main()._render_template(
        "admin/automations_preview.html", request, current_user, extra=extra
    )


async def admin_process_simulated_automation(automation_id: int, request: Request):
    from app.services import automations as automations_service

    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    form = await request.form()
    ticket_ids = [
        int(value) for value in form.getlist("ticket_ids") if str(value).isdigit()
    ]
    try:
        limit = int(form.get("limit") or 1000)
    except (TypeError, ValueError):
        limit = 1000
    try:
        result = await automations_service.process_event_ticket_simulation_by_id(
            automation_id,
            ticket_ids=ticket_ids,
            limit=limit,
        )
    except ValueError as exc:
        return flash_redirect("/admin/automations", str(exc), "error")
    message = (
        f"Simulated automation {automation_id} processed {result.get('matched', 0)} ticket(s): "
        f"{result.get('succeeded', 0)} succeeded, {result.get('failed', 0)} failed."
    )
    return flash_redirect(
        f"/admin/automations/{automation_id}/simulate", message, "success"
    )


async def admin_execute_automation(automation_id: int, request: Request):
    from app.services import automations as automations_service

    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    try:
        result = await automations_service.execute_now(automation_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    if result.get("reason") == automations_service.ALREADY_RUNNING_REASON:
        return flash_redirect(
            "/admin/automations",
            f"Automation {automation_id} is already running. Try again once it has finished.",
            "error",
        )
    message = f"Automation {automation_id} executed with status {result.get('status')}."
    return flash_redirect("/admin/automations", message, "success")


async def admin_clone_automation(automation_id: int, request: Request):
    from app.core.logging import log_error, log_info
    from app.repositories import automations as automation_repo
    from app.services import automations as automations_service

    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect

    automation = await automation_repo.get_automation(automation_id)
    if not automation:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Automation not found"
        )

    next_run = None
    if automation.get("status") == "active":
        next_run = automations_service.calculate_next_run(automation)

    try:
        cloned = await automation_repo.clone_automation(
            automation_id, next_run_at=next_run
        )
    except Exception as exc:  # pragma: no cover - defensive logging
        log_error(
            "Failed to clone automation", automation_id=automation_id, error=str(exc)
        )
        return await _render_automations_dashboard(
            request,
            current_user,
            error_message="Unable to clone the automation. Please try again.",
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )

    if not cloned:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Automation not found"
        )

    if cloned.get("status") == "active":
        await automations_service.refresh_schedule(int(cloned["id"]))

    log_info(
        "Automation cloned",
        automation_id=automation_id,
        cloned_automation_id=cloned.get("id"),
        cloned_by=current_user.get("id") if isinstance(current_user, Mapping) else None,
    )
    message = f"Automation {cloned.get('name') or cloned.get('id')} cloned."
    return flash_redirect("/admin/automations", message, "success")


async def admin_export_automation(automation_id: int, request: Request):
    from app.repositories import automations as automation_repo
    from app.services import automation_transfer

    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect

    automation = await automation_repo.get_automation(automation_id)
    if not automation:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Automation not found"
        )
    try:
        document = automation_transfer.build_export(automation)
    except automation_transfer.AutomationImportError as exc:
        return flash_redirect("/admin/automations", str(exc), "error")

    filename = automation_transfer.export_filename(automation)
    body = json.dumps(_main()._serialise_for_json(document), indent=2)
    return Response(
        content=body,
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


async def admin_import_automation(request: Request):
    from starlette.datastructures import UploadFile as StarletteUploadFile

    from app.core.logging import log_info
    from app.services import audit as audit_service
    from app.services import automation_transfer

    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect

    form = await request.form()
    upload = form.get("automation_file")
    if not isinstance(upload, StarletteUploadFile) or not upload.filename:
        return flash_redirect(
            "/admin/automations", "Choose an exported automation JSON file.", "error"
        )
    raw_bytes = await upload.read(automation_transfer.MAX_IMPORT_BYTES + 1)
    if len(raw_bytes) > automation_transfer.MAX_IMPORT_BYTES:
        return flash_redirect(
            "/admin/automations", "The automation file is too large.", "error"
        )
    try:
        document = json.loads(raw_bytes.decode("utf-8-sig"))
    except UnicodeDecodeError:
        return flash_redirect(
            "/admin/automations", "The file must be UTF-8 encoded JSON.", "error"
        )
    except json.JSONDecodeError:
        return flash_redirect(
            "/admin/automations", "The file is not valid JSON.", "error"
        )
    try:
        record = await automation_transfer.import_automation(document)
    except automation_transfer.AutomationImportError as exc:
        return flash_redirect("/admin/automations", str(exc), "error")

    user_id = current_user.get("id") if isinstance(current_user, Mapping) else None
    await audit_service.record(
        action="automation.import",
        request=request,
        user_id=int(user_id) if user_id is not None else None,
        entity_type="automation",
        entity_id=int(record["id"]) if record.get("id") is not None else None,
        before=None,
        after=record,
    )
    log_info("Automation imported", automation_id=record.get("id"), imported_by=user_id)
    message = (
        f"Automation {record.get('name')} imported as inactive. "
        "Review it, then activate it."
    )
    return flash_redirect(
        f"/admin/automations/{record.get('id')}/edit", message, "success"
    )


async def admin_delete_automation(automation_id: int, request: Request):
    from app.core.logging import log_error, log_info
    from app.repositories import automations as automation_repo

    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect

    automation = await automation_repo.get_automation(automation_id)
    if not automation:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Automation not found"
        )

    try:
        await automation_repo.delete_automation(automation_id)
    except Exception as exc:  # pragma: no cover - defensive logging
        log_error(
            "Failed to delete automation",
            automation_id=automation_id,
            error=str(exc),
        )
        return await _render_automations_dashboard(
            request,
            current_user,
            error_message="Unable to delete the automation. Please try again.",
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )

    log_info(
        "Automation deleted",
        automation_id=automation_id,
        deleted_by=(
            current_user.get("id") if isinstance(current_user, Mapping) else None
        ),
    )

    message = f"Automation {automation_id} deleted."
    return flash_redirect("/admin/automations", message, "success")


async def admin_test_automation(automation_id: int, request: Request):
    from app.services import automations as automations_service

    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return JSONResponse(
            {"detail": "Authentication required"},
            status_code=status.HTTP_401_UNAUTHORIZED,
        )
    try:
        payload = await request.json()
    except json.JSONDecodeError:
        return JSONResponse(
            {"detail": "Invalid JSON payload."}, status_code=status.HTTP_400_BAD_REQUEST
        )
    if not isinstance(payload, Mapping):
        return JSONResponse(
            {"detail": "Payload must be an object."},
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    ticket_number = str(payload.get("ticket_number") or "").strip()
    if not ticket_number:
        return JSONResponse(
            {"detail": "Ticket number is required."},
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    apply_action = bool(payload.get("apply"))
    try:
        result = await automations_service.test_ticket_automation_by_id(
            automation_id,
            ticket_number=ticket_number,
            apply=apply_action,
        )
    except ValueError as exc:
        is_not_found = "not found" in str(exc).lower()
        if is_not_found:
            return JSONResponse(
                {"detail": "The requested resource was not found."},
                status_code=status.HTTP_404_NOT_FOUND,
            )
        return JSONResponse(
            {"detail": "Invalid request parameters."},
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    return JSONResponse(_main()._serialise_for_json(result))


async def admin_automation_history(
    automation_id: int, request: Request, limit: int = Query(default=200, ge=1, le=1000)
):
    from app.repositories import automations as automation_repo

    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return JSONResponse(
            {"detail": "Authentication required"},
            status_code=status.HTTP_401_UNAUTHORIZED,
        )
    automation = await automation_repo.get_automation(automation_id)
    if not automation:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Automation not found"
        )
    rows = await automation_repo.list_history(automation_id, limit=limit)

    def encode(value: Any) -> Any:
        if isinstance(value, datetime):
            return value.astimezone(timezone.utc).isoformat()
        if isinstance(value, Mapping):
            return {str(k): encode(v) for k, v in value.items()}
        if isinstance(value, list):
            return [encode(item) for item in value]
        return value

    return JSONResponse(
        {
            "automation": {"id": automation_id, "name": automation.get("name")},
            "history": [encode(row) for row in rows],
        }
    )
