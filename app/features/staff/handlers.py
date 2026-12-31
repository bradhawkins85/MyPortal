"""Staff handler implementations for the ``staff`` feature pack."""

from __future__ import annotations

import json
import secrets
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from html import escape
from typing import Any, cast

from fastapi import BackgroundTasks, HTTPException, Request, status
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import ValidationError

from app import main as main_module
from app.core.list_page import DEFAULT_PAGE_SIZE, ListPage, submitted_query
from app.repositories import staff_custom_fields as staff_custom_fields_repo
from app.repositories import staff_directory
from app.repositories import staff_onboarding_workflows as staff_workflow_repo
from app.repositories import staff_phone_numbers as staff_phone_numbers_repo
from app.repositories import staff_requests as staff_requests_repo
from app.schemas.staff_onboarding_workflows import (
    CompanyWorkflowPolicyCopySchema,
    CompanyWorkflowPolicyUpsertSchema,
    COMPANY_SPECIFIC_WORKFLOW_SETTINGS,
    WorkflowAdvancedSettings,
    WorkflowConfigSchema,
    workflow_step_name_errors,
)
from app.security.menu_permissions import normalize_menu_permissions
from app.core.logging import log_warning
from app.services import notifications as notifications_service
from app.services import staff_workflow_scripts
from app.services.company_domains import is_outside_email_domains

from .helpers import (
    _company_email_domain_set,
    _filter_staff_for_offboarding_choices,
    _load_staff_context,
    _normalize_staff_access_scope,
    _staff_member_is_offboarding_mail_choice,
)

_parse_input_datetime = main_module._parse_input_datetime
_parse_local_datetime_to_utc = main_module._parse_local_datetime_to_utc
_raw_value_includes_time = main_module._raw_value_includes_time
_render_template = main_module._render_template
_request_prefers_json = main_module._request_prefers_json
_serialise_for_json = main_module._serialise_for_json
audit_repo = main_module.audit_repo
audit_service = main_module.audit_service
auth_repo = main_module.auth_repo
company_repo = main_module.company_repo
email_service = main_module.email_service
log_error = main_module.log_error
log_info = main_module.log_info
m365_service = main_module.m365_service
message_templates_service = main_module.message_templates_service
modules_service = main_module.modules_service
settings = main_module.settings
staff_access_service = main_module.staff_access_service
staff_field_config_service = main_module.staff_field_config_service
staff_onboarding_workflow_service = main_module.staff_onboarding_workflow_service
staff_repo = main_module.staff_repo
tickets_repo = main_module.tickets_repo
tickets_service = main_module.tickets_service
user_company_repo = main_module.user_company_repo
user_repo = main_module.user_repo


STAFF_INVITATION_LINK_TTL = timedelta(days=7)


def _html_to_text(html: str) -> str:
    import re

    text = re.sub(r"<\s*br\s*/?\s*>", "\n", html, flags=re.IGNORECASE)
    text = re.sub(r"</p\s*>", "\n\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    return text.replace("&nbsp;", " ").strip()


async def _render_message_email(
    slug: str, context: dict[str, Any], default_html: str
) -> tuple[str, str]:
    rendered, content_type = await message_templates_service.render_template_content(
        slug,
        context,
        default_content=default_html,
        default_content_type="text/html",
    )
    if content_type == "text/html":
        return rendered, _html_to_text(rendered)
    return (
        "<p>"
        + escape(rendered).replace("\n\n", "</p><p>").replace("\n", "<br>")
        + "</p>",
        rendered,
    )


_STAFF_EDIT_REQUEST_FIELDS: tuple[tuple[str, str, str, str], ...] = (
    ("first_name", "firstName", "Identity", "First name"),
    ("last_name", "lastName", "Identity", "Last name"),
    ("email", "email", "Identity", "Email"),
    ("mobile_phone", "mobilePhone", "Identity", "Primary phone"),
    ("enabled", "enabled", "Identity", "Enabled"),
    ("department", "department", "Employment / Organisation", "Department"),
    ("job_title", "jobTitle", "Employment / Organisation", "Job title"),
    ("org_company", "company", "Employment / Organisation", "Company"),
    ("manager_name", "managerName", "Employment / Organisation", "Manager"),
    ("street", "street", "Address", "Street"),
    ("city", "city", "Address", "City"),
    ("state", "state", "Address", "State"),
    ("postcode", "postcode", "Address", "Postcode"),
    ("country", "country", "Address", "Country"),
)

_STAFF_WORKFLOW_LIFECYCLE_FIELDS: tuple[tuple[str, str, str], ...] = (
    ("account_action", "accountAction", "Account action"),
    ("date_onboarded", "dateOnboarded", "Onboard date"),
    ("date_offboarded", "dateOffboarded", "Offboard schedule"),
    ("onboarding_status", "onboardingStatus", "Onboarding status"),
    ("onboarding_complete", "onboardingComplete", "Onboarding complete"),
    ("onboarding_completed_at", "onboardingCompletedAt", "Onboarding completed at"),
    ("approval_status", "approvalStatus", "Approval status"),
)


def _payload_has_key(
    payload: Mapping[str, Any], snake_key: str, camel_key: str
) -> bool:
    return snake_key in payload or camel_key in payload


def _payload_value(payload: Mapping[str, Any], snake_key: str, camel_key: str) -> Any:
    if camel_key in payload:
        return payload[camel_key]
    return payload.get(snake_key)


def _normalise_change_value(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value).strip()


def _normalise_lifecycle_value(field_name: str, value: Any) -> Any:
    if field_name == "date_onboarded":
        if isinstance(value, datetime):
            return value.date().isoformat()
        raw = str(value or "").strip()
        return raw[:10] if raw else ""
    if field_name == "date_offboarded":
        if isinstance(value, datetime):
            return value.replace(second=0, microsecond=0).isoformat()[:16]
        raw = str(value or "").strip()
        return raw.replace(" ", "T")[:16] if raw else ""
    return _normalise_change_value(value)


def _format_change_value(value: Any) -> str:
    normalised = _normalise_change_value(value)
    if normalised is True:
        return "Yes"
    if normalised is False:
        return "No"
    return str(normalised) if normalised != "" else "(blank)"


def _staff_display_name(staff_member: Mapping[str, Any]) -> str:
    name = " ".join(
        part
        for part in (
            str(staff_member.get("first_name") or "").strip(),
            str(staff_member.get("last_name") or "").strip(),
        )
        if part
    )
    return (
        name
        or str(staff_member.get("email") or f"Staff #{staff_member.get('id')}").strip()
    )


def _user_display_name(user: Mapping[str, Any]) -> str:
    name = " ".join(
        part
        for part in (
            str(user.get("first_name") or "").strip(),
            str(user.get("last_name") or "").strip(),
        )
        if part
    )
    return name or str(user.get("email") or f"User #{user.get('id')}").strip()


def _staff_edit_request_changes(
    existing: Mapping[str, Any], payload: Mapping[str, Any]
) -> list[dict[str, Any]]:
    changes: list[dict[str, Any]] = []
    for field_name, payload_key, section, label in _STAFF_EDIT_REQUEST_FIELDS:
        if not _payload_has_key(payload, field_name, payload_key):
            continue
        requested = _payload_value(payload, field_name, payload_key)
        current = existing.get(field_name)
        if _normalise_change_value(current) == _normalise_change_value(requested):
            continue
        changes.append(
            {
                "section": section,
                "label": label,
                "current": current,
                "requested": requested,
            }
        )

    raw_custom_fields = _payload_value(payload, "custom_fields", "customFields")
    if isinstance(raw_custom_fields, Mapping):
        existing_custom = (
            existing.get("custom_fields")
            if isinstance(existing.get("custom_fields"), Mapping)
            else {}
        )
        for name, requested in sorted(
            raw_custom_fields.items(), key=lambda item: str(item[0]).lower()
        ):
            current = (
                existing_custom.get(name)
                if isinstance(existing_custom, Mapping)
                else None
            )
            if _normalise_change_value(current) == _normalise_change_value(requested):
                continue
            changes.append(
                {
                    "section": "Custom fields",
                    "label": str(name),
                    "current": current,
                    "requested": requested,
                }
            )

    requested_numbers = staff_phone_numbers_repo.normalise_entries(
        _payload_value(payload, "phone_numbers", "phoneNumbers")
    )
    if requested_numbers is not None:
        requested_numbers = staff_phone_numbers_repo.resolve_primary(
            requested_numbers,
            _payload_value(payload, "mobile_phone", "mobilePhone")
            if _payload_has_key(payload, "mobile_phone", "mobilePhone")
            else existing.get("mobile_phone"),
        )
        current_text = _format_phone_numbers(existing.get("phone_numbers"))
        requested_text = _format_phone_numbers(requested_numbers)
        if current_text != requested_text:
            changes.append(
                {
                    "section": "Identity",
                    "label": "Phone numbers",
                    "current": current_text,
                    "requested": requested_text,
                }
            )
    return changes


def _format_phone_numbers(entries: Any) -> str:
    if not isinstance(entries, list):
        return ""
    parts = []
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        label = str(entry.get("label") or "").strip()
        phone = str(entry.get("phone") or "").strip()
        if phone:
            text = f"{label}: {phone}" if label else phone
            parts.append(f"{text} (primary)" if entry.get("is_primary") else text)
    return "; ".join(sorted(parts, key=str.lower))


def _changed_workflow_lifecycle_fields(
    existing: Mapping[str, Any], payload: Mapping[str, Any]
) -> list[str]:
    changed: list[str] = []
    for field_name, payload_key, label in _STAFF_WORKFLOW_LIFECYCLE_FIELDS:
        if not _payload_has_key(payload, field_name, payload_key):
            continue
        requested = _payload_value(payload, field_name, payload_key)
        if _normalise_lifecycle_value(
            field_name, existing.get(field_name)
        ) != _normalise_lifecycle_value(field_name, requested):
            changed.append(label)
    return changed


def _render_staff_edit_ticket_description(
    *,
    existing: Mapping[str, Any],
    requester: Mapping[str, Any],
    company: Mapping[str, Any] | None,
    changes: list[dict[str, Any]],
) -> str:
    staff_name = _staff_display_name(existing)
    requester_name = _user_display_name(requester)
    requester_email = str(requester.get("email") or "").strip() or "(no email)"
    staff_email = str(existing.get("email") or "").strip() or "(no email)"
    company_name = (
        str((company or {}).get("name") or existing.get("company_name") or "").strip()
        or "(unknown company)"
    )
    lines = [
        "A staff details change request was submitted from the Staff page.",
        "",
        "Staff member being edited:",
        f"- Name: {staff_name}",
        f"- Staff ID: {existing.get('id')}",
        f"- Email: {staff_email}",
        f"- Company: {company_name} (ID: {existing.get('company_id')})",
        "",
        "Requested by:",
        f"- Name: {requester_name}",
        f"- User ID: {requester.get('id')}",
        f"- Email: {requester_email}",
        "",
        "Requested changes:",
    ]
    for change in changes:
        lines.append(
            f"- [{change['section']}] {change['label']}: "
            f"{_format_change_value(change.get('current'))} -> {_format_change_value(change.get('requested'))}"
        )
    return "\n".join(lines)


async def _create_staff_edit_request_ticket(
    *,
    existing: Mapping[str, Any],
    payload: Mapping[str, Any],
    user: Mapping[str, Any],
    company: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    changes = _staff_edit_request_changes(existing, payload)
    if not changes:
        return None
    staff_name = _staff_display_name(existing)
    description = _render_staff_edit_ticket_description(
        existing=existing,
        requester=user,
        company=company,
        changes=changes,
    )
    requester_id = int(user["id"]) if user.get("id") is not None else None
    return await tickets_service.create_ticket(
        subject=f"Staff change request: {staff_name}",
        description=description,
        requester_id=requester_id,
        company_id=int(existing.get("company_id") or user.get("company_id") or 0)
        or None,
        assigned_user_id=None,
        priority="normal",
        status="new",
        category="Staff Change Request",
        module_slug="staff",
        external_reference=f"staff-change-request:{existing.get('id')}",
        trigger_automations=True,
        initial_reply_author_id=requester_id,
        requester_email=str(user.get("email") or "").strip() or None,
    )


async def _get_current_user_staff_record(
    user: dict[str, Any], company_id: int
) -> dict[str, Any] | None:
    user_email = str(user.get("email") or "").strip()
    if not user_email:
        return None
    return await staff_repo.get_staff_by_company_and_email(company_id, user_email)


async def _get_current_user_staff_job_title(
    user: dict[str, Any], company_id: int
) -> str | None:
    staff_record = await _get_current_user_staff_record(user, company_id)
    if not staff_record:
        return None
    job_title = str(staff_record.get("job_title") or "").strip()
    return job_title or None


async def _get_current_user_staff_department(
    user: dict[str, Any], company_id: int
) -> str | None:
    user_email = str(user.get("email") or "").strip().lower()
    if not user_email:
        return None
    staff_rows = await staff_repo.list_staff_by_email(user_email)
    for staff_record in staff_rows:
        try:
            staff_company_id = int(staff_record.get("company_id") or 0)
        except (TypeError, ValueError):
            continue
        if staff_company_id != company_id:
            continue
        department = str(staff_record.get("department") or "").strip()
        return department or None
    return None


def _departments_match(left: str | None, right: str | None) -> bool:
    return bool(left and right and left.strip().lower() == right.strip().lower())


def _requested_approver_ids(audit_logs: list[dict[str, Any]]) -> list[int]:
    """Return who the latest onboarding or offboarding request was sent to.

    ``audit_logs`` is newest first.
    """
    for entry in audit_logs:
        if str(entry.get("action") or "").strip() not in {
            "staff.onboarding.requested",
            "staff.offboarding.requested",
        }:
            continue
        metadata = entry.get("metadata")
        raw_ids = metadata.get("approver_user_ids") if isinstance(metadata, dict) else None
        if isinstance(raw_ids, list):
            return [
                int(raw_id)
                for raw_id in raw_ids
                if isinstance(raw_id, int) or (isinstance(raw_id, str) and raw_id.isdigit())
            ]
    return []


_STAFF_LIST_FIELDS = frozenset(
    {"q", "enabled", "department", "show_ex_staff", "sort", "order", "page", "page_size"}
)


async def staff_page(
    request: Request,
    enabled: str = "",
    department: str = "",
    show_ex_staff: str = "",
    q: str = "",
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
    sort: str = "last-name",
    order: str = "asc",
):
    (
        user,
        membership,
        company,
        staff_permission,
        company_id,
        redirect,
    ) = await _load_staff_context(request)
    if redirect:
        return redirect

    is_super_admin = bool(user.get("is_super_admin"))
    is_admin = is_super_admin or bool(membership and membership.get("is_admin"))
    is_helpdesk_technician = await main_module._is_helpdesk_technician(user, request)
    has_admin_technician_access = await main_module._has_admin_technician_access(user, request)
    membership_data = membership or {}
    raw_staff_menu_access = normalize_menu_permissions(
        membership_data.get("menu_permissions")
    ).get("menu.staff", "none")
    has_write_staff_menu_access = raw_staff_menu_access == "write"
    has_staff_menu_access = raw_staff_menu_access in {"read", "write"}
    staff_access_scope = _normalize_staff_access_scope(
        membership_data.get("staff_permission", staff_permission)
    )
    can_edit_staff = bool(
        is_super_admin
        or is_helpdesk_technician
        or (staff_access_scope > 0 and has_write_staff_menu_access)
    )
    can_request_staff_offboarding = bool(
        can_edit_staff or (staff_access_scope > 0 and has_staff_menu_access)
    )
    can_approve_onboarding = bool(is_super_admin or is_helpdesk_technician)

    enabled_value = enabled.strip()
    enabled_filter: bool | None
    if enabled_value == "1":
        enabled_filter = True
    elif enabled_value == "0":
        enabled_filter = False
    else:
        enabled_filter = None

    department_filter = department.strip()
    show_ex_staff_flag = show_ex_staff.strip() == "1"

    staff_members: list[dict[str, Any]] = []
    staff_pending_requests: list[dict[str, Any]] = []
    staff_pending_offboarding_requests: list[dict[str, Any]] = []
    departments: list[str] = []
    field_config: list[dict[str, Any]] = []
    custom_field_definitions: list[dict[str, Any]] = []
    active_staff_for_offboarding: list[dict[str, Any]] = []
    offboarding_email_forwarding_enabled: bool = True
    listing = ListPage(
        "/staff", filters={}, sorts=staff_directory.STAFF_SORTS, sort="", order="",
        default_sort="last-name", page=1, page_size=DEFAULT_PAGE_SIZE, total=0,
    )
    has_m365: bool = False
    if company_id is not None:
        field_config = (
            await staff_field_config_service.load_effective_company_staff_fields(
                company_id
            )
        )
        requester_job_title = (
            None
            if is_super_admin
            else await _get_current_user_staff_job_title(user, company_id)
        )
        custom_field_definitions = (
            await staff_custom_fields_repo.list_field_definitions(
                company_id,
                requester_email=(
                    None if is_super_admin else str(user.get("email") or "").strip()
                ),
                requester_job_title=requester_job_title,
                include_restricted=is_super_admin,
            )
        )
        # Limited viewers see their own department only.
        own_department_only = not is_super_admin and staff_permission == 1
        if own_department_only:
            visible_department = await _get_current_user_staff_department(user, company_id)
        else:
            visible_department = department_filter or None
            departments = await staff_repo.list_departments(company_id)
        filters = staff_directory.StaffFilters(
            company_id=company_id,
            enabled=enabled_filter,
            include_ex_staff=show_ex_staff_flag,
            department=visible_department,
            search=q,
            custom_fields={str(item["name"]): item for item in custom_field_definitions},
        )
        sorts = [*staff_directory.STAFF_SORTS]
        if is_super_admin:
            sorts.append(staff_directory.PORTAL_LAST_LOGIN_SORT)
        sorts.extend(staff_directory.CUSTOM_SORT_PREFIX + name for name in filters.custom_fields)
        nobody_visible = own_department_only and not visible_department
        listing = ListPage(
            "/staff",
            filters={
                "q": q, "enabled": enabled_value if enabled_filter is not None else None,
                "department": None if own_department_only else department_filter,
                "show_ex_staff": "1" if show_ex_staff_flag else None,
            },
            sorts=sorts, sort=sort, order=order, default_sort="last-name",
            page=page, page_size=page_size,
            total=0 if nobody_visible else await staff_directory.count_staff(filters),
        )
        if not nobody_visible:
            staff_members = await staff_directory.list_staff(
                filters, **listing.window, include_portal_last_login=is_super_admin
            )
            email_domains = _company_email_domain_set(
                list((company or {}).get("email_domains") or [])
            )
            for member in staff_members:
                member["outside_email_domains"] = is_outside_email_domains(
                    member.get("email"), email_domains
                )
        if can_approve_onboarding:
            # Approvals are listed in full, whichever page or search is showing below.
            staff_pending_offboarding_requests = await staff_directory.list_staff(
                staff_directory.StaffFilters(
                    company_id=company_id, include_ex_staff=show_ex_staff_flag,
                    custom_fields=filters.custom_fields, awaiting_offboarding_approval=True,
                )
            )
        detailed_members = [*staff_members, *staff_pending_offboarding_requests]
        company_record = await company_repo.get_company_by_id(company_id)
        active_staff_for_offboarding = _filter_staff_for_offboarding_choices(
            await staff_repo.list_active_staff_for_offboarding(company_id),
            list((company_record or {}).get("email_domains") or []),
        )
        offboarding_email_forwarding_enabled = bool(
            int(
                (company_record or {}).get("offboarding_email_forwarding_enabled", 1)
                or 1
            )
        )
        m365_creds = await m365_service.get_credentials(company_id)
        has_m365 = bool(m365_creds)
        if can_approve_onboarding:
            staff_pending_requests = await staff_requests_repo.list_requests(
                company_id, status="pending"
            )
        workflow_map = await staff_workflow_repo.list_executions_for_staff_ids(
            [
                int(member["id"])
                for member in detailed_members
                if member.get("id") is not None
            ]
        )
        execution_ids = [
            int(execution["id"])
            for execution in workflow_map.values()
            if execution and execution.get("id") is not None
        ]
        workflow_step_logs = await staff_workflow_repo.list_step_logs_for_execution_ids(
            execution_ids
        )
        external_checkpoint_logs = (
            await staff_workflow_repo.list_external_checkpoints_for_execution_ids(
                execution_ids
            )
        )
        phone_numbers_by_staff = (
            await staff_phone_numbers_repo.list_for_company(int(company_id))
            if detailed_members
            else {}
        )
        audit_logs_by_staff = await audit_repo.list_recent_by_entity(
            "staff",
            [int(member["id"]) for member in detailed_members if member.get("id") is not None],
        )
        approver_ids_by_staff = {
            staff_id: _requested_approver_ids(entries)
            for staff_id, entries in audit_logs_by_staff.items()
        }
        approvers = await user_repo.get_users_by_ids(
            {approver for ids in approver_ids_by_staff.values() for approver in ids}
        )
        for member in detailed_members:
            member["phone_numbers"] = staff_phone_numbers_repo.with_primary(
                phone_numbers_by_staff.get(int(member.get("id") or 0), []),
                member.get("mobile_phone"),
            )
            execution = (
                workflow_map.get(int(member["id"]))
                if member.get("id") is not None
                else None
            )
            member["workflow_status"] = _serialise_for_json(execution)
            member["workflow_next_run_at"] = _serialise_for_json(
                (execution or {}).get("scheduled_for_utc")
            )
            member["workflow_requested_timezone"] = (execution or {}).get(
                "requested_timezone"
            )
            member["workflow_is_overdue"] = False
            raw_next_run = (execution or {}).get("scheduled_for_utc")
            next_run_at: datetime | None = None
            if isinstance(raw_next_run, datetime):
                next_run_at = (
                    raw_next_run.astimezone(timezone.utc).replace(tzinfo=None)
                    if raw_next_run.tzinfo is not None
                    else raw_next_run
                )
            elif isinstance(raw_next_run, str) and raw_next_run.strip():
                try:
                    parsed_next_run = datetime.fromisoformat(
                        raw_next_run.strip().replace("Z", "+00:00")
                    )
                except ValueError:
                    parsed_next_run = None
                if parsed_next_run is not None:
                    next_run_at = (
                        parsed_next_run.astimezone(timezone.utc).replace(tzinfo=None)
                        if parsed_next_run.tzinfo is not None
                        else parsed_next_run
                    )
            workflow_state = (
                str(
                    (execution or {}).get("state")
                    or member.get("onboarding_status")
                    or "requested"
                )
                .strip()
                .lower()
            )
            if next_run_at is not None and workflow_state in {
                "approved",
                "offboarding_approved",
            }:
                member["workflow_is_overdue"] = next_run_at <= datetime.now(
                    timezone.utc
                ).replace(tzinfo=None)
            staff_id = member.get("id")
            audit_logs: list[dict[str, Any]] = []
            if staff_id is not None:
                audit_logs = audit_logs_by_staff.get(int(staff_id), [])
            audit_logs = sorted(
                audit_logs, key=lambda entry: entry.get("created_at") or datetime.min
            )
            timeline: list[dict[str, Any]] = []
            for entry in audit_logs:
                action = str(entry.get("action") or "").strip()
                metadata = (
                    entry.get("metadata")
                    if isinstance(entry.get("metadata"), dict)
                    else {}
                )
                timeline.append(
                    {
                        "timestamp": entry.get("created_at"),
                        "event_type": "audit",
                        "event": action,
                        "actor": entry.get("user_email") or "System",
                        "details": metadata,
                    }
                )

            approver_emails: list[str] = []
            for approver_id in approver_ids_by_staff.get(int(staff_id or 0), []):
                approver_user = approvers.get(approver_id)
                if approver_user and approver_user.get("email"):
                    approver_emails.append(str(approver_user["email"]))
            if execution and execution.get("id") is not None:
                execution_id = int(execution["id"])
                for step in workflow_step_logs.get(execution_id, []):
                    timeline.append(
                        {
                            "timestamp": step.get("started_at")
                            or step.get("completed_at"),
                            "event_type": "workflow_step",
                            "event": f"{step.get('step_name')} ({step.get('status')})",
                            "actor": "Workflow engine",
                            "details": {
                                "attempt": step.get("attempt"),
                                "error_message": step.get("error_message"),
                            },
                        }
                    )
                for checkpoint in external_checkpoint_logs.get(execution_id, []):
                    timeline.append(
                        {
                            "timestamp": checkpoint.get("updated_at")
                            or checkpoint.get("created_at"),
                            "event_type": "external_callback",
                            "event": f"external checkpoint {checkpoint.get('status')}",
                            "actor": (
                                f"API key #{checkpoint.get('confirmed_by_api_key_id')}"
                                if checkpoint.get("confirmed_by_api_key_id")
                                else "External system"
                            ),
                            "details": {
                                "source": checkpoint.get("source"),
                                "proof_reference_id": checkpoint.get(
                                    "proof_reference_id"
                                ),
                                "payload_hash": checkpoint.get("payload_hash"),
                            },
                        }
                    )
            timeline = sorted(
                timeline, key=lambda entry: entry.get("timestamp") or datetime.min
            )
            timeline = cast(list[dict[str, Any]], _serialise_for_json(timeline))
            member["onboarding_timeline"] = timeline
            member["workflow_pause_details"] = None
            if workflow_state in {"waiting_external", "offboarding_waiting_external"}:
                current_step = str(
                    (execution or {}).get("current_step")
                    or "await_external_confirmation"
                )
                member["onboarding_pending_details"] = (
                    f"Waiting for external completion: callback pending for step "
                    f"{current_step.replace('_', ' ')}."
                )
                if workflow_state == "offboarding_waiting_external":
                    member["workflow_pause_details"] = {
                        "on_premises_sid": str(
                            member.get("m365_on_premises_sid") or ""
                        ).strip()
                        or None,
                        "termination_at": member.get("date_offboarded"),
                    }
            elif workflow_state in {
                "awaiting_approval",
                "offboarding_awaiting_approval",
            }:
                if approver_emails:
                    member["onboarding_pending_details"] = (
                        "Waiting for approval from: " + ", ".join(approver_emails)
                    )
                else:
                    member["onboarding_pending_details"] = (
                        "Waiting for approval from authorized approvers."
                    )
            else:
                member["onboarding_pending_details"] = None

    extra = {
        "title": "Staff",
        "is_super_admin": is_super_admin,
        "is_admin": is_admin,
        "is_helpdesk_technician": is_helpdesk_technician,
        "has_admin_technician_access": has_admin_technician_access,
        "staff_permission": staff_permission,
        "can_edit_staff": can_edit_staff,
        "can_request_staff_offboarding": can_request_staff_offboarding,
        "can_approve_onboarding": can_approve_onboarding,
        "departments": departments,
        "staff_members": cast(list[dict[str, Any]], _serialise_for_json(staff_members)),
        "staff_pending_requests": cast(
            list[dict[str, Any]], _serialise_for_json(staff_pending_requests)
        ),
        "staff_pending_offboarding_requests": cast(
            list[dict[str, Any]],
            _serialise_for_json(staff_pending_offboarding_requests),
        ),
        "staff_filters": listing.filters,
        "staff_paging": listing.paging,
        "staff_sort": listing.sorting,
        "staff_list_query": listing.query,
        "enabled_filter": enabled_value,
        "department_filter": department_filter,
        "show_ex_staff": show_ex_staff_flag,
        "staff_field_config": field_config,
        "staff_custom_field_definitions": cast(
            list[dict[str, Any]], _serialise_for_json(custom_field_definitions)
        ),
        "active_staff_for_offboarding": cast(
            list[dict[str, Any]], _serialise_for_json(active_staff_for_offboarding)
        ),
        "offboarding_email_forwarding_enabled": offboarding_email_forwarding_enabled,
        "has_m365": has_m365,
        "manual_onedrive_export_enabled": bool(
            str((company_record or {}).get("onedrive_export_drive_id") or "").strip()
        ),
        "open_add_staff_modal": bool(
            can_edit_staff
            and getattr(getattr(request, "state", None), "open_add_staff_modal", False)
        ),
    }
    return await _render_template("staff/index.html", request, user, extra=extra)


async def staff_add_page(
    request: Request,
    enabled: str = "",
    department: str = "",
    show_ex_staff: str = "",
):
    """Render the staff page with the add staff member modal opened on load."""

    request.state.open_add_staff_modal = True
    return await staff_page(
        request,
        enabled=enabled,
        department=department,
        show_ex_staff=show_ex_staff,
    )


async def staff_member_tickets(staff_id: int, request: Request) -> JSONResponse:
    """Return tickets requested by one staff member for the technician modal."""
    user, redirect = await main_module._require_authenticated_user(request)
    if redirect or not user:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
    if not await main_module._has_admin_technician_access(user, request):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Technician access required")

    company_id = user.get("company_id")
    staff_member = await staff_repo.get_staff_by_id(staff_id)
    if not staff_member or company_id is None or int(staff_member.get("company_id") or 0) != int(company_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Staff member not found")

    dashboard = await tickets_service.load_dashboard_state(
        company_id=int(company_id),
        requester_staff_id=staff_id,
        limit=None,
        include_reference_data=False,
    )
    status_labels = {
        definition.tech_status: definition.tech_label
        for definition in dashboard.status_definitions
    }
    rows = []
    for ticket in dashboard.tickets:
        assigned = dashboard.user_lookup.get(int(ticket.get("assigned_user_id") or 0), {})
        assigned_name = " ".join(
            str(assigned.get(key) or "").strip() for key in ("first_name", "last_name")
        ).strip()
        company = dashboard.company_lookup.get(int(ticket.get("company_id") or 0), {})
        ticket_status = str(ticket.get("status") or "open")
        rows.append(
            {
                "id": ticket.get("id"),
                "subject": ticket.get("subject") or "Untitled ticket",
                "status": status_labels.get(ticket_status, ticket_status.replace("_", " ").title()),
                "priority": ticket.get("priority") or "normal",
                "company": company.get("name") or ticket.get("company_id") or "—",
                "assigned": assigned_name or assigned.get("email") or "—",
                "updatedAt": ticket.get("updated_at"),
            }
        )
    staff_name = " ".join(
        str(staff_member.get(key) or "").strip() for key in ("first_name", "last_name")
    ).strip()
    return JSONResponse({"staffName": staff_name or staff_member.get("email") or f"Staff {staff_id}", "tickets": _serialise_for_json(rows)})


_WORKFLOW_POLICY_FORM_SCHEMA: dict[str, Any] = {
    "fields": [
        {
            "name": "workflow_key",
            "label": "Workflow key/name",
            "type": "text",
            "required": True,
            "description": "Unique workflow identifier. Letters, numbers, _, -, and . are normalized.",
        },
        {
            "name": "enabled",
            "label": "Enabled",
            "type": "boolean",
            "required": True,
            "default": True,
        },
        {
            "name": "max_retries",
            "label": "Max retries",
            "type": "number",
            "required": True,
            "min": 0,
            "max": 20,
            "default": 2,
        },
        {
            "name": "config_json",
            "label": "Config JSON",
            "type": "json",
            "required": False,
            "description": (
                "Workflow config object with `steps` and `failure_policy`, "
                "or send `steps` + `failure_policy` as structured fields."
            ),
        },
    ],
}

_OFFBOARDING_STEP_CATALOG: list[dict[str, Any]] = [
    {
        "type": "offboard_account",
        "name": "Disable sign-in & remove access",
        "description": (
            "Disables sign-in and optionally converts the mailbox to shared before removing licenses/group membership. "
            "Can also optionally cancel future Exchange calendar events, set out-of-office reply, and configure email forwarding using "
            "${vars.offboarding.*} variables from the request."
        ),
    },
    {
        "type": "m365_rename_upn_display_name",
        "name": "Rename UPN/display name",
        "description": "Renames the account UPN and display name for offboarded identity hygiene.",
    },
    {
        "type": "m365_update_org_fields",
        "name": "Update department/company",
        "description": "Sets Entra ID department/companyName fields to offboarding values.",
    },
    {
        "type": "m365_hide_from_gal",
        "name": "Hide from GAL",
        "description": "Updates showInAddressList (or configured property path) to hide mailbox from GAL.",
    },
    {
        "type": "m365_identity_hygiene",
        "name": "Identity hygiene",
        "description": "Applies reversible profile cleanup and can revoke sign-in sessions.",
    },
    {
        "type": "m365_remove_teams_group_member",
        "name": "Remove from Teams groups",
        "description": (
            "Removes the staff member from the listed Teams/M365 groups. Leave the group IDs blank to remove them "
            "from every Team and Microsoft 365 group they are a member or owner of; dynamic and on-premises synced "
            "groups are skipped. Use \"Remove from distribution lists & security groups\" for those group types."
        ),
    },
    {
        "type": "m365_remove_distribution_groups",
        "name": "Remove from distribution lists & security groups",
        "description": (
            "Removes the staff member from every distribution list and security group they belong to, and removes "
            "Exchange mail contacts that use their email address from distribution lists. Groups synced from "
            "on-premises Active Directory and dynamic groups are skipped. Needs Exchange Online access for mail-enabled groups."
        ),
    },
    {
        "type": "m365_remove_sharepoint_site_member",
        "name": "Remove from SharePoint sites",
        "description": (
            "Removes the staff member's direct access from the listed SharePoint sites. Leave the site IDs blank to "
            "check every SharePoint site. Access through a Team's group is removed by the Teams groups step."
        ),
    },
    {
        "type": "m365_export_onedrive",
        "name": "Export OneDrive",
        "description": (
            "Copies the user's OneDrive root into the configured SharePoint document library folder, "
            "naming the exported folder after the user's UPN and optionally setting the source OneDrive to read-only."
        ),
    },
    {
        "type": "send_welcome_email",
        "name": "Send welcome email",
        "description": "Sends a templated email to configured destination(s). Supports ${vars.*} values from system and earlier steps.",
    },
    {
        "type": "send_custom_email",
        "name": "Send custom email",
        "description": "Sends a custom email to configured destination(s) with custom subject/body and ${vars.*} interpolation.",
    },
    {
        "type": "email_requestor",
        "name": "Email requestor",
        "description": "Sends workflow details to the requesting user using workflow/system variables.",
    },
    {
        "type": "create_ticket",
        "name": "Create Ticket",
        "description": "Creates a helpdesk ticket for this workflow on behalf of the onboarding/offboarding requester and stores ticket_id/ticket_number variables for later steps.",
    },
    {
        "type": "update_ticket",
        "name": "Update Ticket",
        "description": "Updates the workflow ticket status and/or priority using a ticket number or ID from earlier steps.",
    },
    {
        "type": "reply_ticket",
        "name": "Reply Ticket",
        "description": "Adds a public reply or internal note to the workflow ticket as the assigned technician, or System if unassigned.",
    },
    {
        "type": "run_rmm_script",
        "name": "Run Script",
        "description": (
            "Runs an RMM script on one of the company's devices and waits for it to finish. "
            "The workflow continues on a success exit code and stops on a failure exit code, so "
            "on-premises work is done before the rest of the workflow runs. A Pause For Webhook "
            "step after it still waits for its webhook, even when the script calls that webhook itself."
        ),
    },
    {
        "type": "wait_for_webhook",
        "name": "Pause For Webhook",
        "description": (
            "Pauses the workflow until the generated webhook URL receives a POST callback with the matching postKey. "
            "Use this when an external automation must complete before the workflow continues."
        ),
    },
    {
        "type": "suspend_until",
        "name": "Suspend Until",
        "description": (
            "Suspends the workflow, then resumes it automatically after a set time, at the offboarding "
            "date and time, or at a specific date and time. Use it to give cloud services time to process "
            "earlier changes, or to action part of an offboarding straight away (such as notifying external "
            "parties) and finish the rest when the offboarding is due."
        ),
    },
    {
        "type": "http_get",
        "name": "HTTP GET request",
        "description": "Calls an external endpoint with optional headers/query parameters and stores response variables.",
    },
    {
        "type": "http_post",
        "name": "HTTP POST request",
        "description": "Posts JSON data to an external endpoint with optional headers/query parameters and stores response variables.",
    },
    {
        "type": "curl_text",
        "name": "CURL text fetch",
        "description": "Fetches data from an external web source using CURL and stores response as plain text only.",
    },
    {
        "type": "build_variable",
        "name": "Build variable",
        "description": (
            "Combines staff details, system variables and earlier step results into one reusable "
            "variable, e.g. an email address in the company's format, so every later step uses the same value."
        ),
    },
    {
        "type": "generate_password",
        "name": "Generate password",
        "description": "Generates a cryptographically random password with configurable complexity and stores it as a workflow variable.",
    },
    {
        "type": "generate_kid_friendly_password",
        "name": "Generate kid-friendly password",
        "description": "Generates a word-based password with capitalisation, number suffix and symbol substitutions, safe for children.",
    },
    {
        "type": "push_to_password_pusher",
        "name": "Push to Password Pusher",
        "description": "Pushes a secret (e.g. a generated password) to Password Pusher and stores the resulting share URL as a workflow variable.",
    },
    {
        "type": "hudu_create_contact",
        "name": "Create Hudu contact",
        "description": "Creates a person/contact record in Hudu under the company linked to this workflow, for documentation purposes.",
    },
    {
        "type": "hudu_push_password",
        "name": "Push password to Hudu",
        "description": "Creates an asset password entry in Hudu under the company linked to this workflow for secure credential storage.",
    },
    {
        "type": "create_myportal_credential",
        "name": "Create MyPortal credential",
        "description": "Stores an approved prior-step secret in this company's vault and exposes only its credential ID/version.",
    },
    {
        "type": "share_myportal_credential",
        "name": "Share MyPortal credential",
        "description": "Grants verified, least-privilege vault access and exposes a link (never plaintext) to later steps.",
    },
    {
        "type": "delete_staff_record",
        "name": "Delete staff record",
        "description": (
            "Deletes the staff record that triggered this workflow. "
            "Use this to remove duplicate entries, for example when the original onboarding request "
            "should be superseded by a record synced from Office 365."
        ),
    },
    {
        "type": "disable_myportal_account",
        "name": "Disable MyPortal account",
        "description": (
            "Disables the MyPortal portal account linked to this staff member's email address, "
            "preventing them from signing in. Has no effect if the staff member has no portal account."
        ),
    },
]

_ONBOARDING_STEP_CATALOG: list[dict[str, Any]] = [
    {
        "type": "create_user",
        "name": "Create user account",
        "description": "Creates the staff user account in Microsoft 365 / Entra ID.",
    },
    {
        "type": "check_available_licenses",
        "name": "Check available licenses",
        "description": (
            "Checks that one or more licenses have a free seat before they are assigned. "
            "If none is free, the workflow can pause until a seat becomes available, "
            "carry on, or stop."
        ),
    },
    {
        "type": "assign_licenses",
        "name": "Assign licenses",
        "description": "Assigns one or more M365 licenses to the new starter.",
    },
    {
        "type": "add_to_groups",
        "name": "Add to groups",
        "description": "Adds the new staff member to required security and distribution groups.",
    },
    {
        "type": "m365_add_teams_group_member",
        "name": "Add to Teams groups",
        "description": "Adds the new staff member to one or more Teams/M365 groups using object IDs.",
    },
    {
        "type": "m365_add_sharepoint_site_member",
        "name": "Add to SharePoint sites",
        "description": "Adds the new staff member to one or more SharePoint sites using Graph site IDs.",
    },
    {
        "type": "set_manager",
        "name": "Set manager",
        "description": "Sets the direct manager relationship for org chart and approvals.",
    },
    {
        "type": "send_welcome_email",
        "name": "Send welcome email",
        "description": "Sends a templated welcome email to the staff member. Supports ${vars.*} values from system and earlier steps.",
    },
    {
        "type": "send_custom_email",
        "name": "Send custom email",
        "description": "Sends a custom email to configured destination(s) with custom subject/body and ${vars.*} interpolation.",
    },
    {
        "type": "email_requestor",
        "name": "Email requestor",
        "description": "Sends onboarding details (for example login/password) to the requesting user using workflow/system variables.",
    },
    {
        "type": "create_ticket",
        "name": "Create Ticket",
        "description": "Creates a helpdesk ticket for this workflow on behalf of the onboarding/offboarding requester and stores ticket_id/ticket_number variables for later steps.",
    },
    {
        "type": "update_ticket",
        "name": "Update Ticket",
        "description": "Updates the workflow ticket status and/or priority using a ticket number or ID from earlier steps.",
    },
    {
        "type": "reply_ticket",
        "name": "Reply Ticket",
        "description": "Adds a public reply or internal note to the workflow ticket as the assigned technician, or System if unassigned.",
    },
    {
        "type": "run_rmm_script",
        "name": "Run Script",
        "description": (
            "Runs an RMM script on one of the company's devices and waits for it to finish. "
            "The workflow continues on a success exit code and stops on a failure exit code, so "
            "on-premises work is done before the rest of the workflow runs. A Pause For Webhook "
            "step after it still waits for its webhook, even when the script calls that webhook itself."
        ),
    },
    {
        "type": "wait_for_webhook",
        "name": "Pause For Webhook",
        "description": (
            "Pauses the workflow until the generated webhook URL receives a POST callback with the matching postKey. "
            "Use this when an external automation must complete before the workflow continues."
        ),
    },
    {
        "type": "suspend_until",
        "name": "Suspend Until",
        "description": (
            "Suspends the workflow, then resumes it automatically after a set time, on the staff member's "
            "start date, or at a specific date and time. Use it to give cloud services time to process "
            "earlier changes before the next steps run."
        ),
    },
    {
        "type": "http_get",
        "name": "HTTP GET request",
        "description": "Calls an external endpoint with optional headers/query parameters and stores response variables.",
    },
    {
        "type": "http_post",
        "name": "HTTP POST request",
        "description": "Posts JSON data to an external endpoint with optional headers/query parameters and stores response variables.",
    },
    {
        "type": "curl_text",
        "name": "CURL text fetch",
        "description": "Fetches data from an external web source using CURL and stores response as plain text only.",
    },
    {
        "type": "build_variable",
        "name": "Build variable",
        "description": (
            "Combines staff details, system variables and earlier step results into one reusable "
            "variable, e.g. an email address in the company's format, so every later step uses the same value."
        ),
    },
    {
        "type": "generate_password",
        "name": "Generate password",
        "description": "Generates a cryptographically random password with configurable complexity and stores it as a workflow variable.",
    },
    {
        "type": "generate_kid_friendly_password",
        "name": "Generate kid-friendly password",
        "description": "Generates a word-based password with capitalisation, number suffix and symbol substitutions, safe for children.",
    },
    {
        "type": "push_to_password_pusher",
        "name": "Push to Password Pusher",
        "description": "Pushes a secret (e.g. a generated password) to Password Pusher and stores the resulting share URL as a workflow variable.",
    },
    {
        "type": "hudu_create_contact",
        "name": "Create Hudu contact",
        "description": "Creates a person/contact record in Hudu under the company linked to this workflow, for documentation purposes.",
    },
    {
        "type": "hudu_push_password",
        "name": "Push password to Hudu",
        "description": "Creates an asset password entry in Hudu under the company linked to this workflow for secure credential storage.",
    },
    {
        "type": "create_myportal_credential",
        "name": "Create MyPortal credential",
        "description": "Stores a newly rotated, organisation-controlled prior-step secret in this company's vault; never collect an employee's private password.",
    },
    {
        "type": "share_myportal_credential",
        "name": "Share MyPortal credential",
        "description": "Grants verified, least-privilege vault access and exposes a link (never plaintext) to later steps.",
    },
    {
        "type": "delete_staff_record",
        "name": "Delete staff record",
        "description": (
            "Deletes the staff record that triggered this workflow. "
            "Use this to remove duplicate entries, for example when the original onboarding request "
            "should be superseded by a record synced from Office 365."
        ),
    },
]

_WORKFLOW_STEP_FORM_SCHEMA: dict[str, dict[str, Any]] = {
    "*": {
        "fields": [
            {
                "name": "conditions.department_in",
                "label": "Only run for departments",
                "type": "text",
                "default": "",
                "description": "Optional comma-separated department names. Step is skipped when the staff department does not match.",
                "example": "Finance, Operations",
            },
            {
                "name": "conditions.custom_fields_truthy",
                "label": "Required tick-box fields",
                "type": "text",
                "default": "",
                "description": "Optional comma-separated custom field names that must be checked/true before this step runs.",
                "example": "needs_laptop, needs_phone",
            },
        ],
        "retry_policy": {"max_retries": 0},
        "failure_policy": {"mode": "fail_fast", "create_ticket_on_failure": True},
    },
    "create_ticket": {
        "fields": [
            {
                "name": "subject",
                "label": "Subject",
                "type": "text",
                "default": "${vars.staff.full_name} onboarding",
                "required": True,
            },
            {
                "name": "description",
                "label": "Description",
                "type": "textarea",
                "default": "Workflow started for ${vars.staff.full_name}.",
                "required": True,
            },
            {
                "name": "priority",
                "label": "Priority",
                "type": "select",
                "default": "normal",
                "options": ["low", "normal", "high", "urgent"],
            },
            {"name": "status", "label": "Status", "type": "text", "default": ""},
            {
                "name": "assigned_user_id",
                "label": "Assigned technician user ID",
                "type": "number",
                "required": False,
            },
            {
                "name": "store.ticket_number",
                "label": "Store ticket number variable",
                "type": "text",
                "default": "ticket_number",
            },
        ],
    },
    "update_ticket": {
        "fields": [
            {
                "name": "ticket_number",
                "label": "Ticket number",
                "type": "text",
                "default": "${vars.ticket_number}",
                "required": True,
            },
            {"name": "status", "label": "New status", "type": "text", "default": ""},
            {
                "name": "priority",
                "label": "New priority",
                "type": "select",
                "default": "",
                "options": ["", "low", "normal", "high", "urgent"],
            },
        ],
    },
    "reply_ticket": {
        "fields": [
            {
                "name": "ticket_number",
                "label": "Ticket number",
                "type": "text",
                "default": "${vars.ticket_number}",
                "required": True,
            },
            {
                "name": "body",
                "label": "Reply body",
                "type": "textarea",
                "default": "Workflow update for ${vars.staff.full_name}.",
                "required": True,
            },
            {
                "name": "is_internal",
                "label": "Internal note",
                "type": "checkbox",
                "default": False,
            },
        ],
    },
    "create_user": {
        "fields": [
            {
                "name": "user_principal_name",
                "label": "User Principal Name (email)",
                "type": "text",
                "default": "${vars.staff.email}",
                "description": (
                    "The login email / UPN for the new account. "
                    "You can build it from variables and fixed text, e.g. "
                    "${vars.staff.first_name}.${vars.staff.last_name}@company.com. "
                    "Falls back to the staff member's email address if left blank."
                ),
                "example": "${vars.staff.first_name}.${vars.staff.last_name}@company.com",
            },
            {
                "name": "display_name",
                "label": "Display name",
                "type": "text",
                "default": "${vars.staff.full_name}",
                "description": "Full name shown in Microsoft 365 and address lists.",
                "example": "${vars.staff.first_name} ${vars.staff.last_name}",
            },
            {
                "name": "given_name",
                "label": "First name",
                "type": "text",
                "default": "${vars.staff.first_name}",
            },
            {
                "name": "surname",
                "label": "Last name",
                "type": "text",
                "default": "${vars.staff.last_name}",
            },
            {
                "name": "job_title",
                "label": "Job title",
                "type": "text",
                "default": "${vars.staff.job_title}",
            },
            {
                "name": "department",
                "label": "Department",
                "type": "text",
                "default": "${vars.staff.department}",
            },
            {
                "name": "company_name",
                "label": "Company",
                "type": "text",
                "default": "${vars.staff.company_name}",
            },
            {
                "name": "office_location",
                "label": "Office location",
                "type": "text",
                "default": "${vars.staff.office_location}",
            },
            {
                "name": "usage_location",
                "label": "Usage location",
                "type": "text",
                "default": "US",
                "description": "Two-letter country code used for licensing.",
                "example": "US",
            },
            {
                "name": "mail_nickname",
                "label": "Mail nickname",
                "type": "text",
                "default": "${vars.staff.email_local_part}",
                "description": "Alias/local-part used for mailbox nickname.",
            },
            {
                "name": "password",
                "label": "Initial password",
                "type": "text",
                "default": "",
                "description": (
                    "Leave blank to generate a strong random password, or insert the "
                    "output of an earlier Generate password step. Avoid static passwords."
                ),
            },
            {
                "name": "force_change_password_next_signin",
                "label": "Require password change at first sign-in",
                "type": "checkbox",
                "default": True,
            },
            {
                "name": "account_enabled",
                "label": "Enable account immediately",
                "type": "checkbox",
                "default": True,
            },
        ],
    },
    "check_available_licenses": {
        "fields": [
            {
                "name": "licenses_csv",
                "label": "Licenses to check",
                "type": "text",
                "default": "",
                "description": (
                    "License SKU part numbers or license names, as shown on the company's "
                    "Licenses page."
                ),
                "example": "SPB,O365_BUSINESS_PREMIUM",
            },
            {
                "name": "match",
                "label": "A seat is needed in",
                "type": "select",
                "default": "all",
                "options": [
                    {"value": "all", "label": "Every license listed"},
                    {"value": "any", "label": "At least one license listed"},
                ],
            },
            {
                "name": "seats_required",
                "label": "Free seats needed per license",
                "type": "number",
                "min": 1,
                "default": 1,
            },
            {
                "name": "when_unavailable",
                "label": "If no license is available",
                "type": "select",
                "default": "pause",
                "options": [
                    {
                        "value": "pause",
                        "label": "Pause the workflow until a seat is free",
                    },
                    {"value": "continue", "label": "Carry on with the next step"},
                    {"value": "fail", "label": "Stop the workflow as failed"},
                ],
                "description": (
                    "A paused workflow re-checks automatically when license counts change, "
                    "and can be resumed from the workflow history."
                ),
            },
            {
                "name": "create_ticket_when_paused",
                "label": "Raise a helpdesk ticket when paused",
                "type": "checkbox",
                "default": False,
            },
            {
                "name": "refresh_m365",
                "label": "Refresh Microsoft 365 license counts first",
                "type": "checkbox",
                "default": True,
            },
        ],
    },
    "assign_licenses": {
        "fields": [
            {
                "name": "licenses_csv",
                "label": "License SKUs (comma separated)",
                "type": "text",
                "default": "",
                "description": "Comma-separated SKU part numbers to assign.",
                "example": "ENTERPRISEPACK,BUSINESS_PREMIUM",
            },
            {
                "name": "remove_existing_licenses",
                "label": "Remove existing licenses first",
                "type": "checkbox",
                "default": False,
            },
        ],
    },
    "add_to_groups": {
        "fields": [
            {
                "name": "group_ids_csv",
                "label": "Group IDs (comma separated)",
                "type": "text",
                "default": "",
                "description": "Microsoft 365 group object IDs.",
            },
            {
                "name": "group_names_csv",
                "label": "Group names (comma separated)",
                "type": "text",
                "default": "",
                "description": "Optional display names for readable configuration.",
            },
        ],
    },
    "set_manager": {
        "fields": [
            {
                "name": "manager_email",
                "label": "Manager email",
                "type": "text",
                "default": "",
                "description": "Primary manager identifier for Microsoft Graph lookup.",
                "example": "manager@company.com",
            },
            {
                "name": "manager_id",
                "label": "Manager object ID (optional)",
                "type": "text",
                "default": "",
            },
        ],
    },
    "send_welcome_email": {
        "fields": [
            {
                "name": "to",
                "label": "To address",
                "type": "text",
                "default": "${vars.staff.email}",
            },
            {
                "name": "cc",
                "label": "CC addresses",
                "type": "text",
                "default": "",
                "description": "Comma-separated email addresses.",
            },
            {
                "name": "bcc",
                "label": "BCC addresses",
                "type": "text",
                "default": "",
                "description": "Comma-separated email addresses.",
            },
            {
                "name": "subject",
                "label": "Email subject",
                "type": "text",
                "default": "Welcome to ${vars.staff.company_name}, ${vars.staff.first_name}",
            },
            {
                "name": "body",
                "label": "Email body",
                "type": "textarea",
                "default": "Hi ${vars.staff.first_name}, welcome to ${vars.staff.company_name}.",
            },
            {
                "name": "is_html",
                "label": "Body is HTML",
                "type": "checkbox",
                "default": False,
            },
        ],
    },
    "send_custom_email": {
        "fields": [
            {"name": "to", "label": "To addresses", "type": "text", "default": ""},
            {"name": "cc", "label": "CC addresses", "type": "text", "default": ""},
            {"name": "bcc", "label": "BCC addresses", "type": "text", "default": ""},
            {
                "name": "subject",
                "label": "Email subject",
                "type": "text",
                "default": "",
            },
            {"name": "body", "label": "Email body", "type": "textarea", "default": ""},
            {
                "name": "is_html",
                "label": "Body is HTML",
                "type": "checkbox",
                "default": False,
            },
            {
                "name": "reply_to",
                "label": "Reply-to address",
                "type": "text",
                "default": "",
            },
        ],
    },
    "email_requestor": {
        "fields": [
            {
                "name": "to",
                "label": "To address",
                "type": "text",
                "default": "${vars.requestor_email}",
                "description": "Defaults to the user who requested onboarding.",
            },
            {
                "name": "subject",
                "label": "Email subject",
                "type": "text",
                "default": "Onboarding update for ${vars.staff.full_name}",
            },
            {
                "name": "body",
                "label": "Email body",
                "type": "textarea",
                "default": "Account provisioning complete for ${vars.staff.full_name}.",
            },
            {
                "name": "is_html",
                "label": "Body is HTML",
                "type": "checkbox",
                "default": False,
            },
        ],
    },
    "offboard_account": {
        "fields": [
            {
                "name": "disable_sign_in",
                "label": "Disable sign-in",
                "type": "checkbox",
                "default": True,
            },
            {
                "name": "convert_to_shared_mailbox",
                "label": "Convert to shared mailbox",
                "type": "checkbox",
                "default": False,
                "description": "Converts the Exchange Online mailbox to Shared before assigned licenses are removed.",
            },
            {
                "name": "revoke_licenses",
                "label": "Remove assigned licenses",
                "type": "checkbox",
                "default": False,
            },
            {
                "name": "remove_from_groups",
                "label": "Remove from groups",
                "type": "checkbox",
                "default": False,
            },
            {
                "name": "disable_mailbox_rules",
                "label": "Disable all mailbox rules",
                "type": "checkbox",
                "default": False,
                "description": "Disables every inbox message rule on the offboarded mailbox.",
            },
            {
                "name": "remove_calendar_events",
                "label": "Cancel future calendar events",
                "type": "checkbox",
                "default": False,
                "description": (
                    "Runs Exchange Online Remove-CalendarEvents with -CancelOrganizedMeetings "
                    "for the offboarded user."
                ),
            },
            {
                "name": "forwarding_address",
                "label": "Forward mail to",
                "type": "text",
                "default": "",
                "description": (
                    "Email address to forward mail to. Supports ${vars.offboarding.email_forward_to} "
                    "to use the address selected on the offboarding request."
                ),
                "example": "${vars.offboarding.email_forward_to}",
            },
            {
                "name": "out_of_office_message",
                "label": "Out of office message",
                "type": "textarea",
                "default": "",
                "description": (
                    "Sets an automatic reply message on the mailbox. Supports "
                    "${vars.offboarding.out_of_office_message} to use the message entered on the request."
                ),
            },
            {
                "name": "mailbox_grant_emails",
                "label": "Grant Full Access to mailbox (comma-separated emails)",
                "type": "text",
                "default": "",
                "description": (
                    "Gives each address Full Access to the mailbox in Exchange Online, so it "
                    "appears in their Outlook. Runs before licences are removed. "
                    "Supports ${vars.offboarding.mailbox_grant_emails} to use the list from the request."
                ),
                "example": "${vars.offboarding.mailbox_grant_emails}",
            },
        ],
    },
    "m365_rename_upn_display_name": {
        "fields": [
            {
                "name": "upn_prefix",
                "label": "UPN prefix",
                "type": "text",
                "default": "former",
                "description": "Prefix added before the current UPN local-part.",
                "example": "former",
            },
            {
                "name": "display_name",
                "label": "Display name template",
                "type": "text",
                "default": "${vars.staff_full_name} (Former Staff)",
                "description": (
                    "Supports workflow variables, for example ${vars.staff.full_name}, "
                    "${vars.staff.email}, ${vars.now.date}, or ${vars.now.local.display}."
                ),
                "example": "${vars.staff.full_name} (Former Staff - ${vars.now.local.display})",
            },
        ],
    },
    "m365_update_org_fields": {
        "fields": [
            {
                "name": "department",
                "label": "Department value",
                "type": "text",
                "default": "Former Staff",
            },
            {
                "name": "company_name",
                "label": "Company value",
                "type": "text",
                "default": "Former Staff",
            },
        ],
    },
    "m365_hide_from_gal": {
        "fields": [
            {
                "name": "hidden",
                "label": "Hide from GAL",
                "type": "checkbox",
                "default": True,
            },
            {
                "name": "property_path",
                "label": "Graph property path",
                "type": "text",
                "default": "showInAddressList",
            },
        ],
    },
    "m365_identity_hygiene": {
        "fields": [
            {
                "name": "revoke_sign_in_sessions",
                "label": "Revoke sign-in sessions",
                "type": "checkbox",
                "default": True,
            },
        ],
    },
    "m365_add_teams_group_member": {
        "fields": [
            {
                "name": "group_ids_csv",
                "label": "Teams group IDs (comma separated)",
                "type": "text",
                "default": "",
                "description": "Microsoft 365 group object IDs backing Teams teams.",
                "example": "11111111-1111-1111-1111-111111111111,22222222-2222-2222-2222-222222222222",
            },
            {
                "name": "user_id",
                "label": "User object ID (optional)",
                "type": "text",
                "default": "",
                "description": "Optional override. Defaults to the workflow staff member's M365 user ID.",
            },
        ],
    },
    "m365_remove_teams_group_member": {
        "fields": [
            {
                "name": "group_ids_csv",
                "label": "Teams group IDs (comma separated)",
                "type": "text",
                "default": "",
                "description": "Microsoft 365 group object IDs to remove the user from. Leave blank to remove them from all groups and Teams they belong to.",
            },
            {
                "name": "user_id",
                "label": "User object ID (optional)",
                "type": "text",
                "default": "",
            },
        ],
    },
    "m365_remove_distribution_groups": {
        "fields": [
            {
                "name": "remove_distribution_lists",
                "label": "Remove from distribution lists",
                "type": "checkbox",
                "default": True,
                "description": "Removes them from every distribution list they are a member of.",
            },
            {
                "name": "remove_security_groups",
                "label": "Remove from security groups",
                "type": "checkbox",
                "default": True,
                "description": "Includes mail-enabled security groups. Dynamic and on-premises synced groups are skipped.",
            },
            {
                "name": "remove_mail_contacts",
                "label": "Remove matching mail contacts from distribution lists",
                "type": "checkbox",
                "default": True,
                "description": "Finds Exchange mail contacts that use their email address and removes those contacts from every distribution list.",
            },
        ],
    },
    "m365_add_sharepoint_site_member": {
        "fields": [
            {
                "name": "site_ids_csv",
                "label": "SharePoint site IDs (comma separated)",
                "type": "text",
                "default": "",
                "description": "Graph site IDs to grant access to.",
                "example": "contoso.sharepoint.com,12345678-aaaa-bbbb-cccc-1234567890ab,11111111-2222-3333-4444-555555555555",
            },
            {
                "name": "site_role",
                "label": "SharePoint role",
                "type": "select",
                "default": "write",
                "options": [
                    {"value": "write", "label": "Edit (write)"},
                    {"value": "read", "label": "Read"},
                ],
            },
            {
                "name": "user_id",
                "label": "User object ID (optional)",
                "type": "text",
                "default": "",
            },
        ],
    },
    "m365_remove_sharepoint_site_member": {
        "fields": [
            {
                "name": "site_ids_csv",
                "label": "SharePoint site IDs (comma separated)",
                "type": "text",
                "default": "",
                "description": "Graph site IDs to remove access from. Leave blank to check every SharePoint site.",
            },
            {
                "name": "user_id",
                "label": "User object ID (optional)",
                "type": "text",
                "default": "",
            },
        ],
    },
    "m365_export_onedrive": {
        "fields": [
            {
                "name": "destination_drive_id",
                "label": "Destination SharePoint drive ID (optional)",
                "type": "text",
                "default": "",
                "description": (
                    "Optional override. Leave blank to use the SharePoint site selected in the company's settings. "
                    "If overriding, this is the Graph drive ID for the destination SharePoint document library. "
                    "To find it in Microsoft Graph Explorer: get the site with "
                    "GET /sites/<tenant>.sharepoint.com:/sites/<site-name>, then list libraries with "
                    "GET /sites/<site-id>/drives and copy the target library's id. "
                    "For the default document library, GET /sites/<site-id>/drive also returns the id."
                ),
            },
            {
                "name": "destination_parent_item_id",
                "label": "Destination parent folder item ID",
                "type": "text",
                "default": "root",
                "description": (
                    "Drive item ID of the SharePoint folder that will receive the UPN-named export folder. "
                    "Use root for the library root, or list folders with "
                    "GET /drives/<drive-id>/root/children and copy the destination folder's id."
                ),
            },
            {
                "name": "source_protection_operation",
                "label": "Source protection operation",
                "type": "select",
                "default": "none",
                "description": (
                    "Explicitly disable the Entra account to prevent owner writes, or report that source protection was not requested. "
                    "A read sharing invitation does not remove an owner's write access."
                ),
                "options": [
                    {"value": "none", "label": "None (report not applied)"},
                    {"value": "disable_account", "label": "Disable Entra account"},
                ],
            },
            {
                "name": "require_source_protection",
                "label": "Require source protection",
                "type": "checkbox",
                "default": False,
                "description": "Pause the workflow unless the selected protection operation succeeds.",
            },
            {
                "name": "wait_for_completion",
                "label": "Wait for copy completion",
                "type": "checkbox",
                "default": True,
            },
            {
                "name": "copy_timeout_seconds",
                "label": "Copy timeout seconds",
                "type": "number",
                "default": 3600,
                "description": "Maximum time to wait for Graph to complete the asynchronous copy operation.",
            },
            {
                "name": "folder_conflict_behavior",
                "label": "Destination folder conflict behavior",
                "type": "select",
                "default": "fail",
                "description": "Controls what happens when the destination already contains a folder with the user's UPN.",
                "options": [
                    {"value": "fail", "label": "Fail (safest)"},
                    {"value": "rename", "label": "Rename new export"},
                ],
            },
        ],
    },
    "http_get": {
        "fields": [
            {
                "name": "url",
                "label": "Request URL",
                "type": "text",
                "default": "",
                "required": True,
                "description": "Supports workflow variables like ${vars.staff.email}.",
                "example": "https://api.example.com/users/${vars.staff.email}",
            },
            {
                "name": "headers_json",
                "label": "Headers (JSON object)",
                "type": "textarea",
                "default": "{}",
                "description": "JSON object of headers. Values can include ${vars.*}.",
                "example": '{"Authorization":"Bearer ${vars.system.api_token}"}',
            },
            {
                "name": "query_params_json",
                "label": "Query params (JSON object)",
                "type": "textarea",
                "default": "{}",
                "description": "JSON object of query parameters.",
                "example": '{"staffId":"${vars.staff_id}","status":"active"}',
            },
            {
                "name": "store_json",
                "label": "Workflow variables to store (JSON object)",
                "type": "textarea",
                "default": "{}",
                "description": "Map variable name to response path (e.g. body.id). Values persist only for this workflow run.",
                "example": '{"external_user_id":"body.id","sync_status":"body.status"}',
            },
            {
                "name": "timeout_seconds",
                "label": "Timeout seconds",
                "type": "number",
                "default": 30,
            },
        ],
    },
    "http_post": {
        "fields": [
            {
                "name": "url",
                "label": "Request URL",
                "type": "text",
                "default": "",
                "required": True,
                "description": "Supports workflow variables like ${vars.staff.email}.",
                "example": "https://api.example.com/users",
            },
            {
                "name": "headers_json",
                "label": "Headers (JSON object)",
                "type": "textarea",
                "default": '{"Content-Type":"application/json"}',
                "description": "JSON object of headers. Values can include ${vars.*}.",
            },
            {
                "name": "query_params_json",
                "label": "Query params (JSON object)",
                "type": "textarea",
                "default": "{}",
                "description": "JSON object of query parameters.",
            },
            {
                "name": "json_body",
                "label": "JSON body",
                "type": "textarea",
                "default": "{}",
                "description": "JSON object/array sent as request body. Supports ${vars.*}.",
                "example": '{"email":"${vars.staff.email}","firstName":"${vars.staff.first_name}"}',
            },
            {
                "name": "store_json",
                "label": "Workflow variables to store (JSON object)",
                "type": "textarea",
                "default": "{}",
                "description": "Map variable name to response path (e.g. body.id). Values persist only for this workflow run.",
                "example": '{"external_user_id":"body.id","external_ticket_id":"body.ticket.id"}',
            },
            {
                "name": "timeout_seconds",
                "label": "Timeout seconds",
                "type": "number",
                "default": 30,
            },
        ],
    },
    "curl_text": {
        "fields": [
            {
                "name": "url",
                "label": "Request URL",
                "type": "text",
                "default": "",
                "required": True,
                "description": "HTTP/HTTPS URL to fetch via CURL. Supports workflow variables like ${vars.staff.email}.",
                "example": "https://example.com/api/source?email=${vars.staff.email}",
            },
            {
                "name": "store_json",
                "label": "Workflow variables to store (JSON object)",
                "type": "textarea",
                "default": '{"external_text":"body"}',
                "description": "Map variable name to response path. CURL response is stored as plain text in `body`.",
                "example": '{"external_text":"body"}',
            },
            {
                "name": "timeout_seconds",
                "label": "Timeout seconds",
                "type": "number",
                "default": 30,
            },
        ],
    },
    "build_variable": {
        "fields": [
            {
                "name": "value",
                "label": "Value",
                "type": "text",
                "default": "",
                "required": True,
                "description": (
                    "Combine text with workflow variables. Shape each variable with functions such as "
                    "lower, left(1) or nospace. Extra spaces at the start and end are removed."
                ),
                "example": "${vars.staff.first_name | lower}${vars.staff.last_name | left(1) | lower}@example.com",
            },
            {
                "name": "output_var",
                "label": "Save as variable",
                "type": "text",
                "default": "built_value",
                "required": True,
                "description": (
                    "Name later steps use to insert this value, e.g. ${vars.staff_email_address}. "
                    "Letters, numbers, dots, dashes and underscores only."
                ),
            },
            {
                "name": "allow_empty",
                "label": "Allow an empty result",
                "type": "checkbox",
                "default": False,
                "description": "When off, the step fails if the value works out empty so later steps never use a blank value.",
            },
            {
                "name": "secret",
                "label": "Treat as a secret",
                "type": "checkbox",
                "default": False,
                "description": (
                    "Hides the value in workflow history. Values built from a password or other "
                    "secret are always hidden."
                ),
            },
        ],
    },
    "generate_password": {
        "fields": [
            {
                "name": "length",
                "label": "Password length",
                "type": "number",
                "default": 16,
                "description": "Number of characters in the generated password (8–128).",
            },
            {
                "name": "use_upper",
                "label": "Include uppercase letters",
                "type": "checkbox",
                "default": True,
            },
            {
                "name": "use_digits",
                "label": "Include digits",
                "type": "checkbox",
                "default": True,
            },
            {
                "name": "use_symbols",
                "label": "Include symbols",
                "type": "checkbox",
                "default": True,
            },
            {
                "name": "output_var",
                "label": "Store password as variable",
                "type": "text",
                "default": "generated_password",
                "description": "Workflow variable name used to reference this password in later steps, e.g. ${vars.generated_password}.",
            },
        ],
    },
    "generate_kid_friendly_password": {
        "fields": [
            {
                "name": "output_var",
                "label": "Store password as variable",
                "type": "text",
                "default": "generated_password",
                "description": (
                    "Workflow variable name used to reference this password in later steps, "
                    "e.g. ${vars.generated_password}. The password will also be available as "
                    "${vars.generated_password} automatically."
                ),
            },
        ],
    },
    "push_to_password_pusher": {
        "fields": [
            {
                "name": "payload",
                "label": "Secret text",
                "type": "text",
                "default": "${vars.generated_password}",
                "description": "The secret to push (e.g. a generated password). Supports workflow variables.",
                "example": "${vars.generated_password}",
            },
            {
                "name": "expire_after_days",
                "label": "Expire after days",
                "type": "number",
                "default": 7,
                "description": "Number of days before the push expires (leave blank to use the Password Pusher default).",
            },
            {
                "name": "expire_after_views",
                "label": "Expire after views",
                "type": "number",
                "default": 5,
                "description": "Number of views before the push expires (leave blank to use the Password Pusher default).",
            },
            {
                "name": "deletable_by_viewer",
                "label": "Deletable by viewer",
                "type": "checkbox",
                "default": True,
                "description": "Allow the recipient to delete the push before it expires.",
            },
            {
                "name": "retrieval_step",
                "label": "Require retrieval step",
                "type": "checkbox",
                "default": True,
                "description": "Require the recipient to click through an extra confirmation step before viewing the secret.",
            },
            {
                "name": "note",
                "label": "Note",
                "type": "text",
                "default": "",
                "description": "Optional note attached to the push (visible to the recipient).",
            },
            {
                "name": "output_var",
                "label": "Store push URL as variable",
                "type": "text",
                "default": "push_url",
                "description": "Workflow variable name used to reference the share URL in later steps, e.g. ${vars.push_url}.",
            },
        ],
    },
    "hudu_create_contact": {
        "fields": [
            {
                "name": "first_name",
                "label": "First name",
                "type": "text",
                "default": "${vars.staff.first_name}",
                "description": "First name of the person to create in Hudu.",
            },
            {
                "name": "last_name",
                "label": "Last name",
                "type": "text",
                "default": "${vars.staff.last_name}",
                "description": "Last name of the person to create in Hudu.",
            },
            {
                "name": "email",
                "label": "Email",
                "type": "text",
                "default": "${vars.staff.email}",
                "description": "Email address of the person.",
            },
            {
                "name": "job_title",
                "label": "Job title",
                "type": "text",
                "default": "${vars.staff.job_title}",
                "description": "Job title of the person.",
            },
            {
                "name": "phone",
                "label": "Phone",
                "type": "text",
                "default": "${vars.staff.mobile_phone}",
                "description": "Phone number of the person.",
            },
            {
                "name": "notes",
                "label": "Notes",
                "type": "text",
                "default": "",
                "description": "Optional notes to attach to the Hudu contact.",
            },
        ],
    },
    "hudu_push_password": {
        "fields": [
            {
                "name": "name",
                "label": "Password name / label",
                "type": "text",
                "default": "${vars.staff.full_name} - Account Password",
                "description": "Display name for this credential in Hudu.",
                "example": "${vars.staff.full_name} - Account Password",
            },
            {
                "name": "password",
                "label": "Password",
                "type": "text",
                "default": "${vars.generated_password}",
                "description": "The password value to store. Supports workflow variables.",
                "example": "${vars.generated_password}",
            },
            {
                "name": "username",
                "label": "Username",
                "type": "text",
                "default": "${vars.staff.email}",
                "description": "Associated username for this credential.",
            },
            {
                "name": "url",
                "label": "URL",
                "type": "text",
                "default": "",
                "description": "Optional URL associated with this credential (e.g. login page).",
            },
            {
                "name": "description",
                "label": "Description",
                "type": "text",
                "default": "",
                "description": "Optional description for this credential entry.",
            },
        ],
    },
    "create_myportal_credential": {
        "fields": [
            {"name": "credential_name", "label": "Credential name", "type": "text", "default": "${vars.staff.full_name} - Account", "required": True, "description": "Supports workflow variable templates."},
            {"name": "username", "label": "Username", "type": "text", "default": "${vars.staff.email}"},
            {"name": "credential_class", "label": "Class", "type": "select", "default": "user", "options": ["user", "shared", "service", "device", "other"]},
            {"name": "secret_source", "label": "Secret source", "type": "text", "default": "${vars.generated_password}", "required": True, "description": "Must be a protected output from an earlier step. Literal passwords cannot be saved."},
            {"name": "owner", "label": "Owner", "type": "text", "default": "${vars.staff.full_name}"},
            {"name": "asset_id", "label": "Linked asset ID (optional)", "type": "number", "required": False},
            {"name": "ticket_id", "label": "Linked ticket ID (optional)", "type": "number", "required": False},
            {"name": "expires_on", "label": "Expiry date (optional)", "type": "date", "required": False},
            {"name": "review_on", "label": "Review date (optional)", "type": "date", "required": False},
            {"name": "credential_output_var", "label": "Store credential ID as variable", "type": "text", "default": "credential_id", "description": "Only the non-secret credential ID is made available to later steps."},
        ],
    },
    "share_myportal_credential": {
        "fields": [
            {"name": "credential_id", "label": "Credential ID", "type": "text", "default": "${vars.credential_id}", "required": True, "description": "ID from Create MyPortal credential or a same-company credential."},
            {"name": "selector_type", "label": "Recipient selector", "type": "select", "options": ["staff", "job_title", "external"], "required": True},
            {"name": "staff_id", "label": "Staff ID", "type": "text", "required": False},
            {"name": "job_title", "label": "Job title", "type": "text", "required": False},
            {"name": "recipient_email", "label": "External recipient email", "type": "text", "required": False},
            {"name": "permissions", "label": "Permissions", "type": "text", "default": "reveal", "required": True, "description": "Comma-separated: enumerate, reveal, share, administer."},
            {"name": "reason", "label": "Reason", "type": "textarea", "required": True},
            {"name": "expires_at", "label": "Expiry (UTC, required for external)", "type": "text", "required": False},
            {"name": "verification_code", "label": "Independent verification code", "type": "text", "required": False, "description": "Required for external one-time shares; deliver separately."},
            {"name": "output_var", "label": "Output object variable", "type": "text", "default": "credential_share", "required": True},
        ],
    },
    "run_rmm_script": {
        "fields": [
            {
                "name": "script_id",
                "label": "Script",
                "type": "select",
                "default": "",
                "required": True,
                "options": [{"value": "", "label": "Choose a script…"}],
                "description": "Scripts synced to RMM for this company, including Common scripts.",
            },
            {
                "name": "asset_id",
                "label": "Run on device",
                "type": "select",
                "default": "",
                "required": True,
                "options": [{"value": "", "label": "Choose a device…"}],
                "description": "Devices of this company with the MyPortal RMM agent installed.",
            },
            {
                "name": "script_values_json",
                "label": "Script values",
                "type": "text",
                "default": "",
                "required": False,
                "description": (
                    "Optional values for the script's parameters or environment variables, by name. "
                    "Values can use workflow variables, e.g. the staff member's email address."
                ),
            },
            {
                "name": "success_exit_codes",
                "label": "Continue on exit code",
                "type": "text",
                "default": "0",
                "description": "The workflow continues when the script finishes with one of these codes.",
                "example": "0, 3010",
            },
            {
                "name": "failure_exit_codes",
                "label": "Stop on exit code",
                "type": "text",
                "default": "",
                "required": False,
                "description": "The step fails when the script finishes with one of these codes.",
                "example": "1, 2",
            },
            {
                "name": "other_exit_codes",
                "label": "Any other result",
                "type": "select",
                "default": "fail",
                "options": [
                    {"value": "fail", "label": "Fail the step"},
                    {"value": "retry", "label": "Run the script again after a wait"},
                ],
                "description": (
                    "What happens on any other exit code, or when the device does not run the script. "
                    "Running it again suits a script that checks whether on-premises work is done yet."
                ),
            },
            {
                "name": "retry_interval_minutes",
                "label": "Wait before running again (minutes)",
                "type": "number",
                "default": 5,
                "min": 1,
                "max": 1440,
            },
            {
                "name": "timeout_minutes",
                "label": "Give up after (minutes)",
                "type": "number",
                "default": 60,
                "min": 1,
                "max": 10080,
                "description": "The step fails if the script has not finished with a continue or stop exit code by then.",
            },
        ],
    },
    "wait_for_webhook": {
        "fields": [
            {
                "name": "expected_values",
                "label": "Values the callback sends",
                "type": "text",
                "default": "",
                "description": (
                    "Optional names of the values your external automation posts back "
                    "in the callback body. Listing them here lets later steps pick them "
                    "from the variable helper."
                ),
                "example": "laptop_serial, phone_number",
            },
        ],
    },
    "suspend_until": {
        "fields": [
            {
                "name": "resume_mode",
                "label": "Resume the workflow",
                "type": "select",
                "default": "duration",
                "required": True,
                "options": [
                    {"value": "duration", "label": "After a set amount of time"},
                    {"value": "scheduled_date", "label": "At the offboarding (or start) date and time"},
                    {"value": "datetime", "label": "At a specific date and time"},
                ],
                "description": (
                    "The offboarding date is the date and time chosen on the offboarding request, even when "
                    "the request was actioned immediately. Onboarding workflows use the start date."
                ),
            },
            {
                "name": "duration_value",
                "label": "Wait for",
                "type": "number",
                "default": 15,
                "min": 1,
                "max": 527040,
                "required": False,
                "description": "Used when resuming after a set amount of time.",
            },
            {
                "name": "duration_unit",
                "label": "Unit",
                "type": "select",
                "default": "minutes",
                "required": False,
                "options": [
                    {"value": "minutes", "label": "Minutes"},
                    {"value": "hours", "label": "Hours"},
                    {"value": "days", "label": "Days"},
                ],
            },
            {
                "name": "resume_at",
                "label": "Resume at",
                "type": "text",
                "default": "",
                "required": False,
                "description": (
                    "Used when resuming at a specific date and time. A date and time in the company's "
                    "time zone, or a workflow variable holding one."
                ),
                "example": "2027-01-31 17:00",
            },
        ],
    },
}

# ---------------------------------------------------------------------------
# Workflow designer metadata
#
# The designer UI groups steps by category and shows which variables each
# step makes available to later steps.  Output names mirror the keys each
# step returns in ``app/services/staff_onboarding_workflows.py``; every key a
# step returns is copied into the workflow variables as ``${vars.<key>}``.
# ---------------------------------------------------------------------------

_WORKFLOW_STEP_CATEGORIES: list[dict[str, str]] = [
    {"key": "m365", "label": "Microsoft 365"},
    {"key": "tickets", "label": "Tickets"},
    {"key": "email", "label": "Email"},
    {"key": "variables", "label": "Variables"},
    {"key": "passwords", "label": "Passwords & credentials"},
    {"key": "integrations", "label": "Integrations"},
    {"key": "web", "label": "Web requests"},
    {"key": "flow", "label": "Pauses & callbacks"},
    {"key": "rmm", "label": "Devices (RMM)"},
    {"key": "records", "label": "MyPortal records"},
]


def _out(name: str, label: str, *, secret: bool = False) -> dict[str, Any]:
    output: dict[str, Any] = {"name": name, "label": label}
    if secret:
        output["secret"] = True
    return output


_TICKET_OUTPUTS = [
    _out("ticket_id", "Ticket ID"),
    _out("ticket_number", "Ticket number"),
]
_EMAIL_OUTPUTS = [
    _out("email_sent", "Email was sent"),
    _out("recipients", "Recipients"),
    _out("subject", "Email subject"),
]
_HTTP_OUTPUTS = [
    _out("status_code", "Response status code"),
    _out("body", "Response body"),
]
_GENERATED_PASSWORD_OUTPUTS = [
    _out("generated_password", "Generated password", secret=True),
]

# ``output_fields`` names config fields whose value becomes an extra variable
# name; ``mapping_fields`` names key/value fields whose keys become variables.
_WORKFLOW_STEP_DESIGNER_META: dict[str, dict[str, Any]] = {
    "create_user": {
        "category": "m365",
        "outputs": [
            _out("m365_user_id", "Microsoft 365 user ID"),
            _out("user_principal_name", "Sign-in name (UPN)"),
            _out("generated_password", "Initial password", secret=True),
        ],
    },
    "check_available_licenses": {
        "category": "m365",
        "outputs": [
            _out("licenses_available", "A license is available"),
            _out("available_licenses", "Licenses with a free seat"),
            _out("unavailable_licenses", "Licenses with no free seat"),
            _out("license_availability", "Seat counts per license"),
        ],
    },
    "assign_licenses": {
        "category": "m365",
        "outputs": [
            _out("m365_user_id", "Microsoft 365 user ID"),
            _out("licenses_assigned", "Licenses assigned"),
            _out("licenses_removed", "Licenses removed"),
        ],
    },
    "add_to_groups": {
        "category": "m365",
        "outputs": [
            _out("m365_user_id", "Microsoft 365 user ID"),
            _out("groups_added", "Groups added"),
        ],
    },
    "set_manager": {
        "category": "m365",
        "outputs": [
            _out("m365_user_id", "Microsoft 365 user ID"),
            _out("manager_id", "Manager object ID"),
            _out("manager_set", "Manager was set"),
        ],
    },
    "m365_add_teams_group_member": {"category": "m365", "outputs": []},
    "m365_remove_teams_group_member": {"category": "m365", "outputs": []},
    "m365_add_sharepoint_site_member": {"category": "m365", "outputs": []},
    "m365_remove_sharepoint_site_member": {"category": "m365", "outputs": []},
    "m365_remove_distribution_groups": {
        "category": "m365",
        "outputs": [
            _out("m365_user_id", "Microsoft 365 user ID"),
            _out("groups_removed", "Distribution lists and security groups removed"),
            _out("contact_memberships_removed", "Mail contact list memberships removed"),
            _out("mail_contacts_found", "Matching mail contacts found"),
        ],
    },
    "offboard_account": {
        "category": "m365",
        "outputs": [
            _out("m365_user_id", "Microsoft 365 user ID"),
            _out("licenses_removed", "Number of licenses removed"),
            _out("groups_removed", "Number of groups removed"),
            _out("mailbox_rules_disabled", "Number of mailbox rules disabled"),
            _out("converted_to_shared_mailbox", "Mailbox converted to shared"),
            _out("out_of_office_set", "Out-of-office reply set"),
            _out("email_forwarding_set", "Email forwarding set"),
        ],
    },
    "m365_rename_upn_display_name": {
        "category": "m365",
        "outputs": [
            _out("m365_user_id", "Microsoft 365 user ID"),
            _out("previous.userPrincipalName", "Previous sign-in name"),
            _out("previous.displayName", "Previous display name"),
        ],
    },
    "m365_update_org_fields": {
        "category": "m365",
        "outputs": [_out("m365_user_id", "Microsoft 365 user ID")],
    },
    "m365_hide_from_gal": {
        "category": "m365",
        "outputs": [
            _out("m365_user_id", "Microsoft 365 user ID"),
            _out("hidden", "Hidden from address list"),
        ],
    },
    "m365_identity_hygiene": {
        "category": "m365",
        "outputs": [
            _out("m365_user_id", "Microsoft 365 user ID"),
            _out("revoke_sign_in_sessions", "Sign-in sessions revoked"),
        ],
    },
    "m365_export_onedrive": {
        "category": "m365",
        "outputs": [
            _out("m365_user_id", "Microsoft 365 user ID"),
            _out("destination_folder_name", "Export folder name"),
            _out("destination_folder_web_url", "Export folder link"),
            _out("copy_status", "Copy status"),
            _out("export_verified", "Export verified"),
        ],
    },
    "create_ticket": {
        "category": "tickets",
        "outputs": list(_TICKET_OUTPUTS),
        "mapping_fields": ["store"],
    },
    "update_ticket": {"category": "tickets", "outputs": list(_TICKET_OUTPUTS)},
    "reply_ticket": {
        "category": "tickets",
        "outputs": [*_TICKET_OUTPUTS, _out("reply_id", "Reply ID")],
    },
    "send_welcome_email": {"category": "email", "outputs": list(_EMAIL_OUTPUTS)},
    "send_custom_email": {"category": "email", "outputs": list(_EMAIL_OUTPUTS)},
    "email_requestor": {"category": "email", "outputs": list(_EMAIL_OUTPUTS)},
    "build_variable": {
        "category": "variables",
        "outputs": [],
        "output_fields": [
            {"field": "output_var", "label": "Built value", "sample_from": "value", "secret_field": "secret"}
        ],
    },
    "generate_password": {
        "category": "passwords",
        "outputs": list(_GENERATED_PASSWORD_OUTPUTS),
        "output_fields": [{"field": "output_var", "label": "Generated password", "secret": True}],
    },
    "generate_kid_friendly_password": {
        "category": "passwords",
        "outputs": list(_GENERATED_PASSWORD_OUTPUTS),
        "output_fields": [{"field": "output_var", "label": "Generated password", "secret": True}],
    },
    "push_to_password_pusher": {
        "category": "passwords",
        "outputs": [_out("push_url", "Password Pusher link")],
        "output_fields": [{"field": "output_var", "label": "Password Pusher link"}],
    },
    "create_myportal_credential": {
        "category": "passwords",
        "outputs": [
            _out("credential_id", "Credential ID"),
            _out("credential_version", "Credential version"),
        ],
        "output_fields": [{"field": "credential_output_var", "label": "Credential ID"}],
    },
    "share_myportal_credential": {
        "category": "passwords",
        "outputs": [
            _out("grant_id", "Share grant ID"),
            _out("url", "Share link", secret=True),
        ],
        "output_fields": [
            {"field": "output_var", "label": "Share details", "suffixes": ["url", "grant_id"]}
        ],
    },
    "hudu_create_contact": {
        "category": "integrations",
        "outputs": [
            _out("hudu_person_id", "Hudu contact ID"),
            _out("hudu_person_name", "Hudu contact name"),
        ],
    },
    "hudu_push_password": {
        "category": "integrations",
        "outputs": [
            _out("hudu_asset_password_id", "Hudu password ID"),
            _out("hudu_password_name", "Hudu password name"),
        ],
    },
    "http_get": {
        "category": "web",
        "outputs": list(_HTTP_OUTPUTS),
        "mapping_fields": ["store_json"],
    },
    "http_post": {
        "category": "web",
        "outputs": list(_HTTP_OUTPUTS),
        "mapping_fields": ["store_json"],
    },
    "curl_text": {
        "category": "web",
        "outputs": list(_HTTP_OUTPUTS),
        "mapping_fields": ["store_json"],
    },
    "run_rmm_script": {
        "category": "rmm",
        "outputs": [
            _out("script_exit_code", "Script exit code"),
            _out("script_output", "Script output"),
            _out("script_status", "Script run status"),
            _out("script_run_id", "Script run ID"),
            _out("script_name", "Script name"),
        ],
    },
    "wait_for_webhook": {
        "category": "flow",
        "outputs": [],
        "list_fields": ["expected_values"],
    },
    "suspend_until": {
        "category": "flow",
        "outputs": [
            _out("suspended_until", "Suspended until (UTC)"),
            _out("resumed_at", "Resumed at (UTC)"),
        ],
    },
    "delete_staff_record": {
        "category": "records",
        "outputs": [_out("deleted", "Staff record deleted")],
    },
    "disable_myportal_account": {
        "category": "records",
        "outputs": [_out("disabled", "Portal account disabled")],
    },
}

# Presentation hints for the designer.  ``tags`` fields hold comma-separated
# lists, ``mapping`` fields hold JSON objects edited row by row, ``json``
# fields hold a raw JSON body and ``variable_name`` fields name a new variable.
_WORKFLOW_FIELD_WIDGETS: dict[str, str] = {
    "conditions.department_in": "tags",
    "conditions.custom_fields_truthy": "tags",
    "to": "tags",
    "cc": "tags",
    "bcc": "tags",
    "licenses_csv": "tags",
    "group_ids_csv": "tags",
    "group_names_csv": "tags",
    "site_ids_csv": "tags",
    "mailbox_grant_emails": "tags",
    "permissions": "tags",
    "expected_values": "tags",
    "success_exit_codes": "tags",
    "failure_exit_codes": "tags",
    "script_values_json": "mapping",
    "headers_json": "mapping",
    "query_params_json": "mapping",
    "store_json": "mapping",
    "json_body": "json",
    "output_var": "variable_name",
    "credential_output_var": "variable_name",
    "store.ticket_number": "variable_name",
}


def _designer_step_catalog(catalog: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return the step catalog enriched with designer category and outputs."""

    enriched: list[dict[str, Any]] = []
    for item in catalog:
        meta = _WORKFLOW_STEP_DESIGNER_META.get(str(item.get("type") or ""), {})
        entry = dict(item)
        entry["category"] = meta.get("category", "records")
        entry["outputs"] = [dict(output) for output in meta.get("outputs", [])]
        for key in ("output_fields", "mapping_fields", "list_fields"):
            if meta.get(key):
                entry[key] = [
                    dict(value) if isinstance(value, dict) else value
                    for value in meta[key]
                ]
        enriched.append(entry)
    return enriched


def _designer_step_form_schema() -> dict[str, dict[str, Any]]:
    """Return the step form schema with designer widget hints applied."""

    decorated: dict[str, dict[str, Any]] = {}
    for step_type, schema in _WORKFLOW_STEP_FORM_SCHEMA.items():
        fields = []
        for field in schema.get("fields", []):
            entry = dict(field)
            widget = _WORKFLOW_FIELD_WIDGETS.get(str(entry.get("name") or ""))
            if widget:
                entry["widget"] = widget
            options = entry.get("options")
            if isinstance(options, list):
                entry["options"] = [
                    dict(option)
                    if isinstance(option, dict)
                    else {"value": str(option), "label": str(option).replace("_", " ").capitalize()}
                    for option in options
                ]
            fields.append(entry)
        decorated[step_type] = {**schema, "fields": fields}
    return decorated


def _variable(name: str, label: str, sample: Any = None) -> dict[str, Any]:
    entry: dict[str, Any] = {"name": name, "label": label}
    if sample is not None:
        entry["sample"] = sample
    return entry


async def _build_workflow_variable_catalog(
    company_id: int, *, direction: str, company: Mapping[str, Any] | None = None
) -> list[dict[str, Any]]:
    """Describe the variables every step of a workflow can use.

    Names match the keys built by ``_execute_policy_steps`` in the workflow
    service.  Values are never included, only illustrative samples.
    """

    is_offboarding = direction == staff_workflow_repo.DIRECTION_OFFBOARDING
    person = "Departing staff member" if is_offboarding else "New staff member"
    company_name = str((company or {}).get("name") or "").strip() or "Example Pty Ltd"
    groups: list[dict[str, Any]] = [
        {
            "key": "staff",
            "label": person,
            "variables": [
                _variable("staff.first_name", "First name", "Jane"),
                _variable("staff.last_name", "Last name", "Citizen"),
                _variable("staff.full_name", "Full name", "Jane Citizen"),
                _variable("staff.email", "Email address", "jane.citizen@example.com"),
                _variable("staff.email_local_part", "Email before the @", "jane.citizen"),
                _variable("staff.job_title", "Job title", "Accounts Officer"),
                _variable("staff.department", "Department", "Finance"),
                _variable("staff.office_location", "Office location", "Head office"),
                _variable("staff.mobile_phone", "Mobile phone", "0400 000 000"),
                _variable(
                    "staff.on_premises_sid",
                    "On-premises SID (Active Directory)",
                    "S-1-5-21-1004336348-1177238915-682003330-1105",
                ),
                _variable("staff.company_name", "Company name", company_name),
                _variable("staff_id", "MyPortal staff ID", 1024),
            ],
        },
        {
            "key": "request",
            "label": "Request & company",
            "variables": [
                _variable("requestor_email", "Requester's email", "manager@example.com"),
                _variable("company_name", "Company name", company_name),
                _variable("company_id", "MyPortal company ID", company_id),
            ],
        },
    ]
    if is_offboarding:
        groups.append(
            {
                "key": "offboarding",
                "label": "Offboarding request",
                "variables": [
                    _variable(
                        "offboarding.out_of_office_message",
                        "Out-of-office message",
                        "Jane has left the company. Please contact accounts@example.com.",
                    ),
                    _variable(
                        "offboarding.email_forward_to",
                        "Forward email to",
                        "accounts@example.com",
                    ),
                    _variable(
                        "offboarding.mailbox_grant_emails",
                        "Give mailbox access to",
                        "manager@example.com",
                    ),
                    _variable(
                        "offboarding.ticket_number",
                        "Linked ticket number",
                        "1042",
                    ),
                    _variable(
                        "offboarding.termination_at",
                        "Termination date and time (UTC)",
                        "2026-12-18T07:00:00Z",
                    ),
                ],
            }
        )
    groups.append(
        {
            "key": "dates",
            "label": "Dates & times",
            "variables": [
                _variable("now.date", "Today's date (UTC)", "2026-11-01"),
                _variable("now.datetime_utc", "Date and time (UTC)", "2026-11-01 09:30:00 UTC"),
                _variable("now.iso", "Timestamp (ISO 8601)", "2026-11-01T09:30:00+00:00"),
                _variable("now.local.date", "Today's date (company time)", "2026-11-01"),
                _variable("now.local.display", "Today's date, readable", "Nov 01, 2026"),
                _variable("now.local.datetime", "Date and time (company time)", "2026-11-01 20:30:00 AEDT"),
                _variable("now.local.timezone", "Company time zone", "Australia/Sydney"),
            ],
        }
    )
    try:
        definitions = await staff_custom_fields_repo.list_field_definitions(company_id)
    except Exception:  # noqa: BLE001 - the designer still works without custom fields
        definitions = []
    custom_variables = []
    for definition in definitions or []:
        name = str(definition.get("name") or "").strip()
        if not name:
            continue
        field_type = str(definition.get("field_type") or "text")
        entry = _variable(
            f"custom_fields.{name}",
            str(definition.get("display_name") or name),
            True if field_type == "checkbox" else None,
        )
        entry["field_type"] = field_type
        entry["field_name"] = name
        custom_variables.append(entry)
    if custom_variables:
        groups.append(
            {
                "key": "custom_fields",
                "label": "Staff custom fields",
                "variables": custom_variables,
            }
        )
    return groups


def _designer_payload_extras(direction: str) -> dict[str, Any]:
    catalog = (
        _OFFBOARDING_STEP_CATALOG
        if direction == staff_workflow_repo.DIRECTION_OFFBOARDING
        else _ONBOARDING_STEP_CATALOG
    )
    return {
        "step_catalog": _designer_step_catalog(catalog),
        "step_form_schema": _designer_step_form_schema(),
        "step_categories": [dict(item) for item in _WORKFLOW_STEP_CATEGORIES],
    }



async def _add_rmm_script_step_choices(
    step_form_schema: dict[str, dict[str, Any]], company_id: int
) -> None:
    """Offer this company's RMM scripts and devices in the Run Script step."""
    schema = step_form_schema.get(staff_workflow_scripts.STEP_TYPE)
    if not schema:
        return
    try:
        choices = await staff_workflow_scripts.designer_choices(company_id)
    except Exception as exc:  # noqa: BLE001 - the designer still opens without RMM
        log_warning(
            "Could not list RMM scripts for the workflow designer",
            company_id=company_id,
            error=str(exc),
        )
        choices = {"scripts": [], "assets": []}
    sources = {"script_id": choices["scripts"], "asset_id": choices["assets"]}
    for field in schema.get("fields", []):
        extra = sources.get(str(field.get("name") or ""))
        if extra is None:
            continue
        placeholder = [dict(option) for option in field.get("options") or []][:1]
        field["options"] = placeholder + [dict(option) for option in extra]
        if not extra:
            field["description"] = (
                "No scripts are synced for this company yet."
                if field["name"] == "script_id"
                else "No device of this company has the MyPortal RMM agent installed yet."
            )


def _collect_validation_errors(exc: ValidationError) -> list[str]:
    errors: list[str] = []
    for item in exc.errors():
        loc = ".".join(str(part) for part in item.get("loc") or [])
        message = str(item.get("msg") or "Invalid value")
        errors.append(f"{loc}: {message}" if loc else message)
    return errors or ["Invalid workflow policy payload."]


def _parse_json_object(
    value: Any, *, field_name: str
) -> tuple[dict[str, Any] | None, str | None]:
    if value is None or value == "":
        return {}, None
    if isinstance(value, dict):
        return dict(value), None
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return {}, None
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            return None, f"{field_name} must be valid JSON: {exc.msg}."
        if not isinstance(parsed, dict):
            return None, f"{field_name} must decode to an object."
        return parsed, None
    return None, f"{field_name} must be a JSON object."


def _parse_json_list(
    value: Any, *, field_name: str
) -> tuple[list[Any] | None, str | None]:
    if value is None or value == "":
        return None, None
    if isinstance(value, list):
        return list(value), None
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None, None
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            return None, f"{field_name} must be valid JSON: {exc.msg}."
        if not isinstance(parsed, list):
            return None, f"{field_name} must decode to an array."
        return parsed, None
    return None, f"{field_name} must be a JSON array."


def _normalise_workflow_config(raw_config: dict[str, Any] | None) -> dict[str, Any]:
    config: dict[str, Any] = dict(raw_config or {})
    # Backward compatibility: steps saved before WorkflowStepDefinition was introduced may
    # not have a 'key' field.  Derive the key from 'type' so they pass schema validation
    # without requiring a data migration.
    for step_list_key in ("steps", "offboarding_steps"):
        step_list = config.get(step_list_key)
        if isinstance(step_list, list):
            normalised: list[Any] = []
            for step in step_list:
                if isinstance(step, dict) and not step.get("key"):
                    raw_type = str(step.get("type") or "").strip().lower()
                    if raw_type:
                        step = {**step, "key": raw_type}
                normalised.append(step)
            config[step_list_key] = normalised
    try:
        validated = WorkflowConfigSchema.model_validate(config)
        advanced = WorkflowAdvancedSettings.model_validate(config)
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "message": "Invalid workflow config.",
                "errors": _collect_validation_errors(exc),
            },
        ) from exc
    return {
        **validated.model_dump(mode="python"),
        **advanced.model_dump(mode="python", exclude_unset=True),
    }


def _config_with_saved_settings(
    config: dict[str, Any], existing: dict[str, Any] | None
) -> dict[str, Any]:
    """Keep saved advanced settings the request did not mention.

    The designer does not send them, so saving there must not drop them."""
    saved = (existing or {}).get("config")
    saved = saved if isinstance(saved, dict) else {}
    merged = dict(config)
    for name in WorkflowAdvancedSettings.model_fields:
        if name not in merged and saved.get(name) is not None:
            merged[name] = saved[name]
        if name in merged and merged[name] is None:
            del merged[name]
    return merged


def _workflow_webhook_base_url() -> str:
    return (
        str(settings.public_base_url or settings.portal_url or "").strip().rstrip("/")
    )


def _add_wait_for_webhook_previews(
    config: dict[str, Any], *, company_id: int, direction: str, workflow_key: str
) -> dict[str, Any]:
    normalised = _normalise_workflow_config(config)
    step_list_key = (
        "offboarding_steps"
        if direction == staff_workflow_repo.DIRECTION_OFFBOARDING
        else "steps"
    )
    steps = normalised.get(step_list_key)
    if not isinstance(steps, list):
        return normalised
    base_url = _workflow_webhook_base_url()
    for index, step in enumerate(steps):
        if not isinstance(step, dict):
            continue
        step_config = step.get("config") if isinstance(step.get("config"), dict) else {}
        step_type = (
            str(step.get("type") or step_config.get("type") or "").strip().lower()
        )
        if step_type not in {"wait_external_checkpoint", "wait_for_webhook"}:
            continue
        step_name = str(
            step.get("name") or step.get("_workflow_step_name") or f"step_{index + 1}"
        )
        webhook_public_id, webhook_post_key = (
            staff_onboarding_workflow_service._build_static_workflow_webhook_credentials(
                company_id=company_id,
                direction=direction,
                workflow_key=workflow_key,
                step_name=step_name,
            )
        )
        webhook_path = f"/api/staff/workflow-webhooks/{webhook_public_id}"
        step["webhook_preview"] = {
            "webhook_url": f"{base_url}{webhook_path}" if base_url else webhook_path,
            "post_key": webhook_post_key,
        }
    return normalised


def _normalise_workflow_policy_response(
    policy: dict[str, Any],
    *,
    default_workflow_key: str = staff_workflow_repo.DEFAULT_WORKFLOW_KEY,
) -> dict[str, Any]:
    config = policy.get("config") if isinstance(policy.get("config"), dict) else {}
    company_id = int(policy.get("company_id") or 0)
    direction = str(policy.get("direction") or staff_workflow_repo.DIRECTION_ONBOARDING)
    workflow_key = str(policy.get("workflow_key") or default_workflow_key)
    return {
        "id": policy.get("id"),
        "company_id": company_id,
        "direction": direction,
        "workflow_key": workflow_key,
        "workflow_name": policy.get("workflow_name"),
        "delay_type": str(policy.get("delay_type") or "scheduled"),
        "sort_order": int(policy.get("sort_order") or 0),
        "enabled": bool(policy.get("is_enabled", True)),
        "max_retries": max(0, int(policy.get("max_retries") or 0)),
        "config_json": _add_wait_for_webhook_previews(
            config,
            company_id=company_id,
            direction=direction,
            workflow_key=workflow_key,
        ),
    }


async def _extract_workflow_policy_payload(
    request: Request,
) -> CompanyWorkflowPolicyUpsertSchema:
    if _request_prefers_json(request):
        payload: dict[str, Any] = await request.json()
    else:
        form = await request.form()
        payload = {str(key): form.get(key) for key in form.keys()}
        if "enabled" in payload:
            payload["enabled"] = str(payload.get("enabled")).strip().lower() in {
                "1",
                "true",
                "on",
                "yes",
            }
        elif "is_enabled" in payload:
            payload["enabled"] = str(payload.get("is_enabled")).strip().lower() in {
                "1",
                "true",
                "on",
                "yes",
            }
        elif "enabled_present" in payload or "is_enabled_present" in payload:
            payload["enabled"] = False

    config_obj, config_error = _parse_json_object(
        payload.get("config")
        or payload.get("config_json")
        or payload.get("configJson"),
        field_name="config_json",
    )
    if config_error:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"message": "Invalid workflow config.", "errors": [config_error]},
        )

    steps_list, steps_error = _parse_json_list(
        payload.get("steps")
        or payload.get("step_definitions")
        or payload.get("stepDefinitions"),
        field_name="steps",
    )
    if steps_error:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"message": "Invalid workflow config.", "errors": [steps_error]},
        )
    if steps_list is not None:
        config_obj["steps"] = steps_list

    failure_obj, failure_error = _parse_json_object(
        payload.get("failure_policy") or payload.get("failurePolicy"),
        field_name="failure_policy",
    )
    if failure_error:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"message": "Invalid workflow config.", "errors": [failure_error]},
        )
    if failure_obj:
        config_obj["failure_policy"] = failure_obj

    payload["config"] = _normalise_workflow_config(config_obj)
    name_errors = [
        *workflow_step_name_errors(payload["config"]["steps"]),
        *workflow_step_name_errors(payload["config"]["offboarding_steps"]),
    ]
    if name_errors:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"message": "Invalid workflow config.", "errors": name_errors},
        )
    try:
        return CompanyWorkflowPolicyUpsertSchema.model_validate(payload)
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "message": "Invalid workflow policy fields.",
                "errors": _collect_validation_errors(exc),
            },
        ) from exc


async def staff_onboarding_workflow_page(request: Request):
    (
        user,
        membership,
        company,
        staff_permission,
        _company_id,
        redirect,
    ) = await _load_staff_context(
        request,
        require_admin=True,
        require_all_staff_access=True,
        require_super_admin=True,
    )
    if redirect:
        return redirect

    is_super_admin = bool(user.get("is_super_admin"))
    is_admin = is_super_admin or bool(membership and membership.get("is_admin"))
    extra = {
        "title": "Staff onboarding workflow",
        "is_super_admin": is_super_admin,
        "is_admin": is_admin,
        "staff_permission": staff_permission,
        "company": company,
    }
    return await _render_template(
        "staff/workflows_onboarding.html", request, user, extra=extra
    )


async def staff_onboarding_workflow_policy(request: Request):
    (
        _user,
        _membership,
        _company,
        _staff_permission,
        company_id,
        redirect,
    ) = await _load_staff_context(
        request,
        require_admin=True,
        require_all_staff_access=True,
        require_super_admin=True,
    )
    if redirect:
        return redirect
    if company_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="No active company"
        )
    policy = await staff_workflow_repo.get_company_workflow_policy(
        company_id, direction=staff_workflow_repo.DIRECTION_ONBOARDING
    )
    return JSONResponse(
        {
            "policy": _normalise_workflow_policy_response(policy),
            "form_schema": _WORKFLOW_POLICY_FORM_SCHEMA,
            "step_catalog": _ONBOARDING_STEP_CATALOG,
            "step_form_schema": _WORKFLOW_STEP_FORM_SCHEMA,
        }
    )


async def upsert_staff_onboarding_workflow_policy(request: Request):
    (
        user,
        _membership,
        _company,
        _staff_permission,
        company_id,
        redirect,
    ) = await _load_staff_context(
        request,
        require_admin=True,
        require_all_staff_access=True,
        require_super_admin=True,
    )
    if redirect:
        return redirect
    if company_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="No active company"
        )
    policy_input = await _extract_workflow_policy_payload(request)
    updated = await staff_workflow_repo.upsert_company_workflow_policy(
        company_id=company_id,
        workflow_key=policy_input.workflow_key
        or staff_workflow_repo.DEFAULT_WORKFLOW_KEY,
        is_enabled=bool(policy_input.enabled),
        max_retries=int(policy_input.max_retries),
        config=_config_with_saved_settings(
            policy_input.config,
            await staff_workflow_repo.get_company_workflow_policy_by_key(
                company_id,
                policy_input.workflow_key or staff_workflow_repo.DEFAULT_WORKFLOW_KEY,
                staff_workflow_repo.DIRECTION_ONBOARDING,
            ),
        ),
        direction=staff_workflow_repo.DIRECTION_ONBOARDING,
        delay_type=str(policy_input.delay_type or "scheduled"),
        workflow_name=policy_input.workflow_name,
        sort_order=int(policy_input.sort_order or 0),
    )
    await audit_service.log_action(
        user_id=int(user["id"]) if user.get("id") is not None else None,
        action="staff.workflows.onboarding.policy.upserted",
        entity_type="company",
        entity_id=company_id,
        metadata={"policy": _normalise_workflow_policy_response(updated)},
    )
    return JSONResponse(
        {"success": True, "policy": _normalise_workflow_policy_response(updated)}
    )


async def staff_offboarding_workflow_page(request: Request):
    (
        user,
        membership,
        company,
        staff_permission,
        _company_id,
        redirect,
    ) = await _load_staff_context(
        request,
        require_admin=True,
        require_all_staff_access=True,
        require_super_admin=True,
    )
    if redirect:
        return redirect

    is_super_admin = bool(user.get("is_super_admin"))
    is_admin = is_super_admin or bool(membership and membership.get("is_admin"))
    extra = {
        "title": "Staff offboarding workflow",
        "is_super_admin": is_super_admin,
        "is_admin": is_admin,
        "staff_permission": staff_permission,
        "company": company,
    }
    return await _render_template(
        "staff/workflows_offboarding.html", request, user, extra=extra
    )


async def staff_offboarding_workflow_policy(request: Request):
    (
        _user,
        _membership,
        _company,
        _staff_permission,
        company_id,
        redirect,
    ) = await _load_staff_context(
        request,
        require_admin=True,
        require_all_staff_access=True,
        require_super_admin=True,
    )
    if redirect:
        return redirect
    if company_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="No active company"
        )
    policy = await staff_workflow_repo.get_company_workflow_policy(
        company_id,
        default_workflow_key=staff_workflow_repo.DEFAULT_OFFBOARDING_WORKFLOW_KEY,
        direction=staff_workflow_repo.DIRECTION_OFFBOARDING,
    )
    return JSONResponse(
        {
            "policy": _normalise_workflow_policy_response(
                policy,
                default_workflow_key=staff_workflow_repo.DEFAULT_OFFBOARDING_WORKFLOW_KEY,
            ),
            "form_schema": _WORKFLOW_POLICY_FORM_SCHEMA,
            "step_catalog": _OFFBOARDING_STEP_CATALOG,
            "step_form_schema": _WORKFLOW_STEP_FORM_SCHEMA,
        }
    )


async def upsert_staff_offboarding_workflow_policy(request: Request):
    (
        user,
        _membership,
        _company,
        _staff_permission,
        company_id,
        redirect,
    ) = await _load_staff_context(
        request,
        require_admin=True,
        require_all_staff_access=True,
        require_super_admin=True,
    )
    if redirect:
        return redirect
    if company_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="No active company"
        )
    policy_input = await _extract_workflow_policy_payload(request)
    updated = await staff_workflow_repo.upsert_company_workflow_policy(
        company_id=company_id,
        workflow_key=policy_input.workflow_key or "",
        is_enabled=bool(policy_input.enabled),
        max_retries=int(policy_input.max_retries),
        config=_config_with_saved_settings(
            policy_input.config,
            await staff_workflow_repo.get_company_workflow_policy_by_key(
                company_id,
                policy_input.workflow_key or "",
                staff_workflow_repo.DIRECTION_OFFBOARDING,
            ),
        ),
        default_workflow_key=staff_workflow_repo.DEFAULT_OFFBOARDING_WORKFLOW_KEY,
        direction=staff_workflow_repo.DIRECTION_OFFBOARDING,
        delay_type=str(policy_input.delay_type or "scheduled"),
        workflow_name=policy_input.workflow_name,
        sort_order=int(policy_input.sort_order or 0),
    )
    await audit_service.log_action(
        user_id=int(user["id"]) if user.get("id") is not None else None,
        action="staff.workflows.offboarding.policy.upserted",
        entity_type="company",
        entity_id=company_id,
        metadata={
            "policy": _normalise_workflow_policy_response(
                updated,
                default_workflow_key=staff_workflow_repo.DEFAULT_OFFBOARDING_WORKFLOW_KEY,
            )
        },
    )
    return JSONResponse(
        {
            "success": True,
            "policy": _normalise_workflow_policy_response(
                updated,
                default_workflow_key=staff_workflow_repo.DEFAULT_OFFBOARDING_WORKFLOW_KEY,
            ),
        }
    )


async def list_staff_workflow_policies(direction: str, request: Request):
    (
        _user,
        _membership,
        company,
        _staff_permission,
        company_id,
        redirect,
    ) = await _load_staff_context(
        request,
        require_admin=True,
        require_all_staff_access=True,
        require_super_admin=True,
    )
    if redirect:
        return redirect
    if company_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="No active company"
        )
    direction = direction.strip().lower()
    if direction not in (
        staff_workflow_repo.DIRECTION_ONBOARDING,
        staff_workflow_repo.DIRECTION_OFFBOARDING,
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="direction must be 'onboarding' or 'offboarding'",
        )
    default_key = (
        staff_workflow_repo.DEFAULT_OFFBOARDING_WORKFLOW_KEY
        if direction == staff_workflow_repo.DIRECTION_OFFBOARDING
        else staff_workflow_repo.DEFAULT_WORKFLOW_KEY
    )
    policies = await staff_workflow_repo.list_company_workflow_policies(
        company_id, direction=direction
    )
    variables = await _build_workflow_variable_catalog(
        company_id, direction=direction, company=company
    )
    designer_extras = _designer_payload_extras(direction)
    await _add_rmm_script_step_choices(designer_extras["step_form_schema"], company_id)
    return JSONResponse(
        {
            "policies": [
                _normalise_workflow_policy_response(p, default_workflow_key=default_key)
                for p in policies
            ],
            **designer_extras,
            "variables": variables,
            "company_id": int(company_id),
            "companies": await _workflow_copy_target_companies(company_id),
        }
    )


async def create_staff_workflow_policy(direction: str, request: Request):
    (
        user,
        _membership,
        _company,
        _staff_permission,
        company_id,
        redirect,
    ) = await _load_staff_context(
        request,
        require_admin=True,
        require_all_staff_access=True,
        require_super_admin=True,
    )
    if redirect:
        return redirect
    if company_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="No active company"
        )
    direction = direction.strip().lower()
    if direction not in (
        staff_workflow_repo.DIRECTION_ONBOARDING,
        staff_workflow_repo.DIRECTION_OFFBOARDING,
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="direction must be 'onboarding' or 'offboarding'",
        )
    default_key = (
        staff_workflow_repo.DEFAULT_OFFBOARDING_WORKFLOW_KEY
        if direction == staff_workflow_repo.DIRECTION_OFFBOARDING
        else staff_workflow_repo.DEFAULT_WORKFLOW_KEY
    )
    policy_input = await _extract_workflow_policy_payload(request)
    updated = await staff_workflow_repo.upsert_company_workflow_policy(
        company_id=company_id,
        workflow_key=policy_input.workflow_key or default_key,
        is_enabled=bool(policy_input.enabled),
        max_retries=int(policy_input.max_retries),
        config=_config_with_saved_settings(
            policy_input.config,
            await staff_workflow_repo.get_company_workflow_policy_by_key(
                company_id, policy_input.workflow_key or default_key, direction
            ),
        ),
        default_workflow_key=default_key,
        direction=direction,
        delay_type=str(policy_input.delay_type or "scheduled"),
        workflow_name=policy_input.workflow_name,
        sort_order=int(policy_input.sort_order or 0),
    )
    await audit_service.log_action(
        user_id=int(user["id"]) if user.get("id") is not None else None,
        action=f"staff.workflows.{direction}.policy.created",
        entity_type="company",
        entity_id=company_id,
        metadata={
            "policy": _normalise_workflow_policy_response(
                updated, default_workflow_key=default_key
            )
        },
    )
    return JSONResponse(
        {
            "success": True,
            "policy": _normalise_workflow_policy_response(
                updated, default_workflow_key=default_key
            ),
        }
    )


async def update_staff_workflow_policy(
    direction: str, policy_id: int, request: Request
):
    (
        user,
        _membership,
        _company,
        _staff_permission,
        company_id,
        redirect,
    ) = await _load_staff_context(
        request,
        require_admin=True,
        require_all_staff_access=True,
        require_super_admin=True,
    )
    if redirect:
        return redirect
    if company_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="No active company"
        )
    direction = direction.strip().lower()
    if direction not in (
        staff_workflow_repo.DIRECTION_ONBOARDING,
        staff_workflow_repo.DIRECTION_OFFBOARDING,
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="direction must be 'onboarding' or 'offboarding'",
        )
    existing = await staff_workflow_repo.get_company_workflow_policy_by_id(
        policy_id, company_id
    )
    if not existing:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Workflow policy not found"
        )
    default_key = (
        staff_workflow_repo.DEFAULT_OFFBOARDING_WORKFLOW_KEY
        if direction == staff_workflow_repo.DIRECTION_OFFBOARDING
        else staff_workflow_repo.DEFAULT_WORKFLOW_KEY
    )
    policy_input = await _extract_workflow_policy_payload(request)
    updated = await staff_workflow_repo.upsert_company_workflow_policy(
        company_id=company_id,
        workflow_key=policy_input.workflow_key
        or str(existing.get("workflow_key") or default_key),
        is_enabled=bool(policy_input.enabled),
        max_retries=int(policy_input.max_retries),
        config=_config_with_saved_settings(policy_input.config, existing),
        default_workflow_key=default_key,
        direction=direction,
        delay_type=str(policy_input.delay_type or "scheduled"),
        workflow_name=policy_input.workflow_name,
        sort_order=int(policy_input.sort_order or 0),
    )
    await audit_service.log_action(
        user_id=int(user["id"]) if user.get("id") is not None else None,
        action=f"staff.workflows.{direction}.policy.updated",
        entity_type="company",
        entity_id=company_id,
        metadata={
            "policy_id": policy_id,
            "policy": _normalise_workflow_policy_response(
                updated, default_workflow_key=default_key
            ),
        },
    )
    return JSONResponse(
        {
            "success": True,
            "policy": _normalise_workflow_policy_response(
                updated, default_workflow_key=default_key
            ),
        }
    )


async def _workflow_copy_target_companies(
    current_company_id: int,
) -> list[dict[str, Any]]:
    """Active companies a workflow can be copied into, current company first."""
    try:
        companies = await company_repo.list_companies()
    except Exception as exc:  # pragma: no cover - defensive
        log_error("Failed to list companies for workflow copy", error=str(exc))
        return []
    options: list[dict[str, Any]] = []
    for company in companies:
        company_id = company.get("id")
        if company_id is None:
            continue
        options.append(
            {
                "id": int(company_id),
                "name": str(company.get("name") or f"Company {company_id}"),
                "is_current": int(company_id) == int(current_company_id),
            }
        )
    options.sort(key=lambda item: (not item["is_current"], item["name"].lower()))
    return options


async def copy_staff_workflow_policy_to_company(
    direction: str, policy_id: int, request: Request
):
    """Copy a saved workflow from the active company into another company."""
    (
        user,
        _membership,
        _company,
        _staff_permission,
        company_id,
        redirect,
    ) = await _load_staff_context(
        request,
        require_admin=True,
        require_all_staff_access=True,
        require_super_admin=True,
    )
    if redirect:
        return redirect
    if company_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="No active company"
        )
    direction = direction.strip().lower()
    if direction not in (
        staff_workflow_repo.DIRECTION_ONBOARDING,
        staff_workflow_repo.DIRECTION_OFFBOARDING,
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="direction must be 'onboarding' or 'offboarding'",
        )
    source = await staff_workflow_repo.get_company_workflow_policy_by_id(
        policy_id, company_id
    )
    if not source or str(source.get("direction") or "") != direction:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Workflow policy not found"
        )

    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"message": "Send the copy settings as JSON."},
        ) from exc
    if not isinstance(payload, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"message": "Send the copy settings as JSON."},
        )
    payload.pop("config", None)
    payload.pop("config_json", None)
    payload.pop("configJson", None)
    try:
        copy_input = CompanyWorkflowPolicyCopySchema.model_validate(payload)
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "message": "Invalid workflow copy settings.",
                "errors": _collect_validation_errors(exc),
            },
        ) from exc

    target_company_id = int(copy_input.target_company_id)
    if target_company_id == int(company_id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "message": "Choose a different company. Use Duplicate to copy within this company."
            },
        )
    target_company = await company_repo.get_company_by_id(target_company_id)
    if not target_company or target_company.get("archived"):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"message": "The company to copy to was not found."},
        )
    target_name = str(target_company.get("name") or f"Company {target_company_id}")
    workflow_key = str(copy_input.workflow_key or "")
    clash = await staff_workflow_repo.get_company_workflow_policy_by_key(
        target_company_id, workflow_key, direction
    )
    if clash:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "message": f"{target_name} already has a {direction} workflow with the key "
                f"\u201c{workflow_key}\u201d. Choose a different key."
            },
        )

    default_key = (
        staff_workflow_repo.DEFAULT_OFFBOARDING_WORKFLOW_KEY
        if direction == staff_workflow_repo.DIRECTION_OFFBOARDING
        else staff_workflow_repo.DEFAULT_WORKFLOW_KEY
    )
    source_config = source.get("config") if isinstance(source.get("config"), dict) else {}
    config = _config_with_saved_settings(
        _normalise_workflow_config(json.loads(json.dumps(source_config))), None
    )
    for setting in COMPANY_SPECIFIC_WORKFLOW_SETTINGS:
        config.pop(setting, None)
    existing_target = await staff_workflow_repo.list_company_workflow_policies(
        target_company_id, direction=direction
    )
    next_sort_order = (
        max((int(item.get("sort_order") or 0) for item in existing_target), default=-1)
        + 1
    )
    created = await staff_workflow_repo.upsert_company_workflow_policy(
        company_id=target_company_id,
        workflow_key=workflow_key,
        is_enabled=bool(copy_input.enabled),
        max_retries=int(copy_input.max_retries),
        config=config,
        default_workflow_key=default_key,
        direction=direction,
        delay_type=str(copy_input.delay_type or "scheduled"),
        workflow_name=copy_input.workflow_name,
        sort_order=next_sort_order,
    )
    copied = _normalise_workflow_policy_response(created, default_workflow_key=default_key)
    actor_id = int(user["id"]) if user.get("id") is not None else None
    audit_metadata = {
        "source_company_id": int(company_id),
        "source_policy_id": policy_id,
        "source_workflow_key": source.get("workflow_key"),
        "target_company_id": target_company_id,
        "target_policy_id": copied.get("id"),
        "target_workflow_key": copied.get("workflow_key"),
    }
    await audit_service.log_action(
        user_id=actor_id,
        action=f"staff.workflows.{direction}.policy.copied_out",
        entity_type="company",
        entity_id=int(company_id),
        metadata=audit_metadata,
    )
    await audit_service.log_action(
        user_id=actor_id,
        action=f"staff.workflows.{direction}.policy.copied_in",
        entity_type="company",
        entity_id=target_company_id,
        metadata=audit_metadata,
    )
    return JSONResponse(
        {
            "success": True,
            "policy": copied,
            "company": {"id": target_company_id, "name": target_name},
        },
        status_code=status.HTTP_201_CREATED,
    )


async def delete_staff_workflow_policy(
    direction: str, policy_id: int, request: Request
):
    (
        user,
        _membership,
        _company,
        _staff_permission,
        company_id,
        redirect,
    ) = await _load_staff_context(
        request,
        require_admin=True,
        require_all_staff_access=True,
        require_super_admin=True,
    )
    if redirect:
        return redirect
    if company_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="No active company"
        )
    direction = direction.strip().lower()
    if direction not in (
        staff_workflow_repo.DIRECTION_ONBOARDING,
        staff_workflow_repo.DIRECTION_OFFBOARDING,
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="direction must be 'onboarding' or 'offboarding'",
        )
    deleted = await staff_workflow_repo.delete_company_workflow_policy(
        policy_id, company_id
    )
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Workflow policy not found"
        )
    await audit_service.log_action(
        user_id=int(user["id"]) if user.get("id") is not None else None,
        action=f"staff.workflows.{direction}.policy.deleted",
        entity_type="company",
        entity_id=company_id,
        metadata={"policy_id": policy_id},
    )
    return JSONResponse({"success": True})


_HISTORY_REDACTED = "***redacted***"


def _is_secret_name_list(key: str, value: Any) -> bool:
    """``secret_vars`` in a context log lists variable names, not values."""

    return key == "secret_vars" and isinstance(value, list) and all(
        isinstance(item, str) for item in value
    )


def _history_redact(payload: Any) -> Any:
    """Hide secret-named keys in stored step payloads before display.

    New logs are redacted when written; this also covers older rows.
    """

    if isinstance(payload, dict):
        return {
            key: (
                _HISTORY_REDACTED
                if staff_onboarding_workflow_service._is_secret_var(str(key))
                and value not in (None, "")
                and not _is_secret_name_list(str(key), value)
                else _history_redact(value)
            )
            for key, value in payload.items()
        }
    if isinstance(payload, list):
        return [_history_redact(item) for item in payload]
    return payload


def _history_variable(
    name: str, value: Any, *, step: str, source: str, secret: bool
) -> dict[str, Any]:
    hidden = (
        secret
        or value == _HISTORY_REDACTED
        or staff_onboarding_workflow_service._is_secret_var(name)
    )
    return {
        "name": name,
        "value": None if hidden else value,
        "secret": hidden,
        "step": step,
        "source": source,
    }


def _workflow_history_variables(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """List the variables an execution produced, for reuse in later workflows.

    Values from Pause For Webhook callbacks come from the step's response
    ``values``; other steps record theirs in a ``<step>:context`` log.  Secret
    values are never included, only their names.
    """

    found: dict[str, dict[str, Any]] = {}
    for step in steps:
        if step.get("status") != "success":
            continue
        name = str(step.get("stepName") or "")
        response = step.get("responsePayload")
        if not isinstance(response, dict):
            continue
        if "webhook_public_id" in response and isinstance(response.get("values"), dict):
            for var_name, value in response["values"].items():
                found[str(var_name)] = _history_variable(
                    str(var_name), value, step=name, source="webhook", secret=False
                )
            continue
        patch = response.get("context_patch")
        if not name.endswith(":context") or not isinstance(patch, dict):
            continue
        source_step = name[: -len(":context")]
        secret_names = patch.get("secret_vars")
        # Older logs stored this list redacted as a plain string.
        for var_name in secret_names if isinstance(secret_names, list) else []:
            found[str(var_name)] = _history_variable(
                str(var_name), None, step=source_step, source="step", secret=True
            )
        variables = patch.get("vars")
        if isinstance(variables, dict):
            for var_name, value in variables.items():
                if str(var_name) in found and found[str(var_name)]["secret"]:
                    continue
                found[str(var_name)] = _history_variable(
                    str(var_name), value, step=source_step, source="step", secret=False
                )
    return list(found.values())


async def staff_workflow_history_page(request: Request):
    (
        user,
        membership,
        company,
        staff_permission,
        _company_id,
        redirect,
    ) = await _load_staff_context(
        request,
        require_admin=True,
        require_all_staff_access=True,
        require_super_admin=True,
    )
    if redirect:
        return redirect

    is_super_admin = bool(user.get("is_super_admin"))
    if not is_super_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Super admin access required"
        )

    extra = {
        "title": "Workflow execution history",
        "is_super_admin": is_super_admin,
        "is_admin": True,
        "staff_permission": staff_permission,
        "company": company,
    }
    return await _render_template(
        "staff/workflow_history.html", request, user, extra=extra
    )


async def staff_workflow_history_recent(request: Request):
    (
        user,
        _membership,
        _company,
        _staff_permission,
        company_id,
        redirect,
    ) = await _load_staff_context(
        request,
        require_admin=True,
        require_all_staff_access=True,
        require_super_admin=True,
    )
    if redirect:
        return redirect
    if not bool(user.get("is_super_admin")):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Super admin access required"
        )
    if company_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="No active company"
        )

    direction_param = (
        str(request.query_params.get("direction") or "").strip().lower() or None
    )
    limit_param = min(max(1, int(request.query_params.get("limit") or "100")), 500)
    executions = await staff_workflow_repo.list_recent_executions_for_company(
        company_id, limit=limit_param, direction=direction_param
    )
    execution_ids = [int(ex["id"]) for ex in executions if ex.get("id")]

    # Fetch staff names for all staff IDs referenced
    staff_ids = list({int(ex["staff_id"]) for ex in executions if ex.get("staff_id")})
    staff_map: dict[int, dict] = {}
    if staff_ids:
        for sid in staff_ids:
            member = await staff_repo.get_staff_by_id(sid)
            if member:
                staff_map[sid] = member

    step_logs_map = await staff_workflow_repo.list_step_logs_for_execution_ids(
        execution_ids
    )
    workflow_names: dict[tuple[str, str], str] = {}
    for policy_direction in (
        staff_workflow_repo.DIRECTION_ONBOARDING,
        staff_workflow_repo.DIRECTION_OFFBOARDING,
    ):
        for policy in await staff_workflow_repo.list_company_workflow_policies(
            company_id, direction=policy_direction
        ):
            key = str(policy.get("workflow_key") or "")
            name = str(policy.get("workflow_name") or "").strip()
            if key and name:
                workflow_names[(policy_direction, key)] = name

    def _serialise_dt(val: Any) -> str | None:
        if isinstance(val, datetime):
            return val.isoformat()
        return str(val) if val else None

    items = []
    for ex in executions:
        ex_id = int(ex["id"])
        sid = int(ex.get("staff_id") or 0)
        member = staff_map.get(sid, {})
        raw_logs = step_logs_map.get(ex_id, [])
        steps = []
        for log in raw_logs:
            req_p = log.get("request_payload")
            res_p = log.get("response_payload")
            if isinstance(req_p, str):
                try:
                    req_p = json.loads(req_p)
                except Exception:
                    req_p = {}
            if isinstance(res_p, str):
                try:
                    res_p = json.loads(res_p)
                except Exception:
                    res_p = {}
            steps.append(
                {
                    "id": int(log.get("id") or 0),
                    "stepName": str(log.get("step_name") or ""),
                    "status": str(log.get("status") or ""),
                    "attempt": int(log.get("attempt") or 1),
                    "requestPayload": _history_redact(req_p or {}),
                    "responsePayload": _history_redact(res_p or {}),
                    "errorMessage": log.get("error_message"),
                    "startedAt": _serialise_dt(log.get("started_at")),
                    "completedAt": _serialise_dt(log.get("completed_at")),
                }
            )
        items.append(
            {
                "executionId": ex_id,
                "staffId": sid,
                "staffName": f"{member.get('first_name', '')} {member.get('last_name', '')}".strip()
                or f"Staff #{sid}",
                "direction": str(ex.get("direction") or "onboarding"),
                "state": str(ex.get("state") or ""),
                "workflowKey": str(ex.get("workflow_key") or ""),
                "workflowName": workflow_names.get(
                    (
                        str(ex.get("direction") or "onboarding"),
                        str(ex.get("workflow_key") or ""),
                    ),
                    "",
                ),
                "currentStep": ex.get("current_step"),
                "retriesUsed": int(ex.get("retries_used") or 0),
                "lastError": ex.get("last_error"),
                "helpdeskTicketId": ex.get("helpdesk_ticket_id"),
                "requestedAt": _serialise_dt(ex.get("requested_at")),
                "startedAt": _serialise_dt(ex.get("started_at")),
                "completedAt": _serialise_dt(ex.get("completed_at")),
                "steps": steps,
                "variables": _workflow_history_variables(steps),
            }
        )
    return JSONResponse({"executions": items, "total": len(items)})


async def retry_workflow_execution(execution_id: int, request: Request):
    (
        user,
        _membership,
        _company,
        _staff_permission,
        _company_id,
        redirect,
    ) = await _load_staff_context(
        request,
        require_admin=True,
        require_all_staff_access=True,
        require_super_admin=True,
    )
    if redirect:
        return redirect
    if not bool(user.get("is_super_admin")):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Super admin access required"
        )

    try:
        result = (
            await staff_onboarding_workflow_service.retry_failed_workflow_execution(
                execution_id=execution_id,
                initiated_by_user_id=int(user["id"]),
            )
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc
    return JSONResponse(result)


async def resume_workflow_execution(execution_id: int, request: Request):
    (
        user,
        _membership,
        _company,
        _staff_permission,
        _company_id,
        redirect,
    ) = await _load_staff_context(
        request,
        require_admin=True,
        require_all_staff_access=True,
        require_super_admin=True,
    )
    if redirect:
        return redirect
    if not bool(user.get("is_super_admin")):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Super admin access required"
        )

    try:
        result = (
            await staff_onboarding_workflow_service.resume_paused_workflow_execution(
                execution_id=execution_id,
                initiated_by_user_id=int(user["id"]),
            )
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc
    return JSONResponse(result)


def _form_flag(value: Any) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "on", "yes"}


async def _create_staff_without_onboarding(
    *,
    company_id: int,
    acting_user_id: int | None,
    first_name: str,
    last_name: str,
    email: str | None,
    mobile_phone: str | None,
    date_onboarded: datetime | None,
    department: str | None,
    custom_values: dict[str, Any],
) -> dict[str, Any]:
    """Add an existing staff member directly, bypassing approval and onboarding.

    Technicians use this when recording people who already work at the company,
    so no onboarding request, approval notification or workflow run is created.
    """
    if email:
        for candidate in await staff_repo.list_staff_by_email(email.lower()):
            if int(candidate.get("company_id") or 0) == int(company_id):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="A staff member with this email address already exists",
                )
    now = datetime.now(tz=timezone.utc)
    created = await staff_repo.create_staff(
        company_id=company_id,
        first_name=first_name,
        last_name=last_name,
        email=email or "",
        mobile_phone=mobile_phone,
        date_onboarded=date_onboarded,
        department=department,
        enabled=True,
        onboarding_status=staff_onboarding_workflow_service.STATE_COMPLETED,
        onboarding_complete=True,
        onboarding_completed_at=now,
        approval_status="approved",
        approved_by_user_id=acting_user_id,
        approved_at=now,
    )
    staff_id = int(created["id"])
    if custom_values:
        await staff_custom_fields_repo.set_staff_field_values_by_name(
            company_id=company_id,
            staff_id=staff_id,
            values=custom_values,
        )
    await audit_service.log_action(
        user_id=acting_user_id,
        action="staff.created_without_onboarding",
        entity_type="staff",
        entity_id=staff_id,
        metadata={"company_id": company_id, "onboarding_workflow_skipped": True},
    )
    return created


async def _resolve_on_behalf_of_staff(
    raw_value: Any, user: Mapping[str, Any], request: Request, company_id: int
) -> dict[str, Any] | None:
    """Validate the staff member a technician is submitting a request on behalf of."""
    value = str(raw_value or "").strip()
    if not value:
        return None
    if not await main_module._has_admin_technician_access(user, request):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only technicians can submit requests on behalf of another staff member",
        )
    try:
        staff_id = int(value)
    except ValueError:
        staff_id = 0
    member = await staff_repo.get_staff_by_id(staff_id) if staff_id > 0 else None
    if (
        not member
        or member.get("company_id") != company_id
        or not member.get("enabled")
        or member.get("is_ex_staff")
        or not str(member.get("email") or "").strip()
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Select an active staff member with an email address as the requester",
        )
    return member


async def _resolve_offboarding_ticket(
    raw_value: Any, user: Mapping[str, Any], request: Request, company_id: int
) -> dict[str, Any] | None:
    """Validate the existing ticket an offboarding request should report to.

    Technicians may name a ticket (by ticket number or ID) from the customer's
    original request; the offboarding workflow then posts its results there.
    """
    value = str(raw_value or "").strip().lstrip("#")
    if not value:
        return None
    if not await main_module._has_admin_technician_access(user, request):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only technicians can link an offboarding request to a ticket",
        )
    ticket = await tickets_repo.get_ticket_by_number_or_id(value)
    if not ticket or int(ticket.get("company_id") or 0) != int(company_id or 0):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Ticket {value} was not found for this company",
        )
    return dict(ticket)


async def _on_behalf_of_requester_details(
    member: Mapping[str, Any],
) -> tuple[int | None, str | None, str | None]:
    """Return (user id, name, email) for a staff member requesting via a technician.

    The user id links the request to the staff member's portal login when they have
    one; otherwise workflows fall back to the stored requester email.
    """
    email = str(member.get("email") or "").strip() or None
    name = (
        " ".join(
            part
            for part in (
                str(member.get("first_name") or "").strip(),
                str(member.get("last_name") or "").strip(),
            )
            if part
        )
        or email
    )
    portal_user = await user_repo.get_user_by_email(email) if email else None
    user_id = (
        int(portal_user["id"])
        if portal_user and portal_user.get("id") is not None
        else None
    )
    return user_id, name, email


async def create_staff_member(request: Request):
    (
        user,
        membership,
        company,
        staff_permission,
        company_id,
        redirect,
    ) = await _load_staff_context(request, require_admin=True)
    if redirect:
        return redirect
    if company_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="No active company"
        )
    is_super_admin = bool(user.get("is_super_admin"))

    form = await request.form()
    field_config = await staff_field_config_service.load_effective_company_staff_fields(
        company_id
    )
    submitted = {str(key): form.get(key) for key in form.keys()}
    values, validation_errors = staff_field_config_service.validate_staff_form_values(
        submitted, field_config
    )
    if validation_errors:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="; ".join(validation_errors),
        )

    first_name = str(values.get("first_name") or "").strip()
    last_name = str(values.get("last_name") or "").strip()
    email = str(values.get("email") or "").strip() or None
    if not first_name or not last_name:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="First name and last name are required",
        )

    mobile_phone = str(values.get("mobile_phone") or "").strip() or None
    raw_date_onboarded = str(submitted.get("date_onboarded") or "").strip()
    submitted_timezone = (
        str(
            submitted.get("browser_timezone")
            or submitted.get("onboarding_timezone")
            or submitted.get("date_onboarded_timezone")
            or ""
        ).strip()
        or None
    )
    date_onboarded = _parse_local_datetime_to_utc(
        raw_date_onboarded,
        timezone_name=submitted_timezone,
        assume_midnight=True,
    )
    department = str(values.get("department") or "").strip() or None
    if not is_super_admin and staff_permission == 1:
        user_department = await _get_current_user_staff_department(user, company_id)
        if not _departments_match(user_department, department):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Department staff access can only request staff for your department",
            )

    requester_job_title = await _get_current_user_staff_job_title(user, company_id)
    custom_definitions = await staff_custom_fields_repo.list_field_definitions(
        company_id,
        requester_email=str(user.get("email") or "").strip(),
        requester_job_title=requester_job_title,
        include_restricted=False,
    )
    custom_values: dict[str, Any] = {}
    for definition in custom_definitions:
        key = str(definition.get("name") or "").strip()
        if not key:
            continue
        field_type = str(definition.get("field_type") or "text")
        raw_value = form.get(key)
        if field_type == "checkbox":
            custom_values[key] = str(raw_value or "").lower() in {
                "1",
                "true",
                "on",
                "yes",
            }
        elif field_type == "multiselect":
            raw_values = form.getlist(key)
            custom_values[key] = (
                ",".join(v for v in (str(v).strip() for v in raw_values) if v) or None
            )
        else:
            custom_values[key] = str(raw_value or "").strip() or None

    submitter_id = int(user["id"]) if user.get("id") is not None else None
    if _form_flag(submitted.get("skip_onboarding_workflow")):
        if not await main_module._has_admin_technician_access(user, request):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only technicians can add staff without running the onboarding workflow",
            )
        await _create_staff_without_onboarding(
            company_id=company_id,
            acting_user_id=submitter_id,
            first_name=first_name,
            last_name=last_name,
            email=email,
            mobile_phone=mobile_phone,
            date_onboarded=date_onboarded,
            department=department,
            custom_values=custom_values,
        )
        return RedirectResponse(url="/staff", status_code=status.HTTP_303_SEE_OTHER)

    requester_id = submitter_id
    requested_by_name, requested_by_email = (
        staff_onboarding_workflow_service.requested_by_details(user)
    )
    on_behalf_of = await _resolve_on_behalf_of_staff(
        submitted.get("requested_on_behalf_of_staff_id"), user, request, company_id
    )
    if on_behalf_of is not None:
        (
            requester_id,
            requested_by_name,
            requested_by_email,
        ) = await _on_behalf_of_requester_details(on_behalf_of)

    created = await staff_requests_repo.create_request(
        company_id=company_id,
        first_name=first_name,
        last_name=last_name,
        email=email,
        mobile_phone=mobile_phone,
        date_onboarded=date_onboarded,
        department=department,
        job_title=None,
        request_notes=None,
        custom_fields=custom_values or None,
        requested_by_user_id=requester_id,
        requested_by_name=requested_by_name,
        requested_by_email=requested_by_email,
        requested_at=datetime.now(tz=timezone.utc),
    )

    approver_user_ids = (
        await staff_onboarding_workflow_service.notify_staff_approval_requested(
            company_id=company_id,
            staff={
                "id": created["id"],
                "company_id": company_id,
                "first_name": first_name,
                "last_name": last_name,
                "email": email,
                "onboarding_status": "awaiting_approval",
                "approval_status": "pending",
            },
            requester_user_id=requester_id,
            requester_name=requested_by_name,
        )
    )
    await audit_service.log_action(
        user_id=submitter_id,
        action="staff.onboarding.requested",
        entity_type="staff_request",
        entity_id=int(created["id"]),
        metadata={
            "company_id": company_id,
            "approval_status": "pending",
            "approver_user_ids": approver_user_ids,
            "requested_on_behalf_of_staff_id": (
                int(on_behalf_of["id"]) if on_behalf_of else None
            ),
            "requested_by_user_id": requester_id,
            "onboarding_input": {
                "date_onboarded_local": raw_date_onboarded or None,
                "timezone": submitted_timezone,
            },
        },
    )

    return RedirectResponse(url="/staff", status_code=status.HTTP_303_SEE_OTHER)


async def update_staff_member(staff_id: int, request: Request):
    (
        user,
        membership,
        company,
        staff_permission,
        company_id,
        redirect,
    ) = await _load_staff_context(request, require_admin=True)
    if redirect:
        return redirect

    existing = await staff_repo.get_staff_by_id(staff_id)
    if not existing:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Staff not found"
        )

    is_super_admin = bool(user.get("is_super_admin"))
    if not is_super_admin and existing.get("company_id") != company_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Access denied"
        )
    if not is_super_admin and staff_permission == 1:
        user_department = await _get_current_user_staff_department(
            user, int(company_id or 0)
        )
        if not _departments_match(
            user_department, str(existing.get("department") or "").strip() or None
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail="Access denied"
            )

    payload = await request.json()
    if not isinstance(payload, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid request payload"
        )

    def get_value(*keys: str) -> Any:
        for key in keys:
            if key in payload:
                return payload[key]
        return None

    existing["phone_numbers"] = staff_phone_numbers_repo.with_primary(
        await staff_phone_numbers_repo.list_for_staff(staff_id),
        existing.get("mobile_phone"),
    )
    requested_phone_numbers = staff_phone_numbers_repo.normalise_entries(
        get_value("phoneNumbers", "phone_numbers")
    )
    if requested_phone_numbers is not None:
        requested_phone_numbers = staff_phone_numbers_repo.resolve_primary(
            requested_phone_numbers,
            get_value("mobilePhone", "mobile_phone")
            if "mobilePhone" in payload or "mobile_phone" in payload
            else existing.get("mobile_phone"),
        )

    if not is_super_admin:
        blocked_fields = _changed_workflow_lifecycle_fields(existing, payload)
        if blocked_fields:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "Workflow & lifecycle fields cannot be changed from staff edit requests: "
                    + ", ".join(blocked_fields)
                ),
            )
        ticket = await _create_staff_edit_request_ticket(
            existing=existing,
            payload=payload,
            user=user,
            company=company,
        )
        await audit_service.log_action(
            user_id=int(user["id"]) if user.get("id") is not None else None,
            action=(
                "staff.change_request.ticket_created"
                if ticket
                else "staff.change_request.no_changes"
            ),
            entity_type="staff",
            entity_id=staff_id,
            metadata={
                "company_id": int(existing.get("company_id") or company_id or 0),
                "ticket_id": ticket.get("id") if isinstance(ticket, Mapping) else None,
            },
        )
        return JSONResponse(
            {
                "success": True,
                "ticket": ticket,
                "message": (
                    "A ticket has been created for a technician to review the requested staff changes."
                    if ticket
                    else "No staff changes were requested."
                ),
            }
        )

    first_name = (
        get_value("firstName", "first_name") or existing.get("first_name") or ""
    ).strip()
    last_name = (
        get_value("lastName", "last_name") or existing.get("last_name") or ""
    ).strip()
    email = (get_value("email") or existing.get("email") or "").strip()
    if requested_phone_numbers is not None:
        # The phone number list is authoritative; its primary number is
        # mirrored into mobile_phone, and an empty list clears it.
        mobile_phone = staff_phone_numbers_repo.primary_phone(requested_phone_numbers)
    else:
        mobile_phone = (
            get_value("mobilePhone", "mobile_phone")
            or existing.get("mobile_phone")
            or ""
        ).strip() or None
    date_onboarded = _parse_input_datetime(
        get_value("dateOnboarded", "date_onboarded"), assume_midnight=True
    ) or _parse_input_datetime(existing.get("date_onboarded"))
    if existing.get("date_onboarded") and not get_value(
        "dateOnboarded", "date_onboarded"
    ):
        date_onboarded = _parse_input_datetime(existing.get("date_onboarded"))
    enabled = bool(
        get_value("enabled")
        if get_value("enabled") is not None
        else existing.get("enabled", True)
    )
    street = get_value("street") or existing.get("street")
    city = get_value("city") or existing.get("city")
    state_val = get_value("state") or existing.get("state")
    postcode = get_value("postcode") or existing.get("postcode")
    country = get_value("country") or existing.get("country")
    department = get_value("department") or existing.get("department")
    job_title = get_value("jobTitle", "job_title") or existing.get("job_title")
    org_company = get_value("company", "org_company") or existing.get("org_company")
    manager_name = get_value("managerName", "manager_name") or existing.get(
        "manager_name"
    )
    account_action = get_value("accountAction", "account_action") or existing.get(
        "account_action"
    )

    date_offboarded = _parse_input_datetime(
        get_value("dateOffboarded", "date_offboarded")
    )
    if date_offboarded is None and existing.get("date_offboarded"):
        date_offboarded = _parse_input_datetime(existing.get("date_offboarded"))

    updated = await staff_repo.update_staff(
        staff_id,
        company_id=existing.get("company_id") or company_id,
        first_name=first_name,
        last_name=last_name,
        email=email,
        mobile_phone=mobile_phone,
        date_onboarded=date_onboarded,
        date_offboarded=date_offboarded,
        enabled=enabled,
        is_ex_staff=bool(existing.get("is_ex_staff", False)),
        street=street,
        city=city,
        state=state_val,
        postcode=postcode,
        country=country,
        department=department,
        job_title=job_title,
        org_company=org_company,
        manager_name=manager_name,
        account_action=account_action,
        syncro_contact_id=existing.get("syncro_contact_id"),
        onboarding_status=existing.get("onboarding_status"),
        onboarding_complete=bool(existing.get("onboarding_complete", False)),
        onboarding_completed_at=existing.get("onboarding_completed_at"),
    )
    raw_custom_fields = get_value("customFields", "custom_fields")
    if isinstance(raw_custom_fields, dict):
        await staff_custom_fields_repo.set_staff_field_values_by_name(
            company_id=int(existing.get("company_id") or company_id or 0),
            staff_id=staff_id,
            values=raw_custom_fields,
        )
        refreshed = await staff_repo.get_staff_by_id(staff_id)
        if refreshed:
            updated = refreshed
    if requested_phone_numbers is not None:
        updated["phone_numbers"] = staff_phone_numbers_repo.with_primary(
            await staff_phone_numbers_repo.replace_for_staff(staff_id, requested_phone_numbers),
            mobile_phone,
        )
    else:
        updated["phone_numbers"] = existing["phone_numbers"]

    if (
        date_onboarded != _parse_input_datetime(existing.get("date_onboarded"))
        or date_offboarded != _parse_input_datetime(existing.get("date_offboarded"))
    ):
        await staff_onboarding_workflow_service.reschedule_pending_executions(
            staff_id=staff_id,
            initiated_by_user_id=int(user["id"]) if user.get("id") is not None else None,
        )

    requested_status = (
        str(get_value("onboardingStatus", "onboarding_status") or "").strip().lower()
    )
    if requested_status != str(
        existing.get("onboarding_status") or ""
    ).strip().lower() and requested_status in {
        staff_onboarding_workflow_service.STATE_APPROVED,
        staff_onboarding_workflow_service.STATE_OFFBOARDING_APPROVED,
    }:
        await staff_onboarding_workflow_service.enqueue_staff_onboarding_workflow(
            company_id=int(updated.get("company_id") or company_id or 0),
            staff_id=staff_id,
            initiated_by_user_id=(
                int(user["id"]) if user.get("id") is not None else None
            ),
            direction=(
                staff_onboarding_workflow_service.DIRECTION_OFFBOARDING
                if requested_status
                == staff_onboarding_workflow_service.STATE_OFFBOARDING_APPROVED
                else staff_onboarding_workflow_service.DIRECTION_ONBOARDING
            ),
        )

    updated["workflow_status"] = (
        await staff_onboarding_workflow_service.get_staff_workflow_status(staff_id)
    )
    return JSONResponse({"success": True, "staff": updated})


async def _get_offboarding_target(
    staff_id: int,
    *,
    user: dict[str, Any],
    staff_permission: int,
    company_id: int | None,
) -> dict[str, Any]:
    """Return the staff member being offboarded once the requester may act on them."""

    existing = await staff_repo.get_staff_by_id(staff_id)
    if not existing:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Staff not found"
        )

    is_super_admin = bool(user.get("is_super_admin"))
    if not is_super_admin and existing.get("company_id") != company_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Access denied"
        )
    if not is_super_admin and staff_permission == 1:
        user_department = await _get_current_user_staff_department(user, company_id)
        target_department = str(existing.get("department") or "").strip() or None
        if not _departments_match(user_department, target_department):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail="Access denied"
            )

    if not bool(existing.get("enabled", False)) or bool(
        existing.get("is_ex_staff", False)
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only active staff members can be offboarding requested",
        )
    return existing


async def _list_offboarding_forward_groups(
    company_id: int | None, company_email_domains: list[str]
) -> list[dict[str, Any]]:
    """Return the company's mail-enabled groups usable as a forwarding target.

    Raises :class:`m365_service.M365Error` when Microsoft 365 cannot be read.
    """

    if company_id is None or not await m365_service.get_credentials(int(company_id)):
        return []
    groups = await m365_service.list_mail_forward_groups(int(company_id))
    return [
        group
        for group in groups
        if _staff_member_is_offboarding_mail_choice(
            {"email": group.get("mail")}, company_email_domains
        )
    ]


async def staff_offboarding_forward_groups(staff_id: int, request: Request):
    """List distribution lists and mail-enabled groups for the offboarding form."""

    (
        user,
        membership,
        company,
        staff_permission,
        company_id,
        redirect,
    ) = await _load_staff_context(request)
    if redirect:
        return redirect
    await _get_offboarding_target(
        staff_id, user=user, staff_permission=staff_permission, company_id=company_id
    )
    try:
        groups = await _list_offboarding_forward_groups(
            company_id, list((company or {}).get("email_domains") or [])
        )
    except m365_service.M365Error as exc:
        log_error(
            "Failed to load distribution lists for offboarding",
            staff_id=staff_id,
            company_id=company_id,
            error=str(exc),
        )
        return JSONResponse(
            {
                "groups": [],
                "error": "Distribution lists could not be loaded from Microsoft 365.",
            }
        )
    return JSONResponse({"groups": groups})


async def request_staff_offboarding(staff_id: int, request: Request):
    (
        user,
        membership,
        company,
        staff_permission,
        company_id,
        redirect,
    ) = await _load_staff_context(request)
    if redirect:
        return redirect

    existing = await _get_offboarding_target(
        staff_id, user=user, staff_permission=staff_permission, company_id=company_id
    )

    if (
        str(existing.get("account_action") or "").strip().lower()
        == "offboard requested"
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An offboarding request is already pending for this staff member",
        )

    payload = await request.json()
    offboarding_type = str(
        payload.get("offboardingType")
        or payload.get("offboarding_type")
        or payload.get("type")
        or ""
    ).strip()
    legacy_reason = str(payload.get("reason") or "").strip()
    if not offboarding_type and legacy_reason in {"Resignation", "Termination"}:
        offboarding_type = legacy_reason
    requested_at_raw = str(
        payload.get("requestedAt", payload.get("requested_at")) or ""
    ).strip()
    requested_timezone = (
        str(
            payload.get("requestedTimezone") or payload.get("requested_timezone") or ""
        ).strip()
        or None
    )
    requested_at = _parse_local_datetime_to_utc(
        requested_at_raw,
        timezone_name=requested_timezone,
    )
    notes = str(payload.get("notes") or "").strip() or None
    action_immediately_raw = payload.get(
        "actionImmediately", payload.get("action_immediately", False)
    )
    action_immediately = (
        action_immediately_raw
        if isinstance(action_immediately_raw, bool)
        else str(action_immediately_raw or "").strip().lower() in {"1", "true", "on", "yes"}
    )
    company_email_domains = list((company or {}).get("email_domains") or [])

    # Optional offboarding request fields
    out_of_office_message = (
        str(
            payload.get("outOfOfficeMessage")
            or payload.get("out_of_office_message")
            or ""
        ).strip()
        or None
    )
    email_forward_to_staff_id_raw = payload.get("emailForwardToStaffId") or payload.get(
        "email_forward_to_staff_id"
    )
    email_forward_to_address_raw = str(
        payload.get("emailForwardToAddress")
        or payload.get("email_forward_to_address")
        or ""
    ).strip().lower()
    mailbox_grant_staff_ids_raw = (
        payload.get("mailboxGrantStaffIds")
        or payload.get("mailbox_grant_staff_ids")
        or []
    )

    # Resolve email forwarding target
    email_forward_to: str | None = None
    if email_forward_to_staff_id_raw is not None:
        try:
            forward_staff_id = int(email_forward_to_staff_id_raw)
        except (TypeError, ValueError):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid emailForwardToStaffId",
            )
        forward_staff = await staff_repo.get_staff_by_id(forward_staff_id)
        if not forward_staff or not forward_staff.get("email"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Email forwarding target staff not found",
            )
        if int(forward_staff.get("company_id") or 0) != int(company_id or 0):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Email forwarding target must belong to this company",
            )
        if not bool(forward_staff.get("enabled", False)) or bool(
            forward_staff.get("is_ex_staff", False)
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Email forwarding target must be an active staff member",
            )
        if not _staff_member_is_offboarding_mail_choice(
            forward_staff, company_email_domains
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Email forwarding target must use an allowed company email domain",
            )
        email_forward_to = str(forward_staff["email"]).strip().lower()
    elif email_forward_to_address_raw:
        try:
            forward_groups = await _list_offboarding_forward_groups(
                company_id, company_email_domains
            )
        except m365_service.M365Error:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Could not confirm the distribution list with Microsoft 365. Try again shortly.",
            )
        if email_forward_to_address_raw not in {
            str(group.get("mail") or "") for group in forward_groups
        }:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Email forwarding target must be a staff member or a distribution list in this company",
            )
        email_forward_to = email_forward_to_address_raw

    # Resolve mailbox grant access list
    mailbox_grant_emails: list[str] = []
    if isinstance(mailbox_grant_staff_ids_raw, list):
        for raw_id in mailbox_grant_staff_ids_raw:
            try:
                grant_staff_id = int(raw_id)
            except (TypeError, ValueError):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Invalid mailboxGrantStaffIds entry",
                )
            grant_staff = await staff_repo.get_staff_by_id(grant_staff_id)
            if not grant_staff or not grant_staff.get("email"):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Mailbox grant staff #{grant_staff_id} not found",
                )
            if int(grant_staff.get("company_id") or 0) != int(company_id or 0):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Mailbox grant target #{grant_staff_id} must belong to this company",
                )
            if not bool(grant_staff.get("enabled", False)) or bool(
                grant_staff.get("is_ex_staff", False)
            ):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Mailbox grant target #{grant_staff_id} must be an active staff member",
                )
            if not _staff_member_is_offboarding_mail_choice(
                grant_staff, company_email_domains
            ):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Mailbox grant target #{grant_staff_id} must use an allowed company email domain",
                )
            grant_email = str(grant_staff["email"]).strip().lower()
            if grant_email not in mailbox_grant_emails:
                mailbox_grant_emails.append(grant_email)

    mailbox_grant_emails_json: str | None = (
        json.dumps(mailbox_grant_emails) if mailbox_grant_emails else None
    )

    if offboarding_type not in {"Resignation", "Termination"}:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Offboarding type must be Resignation or Termination",
        )
    if len(notes or "") > 2000:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Notes must be 2000 characters or fewer",
        )
    if not requested_at_raw or not _raw_value_includes_time(requested_at_raw):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Requested offboarding date and time are both required",
        )
    if requested_at is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A valid requested offboarding date/time is required",
        )

    target_company_id = int(existing.get("company_id") or company_id or 0)
    on_behalf_of = await _resolve_on_behalf_of_staff(
        payload.get("requestedOnBehalfOfStaffId")
        or payload.get("requested_on_behalf_of_staff_id"),
        user,
        request,
        target_company_id,
    )
    if on_behalf_of is not None and int(on_behalf_of["id"]) == int(staff_id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Choose someone other than the person being offboarded as the requester",
        )
    linked_ticket = await _resolve_offboarding_ticket(
        payload.get("ticketId") or payload.get("ticket_id"),
        user,
        request,
        target_company_id,
    )

    request_notes = f"Type: {offboarding_type}"
    if action_immediately:
        request_notes += (
            "\nAction immediately: Yes (the workflow runs once approved; "
            "the offboarding date and time are kept)"
        )
    if notes:
        request_notes += f"\n\nNotes: {notes}"
    submitter_id = int(user["id"]) if user.get("id") is not None else None
    requester_id = submitter_id
    requested_by_name, requested_by_email = (
        staff_onboarding_workflow_service.requested_by_details(user)
    )
    if on_behalf_of is not None:
        (
            requester_id,
            requested_by_name,
            requested_by_email,
        ) = await _on_behalf_of_requester_details(on_behalf_of)

    updated = await staff_repo.update_staff(
        staff_id,
        company_id=int(existing.get("company_id") or company_id or 0),
        first_name=existing.get("first_name") or "",
        last_name=existing.get("last_name") or "",
        email=existing.get("email") or "",
        mobile_phone=existing.get("mobile_phone"),
        date_onboarded=_parse_input_datetime(existing.get("date_onboarded")),
        date_offboarded=requested_at,
        enabled=bool(existing.get("enabled", True)),
        is_ex_staff=bool(existing.get("is_ex_staff", False)),
        street=existing.get("street"),
        city=existing.get("city"),
        state=existing.get("state"),
        postcode=existing.get("postcode"),
        country=existing.get("country"),
        department=existing.get("department"),
        job_title=existing.get("job_title"),
        org_company=existing.get("org_company"),
        manager_name=existing.get("manager_name"),
        account_action="Offboard Requested",
        syncro_contact_id=existing.get("syncro_contact_id"),
        onboarding_status=staff_onboarding_workflow_service.STATE_OFFBOARDING_AWAITING_APPROVAL,
        onboarding_complete=bool(existing.get("onboarding_complete", False)),
        onboarding_completed_at=existing.get("onboarding_completed_at"),
        approval_status="pending",
        requested_by_user_id=requester_id,
        requested_by_name=requested_by_name,
        requested_by_email=requested_by_email,
        requested_at=datetime.now(tz=timezone.utc),
        approved_by_user_id=None,
        approved_at=None,
        request_notes=request_notes,
        approval_notes=None,
        m365_last_sign_in=_parse_input_datetime(existing.get("m365_last_sign_in")),
        offboarding_out_of_office=out_of_office_message,
        offboarding_email_forward_to=email_forward_to,
        offboarding_mailbox_grant_emails=mailbox_grant_emails_json,
    )
    # Replaced even when left blank, so choices from an earlier denied or
    # cancelled request never carry over.
    await staff_repo.set_offboarding_extras(
        staff_id,
        out_of_office=out_of_office_message,
        email_forward_to=email_forward_to,
        mailbox_grant_emails=mailbox_grant_emails_json,
    )
    updated["offboarding_out_of_office"] = out_of_office_message
    updated["offboarding_email_forward_to"] = email_forward_to
    updated["offboarding_mailbox_grant_emails"] = mailbox_grant_emails_json
    # Set (or clear) the linked ticket on every request so a ticket from an
    # earlier, denied request is never reused.
    linked_ticket_id = int(linked_ticket["id"]) if linked_ticket else None
    await staff_repo.set_offboarding_ticket(staff_id, linked_ticket_id)
    updated["offboarding_ticket_id"] = linked_ticket_id
    await staff_repo.set_offboarding_action_immediately(staff_id, action_immediately)
    updated["offboarding_action_immediately"] = action_immediately

    approver_user_ids = (
        await staff_onboarding_workflow_service.notify_staff_approval_requested(
            company_id=int(updated["company_id"]),
            staff=updated,
            requester_user_id=requester_id,
            direction=staff_onboarding_workflow_service.DIRECTION_OFFBOARDING,
            requester_name=requested_by_name,
        )
    )
    await audit_service.log_action(
        user_id=submitter_id,
        action="staff.offboarding.requested",
        entity_type="staff",
        entity_id=staff_id,
        metadata={
            "company_id": int(existing.get("company_id") or company_id or 0),
            "requested_offboarding_at": requested_at,
            "offboarding_type": offboarding_type,
            "notes": notes,
            "requested_offboarding_input": {
                "requested_at_local": requested_at_raw,
                "timezone": requested_timezone,
            },
            "approver_user_ids": approver_user_ids,
            "out_of_office_message": out_of_office_message,
            "email_forward_to": email_forward_to,
            "mailbox_grant_emails": mailbox_grant_emails,
            "requested_on_behalf_of_staff_id": (
                int(on_behalf_of["id"]) if on_behalf_of else None
            ),
            "requested_by_user_id": requester_id,
            "offboarding_ticket_id": linked_ticket_id,
            "action_immediately": action_immediately,
        },
    )

    return JSONResponse({"success": True, "staff": updated})


async def delete_staff_member(staff_id: int, request: Request):
    (
        user,
        membership,
        company,
        staff_permission,
        company_id,
        redirect,
    ) = await _load_staff_context(request, require_super_admin=True)
    if redirect:
        return redirect
    existing = await staff_repo.get_staff_by_id(staff_id)
    if not existing:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Staff not found"
        )
    await staff_repo.delete_staff(staff_id)
    return JSONResponse({"success": True})


async def set_staff_enabled(request: Request):
    (
        user,
        membership,
        company,
        staff_permission,
        company_id,
        redirect,
    ) = await _load_staff_context(request)
    if redirect:
        return redirect
    form = await request.form()
    staff_id_raw = form.get("staffId")
    enabled_raw = form.get("enabled", "0")
    try:
        staff_id = int(staff_id_raw)
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid staff identifier"
        )
    enabled = str(enabled_raw).lower() in {"1", "true", "on"}
    existing = await staff_repo.get_staff_by_id(staff_id)
    if not existing:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Staff not found"
        )
    is_super_admin = bool(user.get("is_super_admin"))
    if not is_super_admin and existing.get("company_id") != company_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Access denied"
        )
    await staff_repo.set_enabled(staff_id, enabled)
    query = submitted_query(form.get("list_query"), _STAFF_LIST_FIELDS)
    return RedirectResponse(
        url="/staff" + ("?" + query if query else ""), status_code=status.HTTP_303_SEE_OTHER
    )


async def verify_staff_member(staff_id: int, request: Request):
    (
        user,
        membership,
        company,
        staff_permission,
        company_id,
        redirect,
    ) = await _load_staff_context(request, require_super_admin=True)
    if redirect:
        return redirect
    staff = await staff_repo.get_staff_by_id(staff_id)
    if not staff:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Staff not found"
        )
    if not staff.get("mobile_phone"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No mobile phone for staff member",
        )

    await staff_repo.purge_expired_verification_codes()
    code = f"{secrets.randbelow(900000) + 100000:06d}"
    admin_name = " ".join(
        filter(None, [user.get("first_name"), user.get("last_name")])
    ).strip()
    await staff_repo.upsert_verification_code(
        staff_id,
        code=code,
        admin_name=admin_name or None,
    )

    staff_company = await company_repo.get_company_by_id(staff.get("company_id"))
    company_name = staff_company.get("name") if staff_company else ""

    # Construct SMS message
    message_parts = [f"Your verification code is: {code}"]
    if admin_name:
        message_parts.append(f"Requested by: {admin_name}")
    if company_name:
        message_parts.append(f"Company: {company_name}")
    message = " | ".join(message_parts)

    # Send SMS via SMS Gateway module
    result: dict[str, Any] = {}
    try:
        result = await modules_service.trigger_module(
            "sms-gateway",
            {
                "message": message,
                "phoneNumbers": [staff.get("mobile_phone")],
            },
            background=False,
        )
    except Exception as exc:
        log_error("SMS Gateway module failed", staff_id=staff_id, error=str(exc))
        result = {"status": "error", "error": str(exc)}

    status_code = (
        int(result.get("response_status"))
        if result.get("response_status") is not None
        else None
    )
    # Accept both "succeeded" and "queued" as success states
    # (background=False should always return "succeeded", but we check "queued" defensively)
    success = result.get("status") in {"succeeded", "queued"}

    return JSONResponse(
        {
            "success": success,
            "status": status_code,
            "code": code,
        }
    )


async def invite_staff_member(staff_id: int, request: Request):
    (
        user,
        membership,
        company,
        staff_permission,
        company_id,
        redirect,
    ) = await _load_staff_context(request, require_admin=True)
    if redirect:
        return redirect
    staff = await staff_repo.get_staff_by_id(staff_id)
    if not staff:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Staff not found"
        )
    if not staff.get("email"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="No email for staff member"
        )
    if not bool(user.get("is_super_admin")) and staff.get("company_id") != company_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Access denied"
        )

    existing_user = await user_repo.get_user_by_email(staff["email"])
    if existing_user:
        created_user = existing_user
        updates: dict[str, Any] = {}
        if not created_user.get("first_name") and staff.get("first_name"):
            updates["first_name"] = staff.get("first_name")
        if not created_user.get("last_name") and staff.get("last_name"):
            updates["last_name"] = staff.get("last_name")
        if not created_user.get("mobile_phone") and staff.get("mobile_phone"):
            updates["mobile_phone"] = staff.get("mobile_phone")
        if int(created_user.get("is_active", 1)) != 1:
            updates["is_active"] = 1
            updates["email_verified_at"] = datetime.utcnow()
        if updates:
            created_user = await user_repo.update_user(created_user["id"], **updates)
    else:
        temp_password = secrets.token_urlsafe(12)
        created_user = await user_repo.create_user(
            email=staff["email"],
            password=temp_password,
            first_name=staff.get("first_name"),
            last_name=staff.get("last_name"),
            mobile_phone=staff.get("mobile_phone"),
            company_id=staff.get("company_id"),
        )
    await staff_access_service.apply_pending_access_for_user(created_user)
    await user_repo.update_user(created_user["id"], force_password_change=1)
    await user_company_repo.upsert_user_company(
        user_id=created_user["id"],
        company_id=staff.get("company_id"),
        can_manage_staff=False,
        staff_permission=0,
        is_admin=False,
    )
    token = secrets.token_urlsafe(32)
    expires_at = datetime.utcnow() + STAFF_INVITATION_LINK_TTL
    await auth_repo.create_password_reset_token(
        user_id=created_user["id"],
        token=token,
        expires_at=expires_at,
    )
    base_url = str(settings.portal_url).rstrip("/") if settings.portal_url else None
    reset_path = f"/reset-password?token={token}"
    reset_link = f"{base_url}{reset_path}" if base_url else reset_path
    inviter_email = user.get("email") or settings.smtp_user or None
    staff_name = staff.get("first_name") or staff.get("last_name") or "there"
    company_name = (company or {}).get("name") if company else None
    portal_url = str(settings.portal_url).rstrip("/") if settings.portal_url else ""
    template_context = {
        "app": {"name": settings.app_name},
        "portal": {
            "url": portal_url,
            "login_url": f"{portal_url}/login" if portal_url else "/login",
        },
        "user": {
            "email": staff.get("email") or "",
            "first_name": staff.get("first_name") or "",
            "last_name": staff.get("last_name") or "",
            "name": staff_name,
        },
        "staff": staff,
        "company": {"name": company_name or ""},
        "invitation": {"link": reset_link, "token": token},
        "link": reset_link,
        "token": token,
    }
    company_sentence = " for {{ company.name }}" if company_name else ""
    default_html = (
        "<p>Hello {{ user.name }},</p>"
        f"<p>You've been invited to access {{{{ app.name }}}}{company_sentence}.</p>"
        '<p><a href="{{ invitation.link }}">Set your password and activate your account</a></p>'
        "<p>The link expires in 7 days. If you were not expecting this invitation you can ignore this email.</p>"
    )
    html_body, text_body = await _render_message_email(
        "staff_invitation", template_context, default_html
    )
    try:
        sent, event_metadata = await email_service.send_email(
            subject=f"You're invited to {settings.app_name}",
            recipients=[staff["email"]],
            text_body=text_body,
            html_body=html_body,
            reply_to=inviter_email,
        )
        if not sent:
            log_info(
                "Staff invitation email skipped due to SMTP configuration",
                staff_id=staff_id,
                invited_user_id=created_user["id"],
                event_id=(
                    (event_metadata or {}).get("id")
                    if isinstance(event_metadata, dict)
                    else None
                ),
            )
        else:
            log_info(
                "Staff invitation email sent",
                staff_id=staff_id,
                invited_user_id=created_user["id"],
                event_id=(
                    (event_metadata or {}).get("id")
                    if isinstance(event_metadata, dict)
                    else None
                ),
            )
    except (
        email_service.EmailDispatchError
    ) as exc:  # pragma: no cover - logged for diagnostics
        log_error(
            "Failed to send staff invitation email",
            staff_id=staff_id,
            invited_user_id=created_user["id"],
            error=str(exc),
            event_id=(
                (event_metadata or {}).get("id")
                if "event_metadata" in locals() and isinstance(event_metadata, dict)
                else None
            ),
        )

    log_info(
        "Staff invitation generated",
        staff_id=staff_id,
        invited_user_id=created_user["id"],
    )
    return JSONResponse({"success": True})


async def m365_export_staff_onedrive(
    staff_id: int, request: Request, background_tasks: BackgroundTasks
):
    """Manually export a staff member's OneDrive to the company-configured SharePoint location."""
    (
        user,
        membership,
        company,
        staff_permission,
        company_id,
        redirect,
    ) = await _load_staff_context(request, require_super_admin=True)
    if redirect:
        return redirect

    staff = await staff_repo.get_staff_by_id(staff_id)
    if not staff:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Staff not found"
        )
    if not bool(user.get("is_super_admin")) and staff.get("company_id") != company_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Access denied"
        )
    staff_company_id = int(staff.get("company_id") or company_id or 0)
    staff_company = await company_repo.get_company_by_id(staff_company_id)
    destination_drive_id = str(
        (staff_company or {}).get("onedrive_export_drive_id") or ""
    ).strip()
    if not destination_drive_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Select a OneDrive export SharePoint site in this company's settings before exporting.",
        )

    user_id = int(user["id"]) if user.get("id") is not None else None
    destination_parent_item_id = str(
        settings.m365_onedrive_export_destination_parent_item_id or "root"
    )
    mark_source_read_only = bool(settings.m365_onedrive_export_mark_source_read_only)
    copy_timeout_seconds = int(settings.m365_onedrive_export_copy_timeout_seconds)
    folder_conflict_behavior = str(
        settings.m365_onedrive_export_folder_conflict_behavior or "fail"
    )

    async def _run_onedrive_export_task() -> None:
        try:
            result = await staff_onboarding_workflow_service.export_onedrive_for_staff(
                company_id=staff_company_id,
                staff=staff,
                destination_drive_id=destination_drive_id,
                destination_parent_item_id=destination_parent_item_id,
                mark_source_read_only=mark_source_read_only,
                wait_for_completion=True,
                copy_timeout_seconds=copy_timeout_seconds,
                folder_conflict_behavior=folder_conflict_behavior,
            )
            await audit_service.log_action(
                entity_type="staff",
                entity_id=staff_id,
                action="staff.m365.onedrive_exported",
                user_id=user_id,
                metadata={
                    "email": staff.get("email"),
                    "destination_drive_id": result.get("destination_drive_id"),
                    "destination_parent_item_id": result.get(
                        "destination_parent_item_id"
                    ),
                    "destination_folder_id": result.get("destination_folder_id"),
                    "destination_folder_name": result.get("destination_folder_name"),
                    "copy_status": result.get("copy_status"),
                    "source_items_submitted": result.get("source_items_submitted"),
                    "source_marked_read_only": result.get("source_marked_read_only"),
                },
            )
            folder_name = (
                result.get("destination_folder_name")
                or staff.get("email")
                or "the selected staff member"
            )
            await notifications_service.emit_notification(
                event_type="staff.m365.onedrive_export.completed",
                message=f"OneDrive export completed for {folder_name}.",
                user_id=user_id,
                metadata={"staff_id": staff_id, "export": result},
            )
        except (
            staff_onboarding_workflow_service.WorkflowStepError,
            m365_service.M365Error,
        ) as exc:
            log_error(
                "OneDrive export background task failed",
                staff_id=staff_id,
                error=str(exc),
            )
            await notifications_service.emit_notification(
                event_type="staff.m365.onedrive_export.failed",
                message=f"OneDrive export failed for {staff.get('email') or 'the selected staff member'}: {exc}",
                user_id=user_id,
                metadata={
                    "staff_id": staff_id,
                    "error": str(exc),
                    "http_status": getattr(exc, "http_status", None),
                },
            )
        except Exception as exc:  # pragma: no cover - defensive background task guard
            log_error(
                "OneDrive export background task crashed",
                staff_id=staff_id,
                error=str(exc),
            )
            await notifications_service.emit_notification(
                event_type="staff.m365.onedrive_export.failed",
                message=f"OneDrive export failed for {staff.get('email') or 'the selected staff member'}: {exc}",
                user_id=user_id,
                metadata={"staff_id": staff_id, "error": str(exc)},
            )

    background_tasks.add_task(_run_onedrive_export_task)
    return JSONResponse(
        {
            "success": True,
            "queued": True,
            "message": "OneDrive export started. You will receive a notification when it completes.",
        },
        status_code=status.HTTP_202_ACCEPTED,
    )


async def m365_reset_staff_password(staff_id: int, request: Request):
    """Reset the Office 365 password for the staff member identified by *staff_id*.

    Returns the newly generated password so the admin can communicate it to the
    user.  The password is not persisted in MyPortal.

    Requires super-admin privileges.
    """
    (
        user,
        membership,
        company,
        staff_permission,
        company_id,
        redirect,
    ) = await _load_staff_context(request, require_super_admin=True)
    if redirect:
        return redirect
    staff = await staff_repo.get_staff_by_id(staff_id)
    if not staff:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Staff not found"
        )
    email = str(staff.get("email") or "").strip()
    if not email:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Staff member has no email address",
        )
    staff_company_id = int(staff.get("company_id") or 0)
    try:
        new_password = await m365_service.reset_user_password(staff_company_id, email)
    except m365_service.M365Error as exc:
        if exc.http_status == 403:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc))
    await audit_service.log_action(
        entity_type="staff",
        entity_id=staff_id,
        action="staff.m365.password_reset",
        user_id=int(user["id"]) if user.get("id") is not None else None,
        metadata={"email": email},
    )
    return JSONResponse({"success": True, "password": new_password})


async def m365_set_staff_sign_in(staff_id: int, request: Request):
    """Enable or disable Office 365 sign-in for the staff member.

    Expects a JSON body: ``{"enabled": true}`` or ``{"enabled": false}``.

    Requires super-admin privileges.
    """
    (
        user,
        membership,
        company,
        staff_permission,
        company_id,
        redirect,
    ) = await _load_staff_context(request, require_super_admin=True)
    if redirect:
        return redirect
    staff = await staff_repo.get_staff_by_id(staff_id)
    if not staff:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Staff not found"
        )
    email = str(staff.get("email") or "").strip()
    if not email:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Staff member has no email address",
        )
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid JSON body"
        )
    if "enabled" not in body:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="'enabled' field is required",
        )
    enabled = bool(body["enabled"])
    staff_company_id = int(staff.get("company_id") or 0)
    try:
        await m365_service.set_user_sign_in_enabled(
            staff_company_id, email, enabled=enabled
        )
    except m365_service.M365Error as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc))
    await audit_service.log_action(
        entity_type="staff",
        entity_id=staff_id,
        action="staff.m365.sign_in_toggled",
        user_id=int(user["id"]) if user.get("id") is not None else None,
        metadata={"email": email, "enabled": enabled},
    )
    return JSONResponse({"success": True, "enabled": enabled})
