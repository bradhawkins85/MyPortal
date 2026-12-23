"""Company admin handlers for the ``companies`` feature pack."""

from __future__ import annotations

import asyncio
import json
import re
import secrets
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlencode

from fastapi import HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

import aiomysql

from app.security.menu_permissions import MENU_PERMISSION_MAP
from app.services import company_management
from app.services import scheduled_task_slots


def _role_contains_admin_only_permissions(role_record: dict[str, Any]) -> bool:
    """Return True when a role grants permissions reserved for super admins."""

    permissions = (
        role_record.get("menu_permissions") or role_record.get("permissions") or {}
    )
    if not isinstance(permissions, Mapping):
        return False
    return any(
        level != "none"
        and MENU_PERMISSION_MAP.get(key)
        and MENU_PERMISSION_MAP[key].admin_only
        for key, level in permissions.items()
    )


def _main():
    from app import main as main_module

    return main_module


_COMPANY_PERMISSION_COLUMNS: list[dict[str, str]] = [
    {"field": "can_access_shop", "label": "Shop"},
    {"field": "can_access_cart", "label": "Cart"},
    {"field": "can_access_orders", "label": "Orders"},
    {"field": "can_access_quotes", "label": "Quotes"},
    {"field": "can_access_forms", "label": "Forms"},
    {"field": "can_manage_assets", "label": "Assets"},
    {"field": "can_manage_licenses", "label": "Licenses"},
    {"field": "can_manage_invoices", "label": "Invoices"},
    {"field": "can_manage_office_groups", "label": "Office groups"},
    {"field": "can_manage_issues", "label": "Issue tracker"},
    {"field": "can_order_licenses", "label": "Order licenses"},
    {"field": "is_admin", "label": "Company admin"},
]

_STAFF_PERMISSION_NONE = 0
_STAFF_PERMISSION_DEPARTMENT = 1
_STAFF_PERMISSION_ALL = 3

_STAFF_PERMISSION_OPTIONS: list[dict[str, Any]] = [
    {"value": _STAFF_PERMISSION_NONE, "label": "None"},
    {"value": _STAFF_PERMISSION_DEPARTMENT, "label": "Department"},
    {"value": _STAFF_PERMISSION_ALL, "label": "All"},
]


def _normalize_staff_access_scope(value: Any) -> int:
    try:
        permission_value = int(value or 0)
    except (TypeError, ValueError):
        return _STAFF_PERMISSION_NONE
    if permission_value <= 0:
        return _STAFF_PERMISSION_NONE
    if permission_value >= _STAFF_PERMISSION_ALL:
        return _STAFF_PERMISSION_ALL
    return _STAFF_PERMISSION_DEPARTMENT


async def _get_company_management_scope(
    request: Request,
    user: dict[str, Any],
    include_archived: bool = False,
) -> tuple[bool, list[dict[str, Any]], dict[int, dict[str, Any]]]:
    return await company_management.management_scope(
        user,
        include_archived=include_archived,
        menu_can=_main()._membership_menu_can,
    )


async def _render_companies_dashboard(
    request: Request,
    user: dict[str, Any],
    *,
    selected_company_id: int | None = None,
    success_message: str | None = None,
    error_message: str | None = None,
    temporary_password: str | None = None,
    invited_email: str | None = None,
    include_archived: bool = False,
    status_code: int = status.HTTP_200_OK,
) -> HTMLResponse:
    from app.repositories import company_recurring_invoice_items as recurring_items_repo
    from app.repositories import m365 as m365_repo
    from app.repositories import roles as role_repo
    from app.repositories import scheduled_tasks as scheduled_tasks_repo
    from app.repositories import user_companies as user_company_repo
    from app.services import m365 as m365_service

    is_super_admin, managed_companies, membership_lookup = (
        await _get_company_management_scope(
            request, user, include_archived=include_archived
        )
    )

    company_ids_with_rows: list[tuple[int, dict[str, Any]]] = []
    for company in managed_companies:
        raw_company_id = company.get("id")
        if raw_company_id is None:
            continue
        try:
            company_id = int(raw_company_id)
        except (TypeError, ValueError):
            continue
        company_ids_with_rows.append((company_id, company))

    if company_ids_with_rows:
        company_ids = [company_id for company_id, _ in company_ids_with_rows]
        credentials_rows, automation_counts, recurring_item_counts = await asyncio.gather(
            asyncio.gather(
                *(m365_repo.get_credentials(company_id) for company_id in company_ids)
            ),
            scheduled_tasks_repo.count_tasks_by_company_ids(company_ids),
            recurring_items_repo.count_items_by_company_ids(company_ids),
        )
        for (_, company), credentials in zip(company_ids_with_rows, credentials_rows):
            company["m365_tenant_id"] = (credentials or {}).get("tenant_id", "").strip()
        for company_id, company in company_ids_with_rows:
            company["automation_count"] = automation_counts.get(company_id, 0)
            company["recurring_invoice_item_count"] = recurring_item_counts.get(
                company_id, 0
            )

    # Fetch M365 consent status for companies that have credentials configured.
    m365_company_ids = [
        company_id
        for company_id, company in company_ids_with_rows
        if company.get("m365_tenant_id")
    ]
    if m365_company_ids:
        consent_status_map = await m365_repo.bulk_get_consent_status(
            m365_company_ids,
            m365_service.get_required_app_role_ids(),
        )
    else:
        consent_status_map = {}
    for company_id, company in company_ids_with_rows:
        if company.get("m365_tenant_id"):
            company["m365_consent_status"] = consent_status_map.get(company_id, "not_checked")
        else:
            company["m365_consent_status"] = None

    ordered_company_ids: list[int] = [
        int(company["id"])
        for company in managed_companies
        if company.get("id") is not None
    ]

    effective_company_id = selected_company_id
    if (
        effective_company_id is not None
        and effective_company_id not in ordered_company_ids
    ):
        effective_company_id = ordered_company_ids[0] if ordered_company_ids else None

    if effective_company_id is None and not is_super_admin and ordered_company_ids:
        active_company_raw = getattr(request.state, "active_company_id", None)
        try:
            active_company_candidate = int(active_company_raw)
        except (TypeError, ValueError):
            active_company_candidate = None
        if active_company_candidate in ordered_company_ids:
            effective_company_id = active_company_candidate
        else:
            effective_company_id = ordered_company_ids[0]

    if is_super_admin and effective_company_id is None:
        assignments = await user_company_repo.list_assignments()
    elif effective_company_id is not None:
        assignments = await user_company_repo.list_assignments(effective_company_id)
    else:
        assignments = []

    role_rows = await role_repo.list_roles()
    role_options: list[dict[str, Any]] = []
    for record in role_rows:
        role_id = record.get("id")
        name = (record.get("name") or "").strip()
        if role_id is None or not name:
            continue
        role_options.append(
            {
                "id": int(role_id),
                "name": name,
                "description": (record.get("description") or "").strip(),
                "is_system": bool(record.get("is_system")),
            }
        )

    extra = {
        "title": "Company administration",
        "managed_companies": managed_companies,
        "selected_company_id": effective_company_id,
        "assignments": assignments,
        "permission_columns": _COMPANY_PERMISSION_COLUMNS,
        "staff_permission_options": _STAFF_PERMISSION_OPTIONS,
        "role_options": role_options,
        "is_super_admin": is_super_admin,
        "success_message": success_message,
        "error_message": error_message,
        "temporary_password": temporary_password,
        "invited_email": invited_email,
        "show_archived": include_archived,
        "admin_credentials_configured": bool(
            all(await _main()._get_m365_admin_credentials())
        ),
    }

    response = await _main()._render_template(
        "admin/companies.html", request, user, extra=extra
    )
    response.status_code = status_code
    return response


_SSO_SECTION_URL = "/admin/companies/{company_id}/edit#ce-microsoft-sign-in"


def _sso_member_name(row: Mapping[str, Any]) -> str:
    full_name = " ".join(
        part for part in ((row.get("first_name") or "").strip(), (row.get("last_name") or "").strip()) if part
    )
    return full_name or str(row.get("email") or "")


async def _company_sso_context(
    user: dict[str, Any],
    company_id: int,
    *,
    managed_company_ids: set[int],
) -> dict[str, Any]:
    from app.repositories import user_sso_identities as sso_identity_repo
    from app.repositories import users as user_repo
    from app.services import sso_admin, sso_policy

    can_manage = bool(user.get("is_super_admin")) or company_id in managed_company_ids
    rows = await user_repo.list_company_members(company_id)
    identities = await sso_identity_repo.list_for_users([int(row["id"]) for row in rows])
    members: list[dict[str, Any]] = []
    for row in rows:
        identity = identities.get(int(row["id"]))
        if identity is None and not row.get("is_active"):
            continue
        members.append(
            {
                "user_id": int(row["id"]),
                "name": _sso_member_name(row),
                "email": row.get("email") or "",
                "is_super_admin": bool(row.get("is_super_admin")),
                "identity": identity,
                "last_login_iso": sso_admin.utc_iso(identity.get("last_login_at")) if identity else None,
                "can_manage": can_manage
                and await sso_policy.can_manage_link(user, row, company_id, managed_company_ids),
            }
        )
    return {
        "sso_mode": await sso_policy.get_company_sso_mode(company_id),
        "sso_tenant_connected": await sso_policy.company_has_tenant(company_id),
        "sso_members": members,
        "sso_linked_count": sum(1 for member in members if member["identity"]),
        "sso_can_manage": can_manage,
    }


async def _sso_form_actor(
    request: Request, company_id: int
) -> tuple[dict[str, Any] | None, set[int], RedirectResponse | None]:
    current_user, redirect = await _main()._require_authenticated_user(request)
    if redirect:
        return None, set(), redirect
    is_super_admin, companies, _ = await _get_company_management_scope(request, current_user)
    managed_company_ids = {int(company["id"]) for company in companies}
    if not is_super_admin and company_id not in managed_company_ids:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")
    await _get_company_or_404(company_id)
    return current_user, managed_company_ids, None


def _sso_redirect(company_id: int, message: str, variant: str) -> RedirectResponse:
    from app.security.flash import flash_redirect

    return flash_redirect(_SSO_SECTION_URL.format(company_id=company_id), message, variant)


def _sso_user_id(form: Any) -> int | None:
    try:
        return int(str(form.get("user_id") or "").strip())
    except ValueError:
        return None


async def admin_company_sso_mode(company_id: int, request: Request):
    from app.services import sso_policy

    current_user, _, redirect = await _sso_form_actor(request, company_id)
    if redirect:
        return redirect
    form = await request.form()
    mode = str(form.get("sso_mode") or "").strip()
    if not mode:
        return _sso_redirect(company_id, "Choose a sign-in mode.", "error")
    try:
        await sso_policy.set_company_sso_mode(
            company_id, mode, actor=current_user, request=request
        )
    except sso_policy.SsoModeError as exc:
        return _sso_redirect(company_id, sso_policy.mode_error_message(exc.code), "error")
    return _sso_redirect(company_id, "Microsoft sign-in mode saved.", "success")


async def admin_company_sso_link(company_id: int, request: Request):
    from app.services import sso_admin

    current_user, managed_company_ids, redirect = await _sso_form_actor(request, company_id)
    if redirect:
        return redirect
    form = await request.form()
    user_id = _sso_user_id(form)
    if user_id is None:
        return _sso_redirect(company_id, "Choose a person to link.", "error")
    try:
        await sso_admin.link_identity(
            actor=current_user,
            target_user_id=user_id,
            company_id=company_id,
            object_id=str(form.get("object_id") or "").strip(),
            managed_company_ids=managed_company_ids,
            request=request,
        )
    except sso_admin.SsoAdminError as exc:
        return _sso_redirect(company_id, exc.message, "error")
    return _sso_redirect(company_id, "Microsoft account linked.", "success")


async def admin_company_sso_unlink(company_id: int, request: Request):
    from app.services import sso_admin

    current_user, managed_company_ids, redirect = await _sso_form_actor(request, company_id)
    if redirect:
        return redirect
    form = await request.form()
    user_id = _sso_user_id(form)
    if user_id is None:
        return _sso_redirect(company_id, "Choose a person to unlink.", "error")
    try:
        deleted = await sso_admin.unlink_identity(
            actor=current_user,
            target_user_id=user_id,
            company_id=company_id,
            managed_company_ids=managed_company_ids,
            request=request,
        )
    except sso_admin.SsoAdminError as exc:
        return _sso_redirect(company_id, exc.message, "error")
    if deleted is None:
        return _sso_redirect(company_id, "That person has no Microsoft account linked.", "info")
    return _sso_redirect(company_id, "Microsoft account unlinked.", "success")


async def _build_trello_oauth_context(company_record: dict[str, Any]) -> dict[str, Any]:
    """Summarise the company's Trello OAuth 2.0 connection for the edit page."""
    from app.services import trello as trello_service

    try:
        client = await trello_service.get_oauth_client_settings()
        available = bool(client["client_id"] and client["client_secret"])
    except Exception:  # pragma: no cover - defensive; settings load failure
        available = False
    return {
        "available": available,
        "connected": trello_service.company_has_oauth_connection(company_record),
        "member": str(company_record.get("trello_oauth_member") or "").strip(),
    }


def _sorted_by_email(people: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Order a staff dropdown by address, with anyone who has none at the end."""
    return sorted(
        people, key=lambda person: (not person.get("email"), str(person.get("email") or "").lower())
    )


async def _render_company_edit_page(
    request: Request,
    user: dict[str, Any],
    *,
    company_id: int,
    form_values: Mapping[str, Any] | None = None,
    assign_form_values: Mapping[str, Any] | None = None,
    success_message: str | None = None,
    error_message: str | None = None,
    status_code: int = status.HTTP_200_OK,
    show_inactive_tasks: bool = False,
) -> HTMLResponse:
    from app.repositories import billing_contacts as billing_contacts_repo
    from app.repositories import company_variables as company_variables_repo
    from app.repositories import company_addresses as company_addresses_repo
    from app.repositories import company_logos as company_logos_repo
    from app.repositories import company_phone_numbers as company_phone_numbers_repo
    from app.repositories import companies as company_repo
    from app.repositories import pending_staff_access as pending_staff_access_repo
    from app.repositories import company_recurring_invoice_items as recurring_items_repo
    from app.repositories import roles as role_repo
    from app.repositories import scheduled_tasks as scheduled_tasks_repo
    from app.repositories import staff as staff_repo
    from app.repositories import staff_custom_fields as staff_custom_fields_repo
    from app.repositories import user_companies as user_company_repo
    from app.services import m365 as m365_service
    from app.services import modules as modules_service
    from app.services import staff_field_config as staff_field_config_service
    from app.services.scheduler import COMMANDS_BY_MODULE

    company_record = await company_repo.get_company_by_id(company_id)
    if not company_record:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Company not found"
        )

    from app.services import chocolatey_sources
    choco_sources, choco_sources_error = [], None
    if _main()._feature_pack_available("rmm"):
        try:
            choco_sources = await chocolatey_sources.for_company(company_id)
        except ValueError as exc:
            choco_sources_error = str(exc)
    company_variables = await company_variables_repo.list_for_company(company_id)
    company_addresses = await company_addresses_repo.list_for_company(company_id)
    company_phone_numbers = await company_phone_numbers_repo.list_for_company(company_id)
    company_logos = {row["kind"]: row for row in await company_logos_repo.list_for_company(company_id)}

    is_super_admin, managed_companies, _ = await _get_company_management_scope(
        request, user
    )

    assignments: list[dict[str, Any]] = []
    role_options: list[dict[str, Any]] = []
    company_user_options: dict[int, list[dict[str, Any]]] = {}
    if is_super_admin:
        assignments = await user_company_repo.list_assignments(company_id)
        for entry in assignments:
            entry["is_pending"] = False
            entry["pending_requires_account"] = False

        role_rows = await role_repo.list_roles()
        role_lookup: dict[int, str] = {}
        for record in role_rows:
            role_id = record.get("id")
            name = (record.get("name") or "").strip()
            if role_id is None or not name:
                continue
            try:
                role_id_int = int(role_id)
            except (TypeError, ValueError):
                continue
            role_lookup[role_id_int] = name
            role_options.append(
                {
                    "id": role_id_int,
                    "name": name,
                    "description": (record.get("description") or "").strip(),
                    "is_system": bool(record.get("is_system")),
                }
            )

        staff_directory: dict[int, list[dict[str, Any]]] = {}
        pending_assignments_map: dict[int, list[dict[str, Any]]] = {}
        managed_ids: list[int] = []
        for managed in managed_companies:
            try:
                managed_ids.append(int(managed.get("id")))
            except (TypeError, ValueError):
                continue
        staff_by_company = await staff_repo.list_staff_with_users_by_company(managed_ids)
        pending_by_company = await pending_staff_access_repo.list_assignments_by_company(
            managed_ids
        )
        for managed_company_id in managed_ids:
            staff_rows = staff_by_company.get(managed_company_id, [])
            staff_directory[managed_company_id] = staff_rows
            pending_assignments = pending_by_company.get(managed_company_id, [])
            pending_assignments_map[managed_company_id] = pending_assignments
            pending_lookup = {
                entry.get("staff_id"): entry
                for entry in pending_assignments
                if entry.get("staff_id") is not None
            }
            options: list[dict[str, Any]] = []
            for row in staff_rows:
                staff_id = row.get("staff_id")
                email = (row.get("email") or "").strip()
                if staff_id is None or not email:
                    continue
                first_name = (row.get("first_name") or "").strip()
                last_name = (row.get("last_name") or "").strip()
                name_parts = [part for part in (first_name, last_name) if part]
                has_name = bool(name_parts)
                label: str
                if has_name:
                    label = f"{' '.join(name_parts)} ({email})"
                else:
                    label = email
                user_id_value = row.get("user_id")
                has_user = user_id_value is not None
                option_value: str
                if has_user:
                    try:
                        numeric_user_id = int(user_id_value)
                    except (TypeError, ValueError):
                        numeric_user_id = None
                else:
                    numeric_user_id = None
                if numeric_user_id is not None:
                    option_value = str(numeric_user_id)
                else:
                    option_value = f"staff:{int(staff_id)}"
                if not row.get("enabled", True):
                    label = f"{label} (inactive)"
                pending_assignment = pending_lookup.get(int(staff_id))
                if numeric_user_id is None:
                    if pending_assignment:
                        label = f"{label} – access pending sign-up"
                    else:
                        label = f"{label} – invite required"
                options.append(
                    {
                        "value": option_value,
                        "label": label,
                        "email": email,
                        "staff_id": int(staff_id),
                        "user_id": numeric_user_id,
                        "has_user": numeric_user_id is not None,
                        "pending_access": bool(pending_assignment),
                    }
                )
            options.sort(key=lambda item: item.get("label", "").lower())
            company_user_options[managed_company_id] = options

        permission_label_lookup: dict[int, str] = {}
        for option in _STAFF_PERMISSION_OPTIONS:
            value = option.get("value")
            label = option.get("label")
            if value is None or label is None:
                continue
            try:
                permission_label_lookup[int(value)] = str(label)
            except (TypeError, ValueError):
                continue

        pending_entries = pending_assignments_map.get(company_id)
        if pending_entries is None:
            pending_entries = (
                await pending_staff_access_repo.list_assignments_for_company(company_id)
            )
        staff_rows_current = staff_directory.get(company_id)
        if staff_rows_current is None:
            staff_rows_current = await staff_repo.list_staff_with_users(company_id)
        staff_lookup: dict[int, dict[str, Any]] = {}
        for staff_entry in staff_rows_current:
            staff_id = staff_entry.get("staff_id")
            if staff_id is None:
                continue
            try:
                staff_lookup[int(staff_id)] = staff_entry
            except (TypeError, ValueError):
                continue

        existing_user_ids: set[int] = set()
        for assignment in assignments:
            user_id = assignment.get("user_id")
            if user_id is None:
                continue
            try:
                existing_user_ids.add(int(user_id))
            except (TypeError, ValueError):
                continue

        for pending_entry in pending_entries or []:
            staff_id_raw = pending_entry.get("staff_id")
            if staff_id_raw is None:
                continue
            try:
                staff_id_int = int(staff_id_raw)
            except (TypeError, ValueError):
                continue

            staff_info = staff_lookup.get(staff_id_int, {})
            user_id_value: int | None = None
            if staff_info.get("user_id") is not None:
                try:
                    user_id_value = int(staff_info.get("user_id"))
                except (TypeError, ValueError):
                    user_id_value = None
            if user_id_value is not None and user_id_value in existing_user_ids:
                continue

            email = (staff_info.get("email") or "").strip()
            if not email:
                email = f"Staff #{staff_id_int}"
            first_name = (staff_info.get("first_name") or "").strip()
            last_name = (staff_info.get("last_name") or "").strip()

            role_id_raw = pending_entry.get("role_id")
            role_id_value: int | None = None
            if role_id_raw is not None:
                try:
                    role_id_value = int(role_id_raw)
                except (TypeError, ValueError):
                    role_id_value = None

            staff_permission_value = _normalize_staff_access_scope(
                pending_entry.get("staff_permission")
            )

            pending_record: dict[str, Any] = {
                "company_id": pending_entry.get("company_id") or company_id,
                "user_id": user_id_value,
                "staff_id": staff_id_int,
                "email": email,
                "first_name": first_name,
                "last_name": last_name,
                "membership_id": None,
                "membership_role_id": role_id_value,
                "membership_role_name": (
                    role_lookup.get(role_id_value)
                    if role_id_value is not None
                    else None
                ),
                "staff_permission": staff_permission_value,
                "staff_permission_label": permission_label_lookup.get(
                    staff_permission_value,
                    permission_label_lookup.get(0, "No staff access"),
                ),
                "can_manage_staff": bool(pending_entry.get("can_manage_staff", False)),
                "is_pending": True,
                "pending_requires_account": user_id_value is None,
            }

            for column in _COMPANY_PERMISSION_COLUMNS:
                field = column.get("field")
                if not field:
                    continue
                pending_record[field] = bool(pending_entry.get(field, False))

            assignments.append(pending_record)

        assignments.sort(
            key=lambda item: (
                (item.get("email") or "").lower(),
                1 if item.get("is_pending") else 0,
                item.get("user_id") or 0,
            )
        )

    def _string_value(key: str, default: str) -> str:
        if not form_values or key not in form_values:
            return default
        value = form_values.get(key)
        return str(value) if value is not None else ""

    def _bool_value(key: str, default: bool) -> bool:
        if not form_values or key not in form_values:
            return default
        value = form_values.get(key)
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on"}
        return bool(value)

    default_email_domains = ", ".join(company_record.get("email_domains") or [])
    form_data = {
        "name": _string_value("name", (company_record.get("name") or "").strip()),
        "syncro_company_id": _string_value(
            "syncro_company_id", (company_record.get("syncro_company_id") or "").strip()
        ),
        "tacticalrmm_client_id": _string_value(
            "tacticalrmm_client_id",
            (company_record.get("tacticalrmm_client_id") or "").strip(),
        ),
        "xero_id": _string_value(
            "xero_id", (company_record.get("xero_id") or "").strip()
        ),
        "invoice_due_days": _string_value(
            "invoice_due_days",
            str(company_record.get("invoice_due_days"))
            if company_record.get("invoice_due_days") is not None
            else "",
        ),
        "hudu_id": _string_value(
            "hudu_id", (company_record.get("hudu_id") or "").strip()
        ),
        "huntress_organization_id": _string_value(
            "huntress_organization_id",
            (company_record.get("huntress_organization_id") or "").strip(),
        ),
        "huntress_sat_account_id": _string_value(
            "huntress_sat_account_id",
            (company_record.get("huntress_sat_account_id") or "").strip(),
        ),
        "email_domains": _string_value("email_domains", default_email_domains),
        "phone": _string_value("phone", (company_record.get("phone") or "").strip()),
        "is_vip": _bool_value("is_vip", bool(company_record.get("is_vip"))),
        "default_ticket_replies_billable": _bool_value(
            "default_ticket_replies_billable",
            bool(
                int(
                    company_record.get(
                        "default_ticket_replies_billable",
                        1,
                    )
                    if company_record.get("default_ticket_replies_billable") is not None
                    else 1
                )
            ),
        ),
        "payment_method": _string_value(
            "payment_method",
            (company_record.get("payment_method") or "invoice_prepay").strip(),
        ),
        "xero_auto_send_subscription_invoices": _bool_value(
            "xero_auto_send_subscription_invoices",
            bool(company_record.get("xero_auto_send_subscription_invoices", 1)),
        ),
        "xero_auto_send_product_invoices": _bool_value(
            "xero_auto_send_product_invoices",
            bool(company_record.get("xero_auto_send_product_invoices", 1)),
        ),
        "require_po": _bool_value("require_po", bool(company_record.get("require_po"))),
        "offboarding_email_forwarding_enabled": _bool_value(
            "offboarding_email_forwarding_enabled",
            bool(
                int(company_record.get("offboarding_email_forwarding_enabled", 1) or 1)
            ),
        ),
        "onedrive_export_site_id": _string_value(
            "onedrive_export_site_id",
            (company_record.get("onedrive_export_site_id") or "").strip(),
        ),
        "onedrive_export_drive_id": _string_value(
            "onedrive_export_drive_id",
            (company_record.get("onedrive_export_drive_id") or "").strip(),
        ),
        "onedrive_export_site_name": _string_value(
            "onedrive_export_site_name",
            (company_record.get("onedrive_export_site_name") or "").strip(),
        ),
        "trello_board_id": _string_value(
            "trello_board_id", (company_record.get("trello_board_id") or "").strip()
        ),
        "trello_api_key": _string_value(
            "trello_api_key", (company_record.get("trello_api_key") or "").strip()
        ),
        "trello_token": _string_value(
            "trello_token", (company_record.get("trello_token") or "").strip()
        ),
    }

    form_email_text = form_data.get("email_domains", "")
    if form_values and "email_domains" in form_values:
        preview_domains = [
            domain.strip()
            for domain in form_email_text.replace("\n", ",").split(",")
            if domain.strip()
        ]
    else:
        preview_domains = list(company_record.get("email_domains") or [])

    assign_values = assign_form_values or {}

    def _assign_int(key: str, default: int | None = None) -> int | None:
        if key not in assign_values:
            return default
        value = assign_values.get(key)
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, (int, float)):
            try:
                return int(value)
            except (TypeError, ValueError):
                return default
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return default
            try:
                return int(text)
            except ValueError:
                return default
        return default

    def _assign_bool(key: str, default: bool = False) -> bool:
        if key not in assign_values:
            return default
        value = assign_values.get(key)
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return bool(value)
        if isinstance(value, str):
            candidate = value.strip().lower()
            if not candidate:
                return False
            return candidate in {"1", "true", "yes", "on"}
        return default

    assign_company_id = _assign_int("company_id", company_id) or company_id
    raw_assign_user_value: str = ""
    if "user_value" in assign_values:
        value = assign_values.get("user_value")
        raw_assign_user_value = str(value).strip() if value is not None else ""
    elif "user_id" in assign_values:
        value = assign_values.get("user_id")
        raw_assign_user_value = str(value).strip() if value is not None else ""
    assign_user_value = raw_assign_user_value
    assign_user_id: int | None = None
    if assign_user_value:
        try:
            assign_user_id = int(assign_user_value)
        except ValueError:
            assign_user_id = None
    assign_role_id = _assign_int("role_id")
    assign_staff_permission = _normalize_staff_access_scope(
        _assign_int("staff_permission", 0)
    )
    assign_can_manage_staff = _assign_bool("can_manage_staff", False)
    assign_permissions: dict[str, bool] = {}
    for column in _COMPANY_PERMISSION_COLUMNS:
        field = column.get("field")
        if not field:
            continue
        assign_permissions[field] = _assign_bool(field, False)

    assign_user_options = (
        company_user_options.get(assign_company_id, []) if is_super_admin else []
    )

    company_automation_tasks: list[dict[str, Any]] = []
    automation_command_default_crons: dict[str, str] = {}
    automation_command_options: list[dict[str, str]] = []
    automation_company_options: list[dict[str, str]] = []

    if is_super_admin:
        # Build the set of commands that belong to disabled modules so they can be excluded.
        try:
            all_modules = await modules_service.list_modules()
            disabled_module_slugs = {
                m["slug"] for m in all_modules if not m.get("enabled")
            }
        except Exception:  # pragma: no cover - defensive fallback
            disabled_module_slugs = set()
        disabled_commands: set[str] = set()
        for mod_slug, cmds in COMMANDS_BY_MODULE.items():
            if mod_slug in disabled_module_slugs:
                disabled_commands.update(cmds)

        automation_command_options = [
            {"value": "sync_staff", "label": "Sync staff directory"},
            {"value": "sync_m365_data", "label": "Sync Microsoft 365 data (legacy)"},
            {"value": "sync_m365_licenses", "label": "Sync Microsoft 365 licenses"},
            {"value": "sync_m365_contacts", "label": "Sync Microsoft 365 contacts"},
            {"value": "sync_m365_mailboxes", "label": "Sync Microsoft 365 mailboxes"},
            {"value": "sync_huntress", "label": "Sync Huntress data"},
            {"value": "sync_to_xero", "label": "Sync to Xero"},
            {"value": "sync_to_xero_auto_send", "label": "Sync to Xero (Auto Send)"},
            {"value": "generate_invoice", "label": "Generate Invoice"},
            {"value": "unbill_time_entries", "label": "Un-Bill Time Entries"},
            {"value": "create_scheduled_ticket", "label": "Create scheduled ticket"},
            {"value": "sync_recordings", "label": "Sync call recordings"},
            {
                "value": "sync_unifi_talk_recordings",
                "label": "Sync Unifi Talk recordings",
            },
            {"value": "queue_transcriptions", "label": "Queue transcriptions"},
            {"value": "process_transcription", "label": "Process transcription"},
        ]
        automation_command_options = [
            o for o in automation_command_options if o["value"] not in disabled_commands
        ]
        default_command_values = {
            option["value"] for option in automation_command_options
        }

        try:
            tasks = await scheduled_tasks_repo.list_tasks(
                include_inactive=show_inactive_tasks
            )
        except Exception:  # pragma: no cover - fallback to keep page rendering
            tasks = []

        existing_commands: set[str] = set()
        for task in tasks:
            command_value = task.get("command")
            if command_value:
                existing_commands.add(str(command_value))

            raw_company_id = task.get("company_id")
            try:
                task_company_id = (
                    int(raw_company_id) if raw_company_id is not None else None
                )
            except (TypeError, ValueError):
                task_company_id = None

            if task_company_id != company_id:
                continue

            serialised_task = _main()._serialise_mapping(task)
            serialised_task["last_run_iso"] = _main()._to_iso(task.get("last_run_at"))
            serialised_task["company_name"] = (
                company_record.get("name") or ""
            ).strip() or f"Company #{company_id}"
            company_automation_tasks.append(serialised_task)

        for command in sorted(existing_commands):
            if (
                command
                and command not in default_command_values
                and command not in disabled_commands
            ):
                automation_command_options.append({"value": command, "label": command})

        automation_company_options = [
            {
                "value": str(company_id),
                "label": (company_record.get("name") or "").strip()
                or f"Company #{company_id}",
            }
        ]

        company_automation_tasks.sort(key=lambda item: (item.get("name") or "").lower())

        try:
            slot_tasks = (
                tasks
                if show_inactive_tasks
                else await scheduled_tasks_repo.list_tasks(include_inactive=True)
            )
        except Exception:  # pragma: no cover - fall back to the active list
            slot_tasks = tasks
        automation_command_default_crons = scheduled_task_slots.command_default_crons(
            slot_tasks
        )

    # Fetch recurring invoice items for the company
    recurring_invoice_items = []
    if is_super_admin:
        try:
            items = await recurring_items_repo.list_company_recurring_invoice_items(
                company_id
            )
        except RuntimeError as exc:  # pragma: no cover - defensive guard for tests
            if "Database pool not initialised" in str(exc):
                items = []
            else:
                raise
        try:
            from app.services import recurring_item_conversion

            convertible = await recurring_item_conversion.list_convertible_items(
                company_id, items
            )
        except Exception as exc:  # pragma: no cover - conversion is optional UI
            from app.core.logging import log_error

            log_error("Failed to check recurring items for subscription conversion", error=str(exc))
            convertible = {}
        for item in items:
            serialised = _main()._serialise_mapping(item)
            match = convertible.get(int(item["id"])) if item.get("id") is not None else None
            if match:
                serialised["subscription_product_name"] = match["product_name"]
            recurring_invoice_items.append(serialised)

    # Fetch billing contacts for the company
    billing_contacts = []
    company_staff = []
    if is_super_admin:
        try:
            billing_contacts = (
                await billing_contacts_repo.list_billing_contacts_for_company(
                    company_id
                )
            )
        except RuntimeError as exc:  # pragma: no cover - defensive guard for tests
            if "Database pool not initialised" in str(exc):
                billing_contacts = []
            else:
                raise
        # Get all staff for this company for the dropdown
        try:
            company_staff = _sorted_by_email(await staff_repo.list_staff(company_id))
        except RuntimeError as exc:  # pragma: no cover - defensive guard for tests
            if "Database pool not initialised" in str(exc):
                company_staff = []
            else:
                raise

    # Fetch Microsoft 365 credentials for the company
    m365_credential_view: dict[str, Any] | None = None
    m365_connection_health: dict[str, Any] | None = None
    if is_super_admin:
        try:
            from app.repositories import m365_connections as m365_connection_repo
            from app.services.m365_connection_health import build_connection_health

            m365_creds = await m365_service.get_credentials(company_id)
            if m365_creds:
                expires = m365_creds.get("token_expires_at")
                if isinstance(expires, datetime):
                    expires_display = expires.replace(tzinfo=timezone.utc).isoformat()
                elif expires:
                    expires_display = str(expires)
                else:
                    expires_display = None
                m365_credential_view = {
                    "tenant_id": m365_creds.get("tenant_id"),
                    "client_id": m365_creds.get("client_id"),
                    "token_expires_at": expires_display,
                }
            m365_connection_health = build_connection_health(
                m365_creds,
                active=await m365_connection_repo.get_active(company_id),
                pending=await m365_connection_repo.get_pending(company_id),
                permission_results=await m365_service.get_last_enterprise_app_permissions(company_id),
            )
        except RuntimeError as exc:  # pragma: no cover - defensive guard for tests
            if "Database pool not initialised" in str(exc):
                pass
            else:
                raise

    staff_field_config: list[dict[str, Any]] = []
    staff_custom_field_definitions: list[dict[str, Any]] = []
    if is_super_admin:
        staff_field_config = (
            await staff_field_config_service.load_effective_company_staff_fields(
                company_id
            )
        )
        staff_custom_field_definitions = (
            await staff_custom_fields_repo.list_company_owned_definitions(company_id)
        )

    tray_context: dict[str, Any] = {
        "tray_tokens": [], "tokens": [], "company_questions": [], "global_questions": [],
    }
    if is_super_admin:
        try:
            tray_context.update(await _company_tray_settings_context(company_id, request))
        except RuntimeError as exc:  # pragma: no cover - defensive guard for tests
            if "Database pool not initialised" not in str(exc):
                raise

    from app.repositories import company_job_title_access as job_title_access_repo
    job_title_rules = await job_title_access_repo.list_rules(company_id) if is_super_admin else []
    company_job_titles = await staff_repo.list_company_job_titles(company_id) if is_super_admin else []
    title_labels = {title.lower(): title for title in company_job_titles}
    for rule in job_title_rules:
        title_labels.setdefault(rule["job_title"], rule["job_title"])
    job_titles = sorted(title_labels.values(), key=str.lower)

    assign_form = {
        "company_id": assign_company_id,
        "user_id": assign_user_id,
        "user_value": assign_user_value,
        "job_title": str(assign_values.get("job_title") or ""),
        "role_id": assign_role_id,
        "staff_permission": assign_staff_permission,
        "can_manage_staff": assign_can_manage_staff,
        "permissions": assign_permissions,
    }

    trello_oauth = await _build_trello_oauth_context(company_record)

    extra = {
        "title": f"Edit {company_record.get('name') or 'company'}",
        "company": company_record,
        "form_data": form_data,
        "trello_oauth": trello_oauth,
        "managed_companies": managed_companies,
        "is_super_admin": is_super_admin,
        "assignments": assignments,
        "permission_columns": _COMPANY_PERMISSION_COLUMNS,
        "staff_permission_options": _STAFF_PERMISSION_OPTIONS,
        "role_options": role_options,
        "success_message": success_message,
        "error_message": error_message,
        "email_domain_preview": preview_domains,
        "assign_form": assign_form,
        "job_titles": job_titles,
        "job_title_rules": job_title_rules,
        "company_user_options": company_user_options,
        "assign_user_options": assign_user_options,
        "company_automation_tasks": company_automation_tasks,
        "automation_command_default_crons": automation_command_default_crons,
        "automation_command_options": automation_command_options,
        "automation_company_options": automation_company_options,
        "recurring_invoice_items": recurring_invoice_items,
        "billing_contacts": billing_contacts,
        "company_staff": company_staff,
        "show_inactive_tasks": show_inactive_tasks,
        "m365_credential": m365_credential_view,
        "m365_has_credentials": m365_credential_view is not None,
        "m365_connection_health": m365_connection_health,
        "m365_admin_credentials_configured": bool(
            all(await _main()._get_m365_admin_credentials(company_id))
        ),
        "staff_field_config": staff_field_config,
        "staff_custom_field_definitions": staff_custom_field_definitions,
        **tray_context,
        "chocolatey_sources": choco_sources,
        "chocolatey_sources_error": choco_sources_error,
        "company_variables": company_variables,
        "company_addresses": company_addresses,
        "company_phone_numbers": company_phone_numbers,
        "company_logos": company_logos,
        "company_icon_search": await company_logos_repo.get_icon_search(company_id),
        "company_sla": await __import__("app.repositories.slas", fromlist=["slas"]).get_for_company(company_id),
        "sla_templates": await __import__("app.repositories.slas", fromlist=["slas"]).list_templates(),
    }
    # Tags belong to the tags pack; the section disappears with it.
    extra["company_tags"] = None
    if _main()._feature_pack_available("tags"):
        from app.features.tags import routes as tags_routes

        try:
            extra["company_tags"] = await tags_routes.company_tags_context(company_id, can_edit=bool(is_super_admin))
        except RuntimeError as exc:  # pragma: no cover - defensive guard for tests
            if "Database pool not initialised" not in str(exc):
                raise
    extra.update(
        {
            "sso_mode": "off",
            "sso_tenant_connected": False,
            "sso_members": [],
            "sso_linked_count": 0,
            "sso_can_manage": False,
        }
    )
    try:
        extra.update(
            await _company_sso_context(
                user,
                company_id,
                managed_company_ids={int(company["id"]) for company in managed_companies},
            )
        )
    except Exception as exc:  # pragma: no cover - SSO must not break the page
        from app.core.logging import log_error

        log_error("Failed to load company Microsoft sign-in", company_id=company_id, error=str(exc))
    from .business_hours_handlers import company_edit_context

    try:
        extra.update(await company_edit_context(company_id))
    except Exception as exc:  # pragma: no cover - business hours must not break the page
        from app.core.logging import log_error

        log_error("Failed to load company business hours", company_id=company_id, error=str(exc))

    if user.get("is_super_admin") or company_record.get("pending_approval"):
        from app.repositories import client_onboarding as client_onboarding_repo

        extra["client_onboarding"] = await client_onboarding_repo.get_by_company_id(company_id)
        if company_record.get("pending_approval"):
            extra["client_onboarding_sites"] = await client_onboarding_repo.list_site_profiles(company_id)

    response = await _main()._render_template(
        "admin/company_edit.html", request, user, extra=extra
    )
    response.status_code = status_code
    return response


async def admin_save_company_sla(company_id: int, request: Request):
    from app.repositories import slas as sla_repo
    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    form = await request.form()
    try:
        template_id = int(form.get("templateId") or 0)
    except (TypeError, ValueError):
        template_id = 0
    templates = await sla_repo.list_templates()
    if template_id not in {int(template["id"]) for template in templates}:
        return _main()._company_edit_redirect(company_id=company_id, error="Select a valid SLA template.")
    await sla_repo.assign_to_company(company_id, template_id)
    return _main()._company_edit_redirect(company_id=company_id, success="SLA template applied.")


async def admin_sla_templates_page(request: Request):
    from app.repositories import slas as sla_repo
    user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    return await _main()._render_template(
        "admin/sla_templates.html", request, user,
        extra={"title": "SLA templates", "sla_templates": await sla_repo.list_templates()},
    )


async def admin_create_sla_template(request: Request):
    from app.repositories import slas as sla_repo
    _, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    form = await request.form()
    name = str(form.get("name") or "").strip()
    description = str(form.get("description") or "").strip()
    targets = []
    seen_priorities: set[str] = set()
    priorities = form.getlist("priority")
    responses = form.getlist("responseMinutes")
    resolutions = form.getlist("resolutionMinutes")
    if not (len(priorities) == len(responses) == len(resolutions)):
        priorities = []
    for priority_value, response_value, resolution_value in zip(
        priorities, responses, resolutions
    ):
        priority = str(priority_value or "").strip().lower()
        try:
            response = int(response_value or 0)
            resolution = int(resolution_value or 0)
        except (TypeError, ValueError):
            return RedirectResponse("/admin/sla-templates?error=invalid", status_code=303)
        if (
            not priority
            or len(priority) > 32
            or priority in seen_priorities
            or response < 1
            or resolution < response
        ):
            return RedirectResponse("/admin/sla-templates?error=invalid", status_code=303)
        seen_priorities.add(priority)
        targets.append((priority, response, resolution))
    if not name or not targets:
        return RedirectResponse("/admin/sla-templates?error=invalid", status_code=303)
    pause_statuses: list[str] = []
    seen_statuses: set[str] = set()
    for raw_status in form.getlist("pauseStatus"):
        pause_status = str(raw_status or "").strip().lower()
        if pause_status and len(pause_status) <= 64 and pause_status not in seen_statuses:
            pause_statuses.append(pause_status)
            seen_statuses.add(pause_status)
    for terminal_status in ("resolved", "closed"):
        if terminal_status not in seen_statuses:
            pause_statuses.append(terminal_status)
    await sla_repo.create_template(
        name=name, description=description, enabled=form.get("enabled") is not None,
        targets=targets, pause_statuses=pause_statuses,
        business_hours_only=form.get("businessHoursOnly") is not None,
    )
    return RedirectResponse("/admin/sla-templates", status_code=303)


async def admin_update_sla_template_business_hours(template_id: int, request: Request):
    from app.repositories import slas as sla_repo
    _, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    form = await request.form()
    await sla_repo.set_business_hours_only(template_id, form.get("businessHoursOnly") is not None)
    return RedirectResponse("/admin/sla-templates", status_code=303)


async def admin_delete_company_sla(company_id: int, request: Request):
    from app.repositories import slas as sla_repo
    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    await sla_repo.delete_for_company(company_id)
    return _main()._company_edit_redirect(company_id=company_id, success="Service level agreement removed.")


def _parse_custom_field_options(options_text: str) -> list[dict[str, str]]:
    options: list[dict[str, str]] = []
    for part in (options_text or "").split(","):
        item = part.strip()
        if not item:
            continue
        m365_upn = ""
        if "|" in item:
            item, m365_upn = item.split("|", 1)
            item = item.strip()
            m365_upn = m365_upn.strip().lower()
        if ":" in item:
            value_part, label_part = item.split(":", 1)
            value = value_part.strip()
            label = label_part.strip() or value
        else:
            value = item
            label = item
        if not value:
            continue
        options.append({"value": value, "label": label, "m365_upn": m365_upn})
    return options


def _custom_field_options_from_form(form: Any) -> list[dict[str, str]]:
    """Read custom field options from a submitted form.

    The admin editor posts ``options_json`` (a JSON list of
    ``{value, label, m365_upn}`` objects) so option text can safely contain
    commas, colons and pipes. The legacy delimited ``options`` string is still
    accepted for older clients.
    """
    raw_json = str(form.get("options_json") or "").strip()
    if raw_json:
        try:
            parsed = json.loads(raw_json)
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, list):
            options: list[dict[str, str]] = []
            seen: set[str] = set()
            for entry in parsed:
                if not isinstance(entry, dict):
                    continue
                value = str(entry.get("value") or "").strip()
                label = str(entry.get("label") or "").strip()
                if not value:
                    value = label
                if not value or value.lower() in seen:
                    continue
                seen.add(value.lower())
                options.append(
                    {
                        "value": value,
                        "label": label or value,
                        "m365_upn": str(entry.get("m365_upn") or "").strip().lower(),
                    }
                )
            return options
    return _parse_custom_field_options(str(form.get("options") or ""))


def _parse_staff_custom_field_condition(
    *,
    parent_name_value: str,
    operator_value: str,
    condition_value: str,
) -> tuple[str | None, str | None, str | None]:
    parent_name = str(parent_name_value or "").strip().lower().replace(" ", "_")
    operator = str(operator_value or "").strip().lower()
    normalized_condition_value = str(condition_value or "").strip()
    if not parent_name:
        return None, None, None
    if operator not in {
        "equals",
        "not_equals",
        "one_of",
        "is_checked",
        "is_not_checked",
        "select_map",
    }:
        operator = "equals"
    if operator == "select_map":
        if normalized_condition_value.startswith("{"):
            try:
                parsed_map = json.loads(normalized_condition_value)
            except (TypeError, ValueError):
                return parent_name, operator, normalized_condition_value or None
            if isinstance(parsed_map, dict):
                return (
                    parent_name,
                    operator,
                    json.dumps(parsed_map, separators=(",", ":")),
                )
        return parent_name, operator, normalized_condition_value or None
    if operator in {"is_checked", "is_not_checked"}:
        normalized_condition_value = None
    if operator in {"equals", "not_equals"} and not normalized_condition_value:
        fallback_operator = "is_checked" if operator == "equals" else "is_not_checked"
        return parent_name, fallback_operator, None
    return parent_name, operator, normalized_condition_value or None


def _normalize_staff_custom_field_visibility(value: Any) -> str | None:
    entries: list[str] = []
    seen: set[str] = set()
    for part in str(value or "").replace(";", ",").split(","):
        item = part.strip()
        if not item:
            continue
        key = item.lower()
        if key in seen:
            continue
        seen.add(key)
        entries.append(item)
    return ", ".join(entries) or None


async def _ensure_company_permission(
    request: Request,
    user: dict[str, Any],
    company_id: int,
    *,
    require_admin: bool = False,
    require_staff_manager: bool = False,
) -> None:
    is_super_admin, _, membership_lookup = await _get_company_management_scope(
        request, user
    )
    if is_super_admin:
        return
    membership = membership_lookup.get(company_id)
    if not membership:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Access denied"
        )
    staff_permission = _normalize_staff_access_scope(membership.get("staff_permission"))
    if require_admin and not bool(membership.get("is_admin")):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Access denied"
        )
    if (
        require_staff_manager
        and staff_permission < _STAFF_PERMISSION_ALL
        and not bool(membership.get("can_manage_staff"))
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Access denied"
        )


async def admin_companies_page(
    request: Request,
    company_id: int | None = Query(default=None),
    show_archived: bool = Query(default=False),
):
    current_user, redirect = await _main()._require_authenticated_user(request)
    if redirect:
        return redirect
    return await _render_companies_dashboard(
        request,
        current_user,
        selected_company_id=company_id,
        include_archived=show_archived,
    )


async def admin_company_edit_page(
    company_id: int,
    request: Request,
    show_inactive: bool = Query(default=False),
):
    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    return await _render_company_edit_page(
        request,
        current_user,
        company_id=company_id,
        show_inactive_tasks=show_inactive,
    )


async def admin_create_company_address(company_id: int, request: Request):
    from app.repositories import company_addresses as addresses_repo
    from app.repositories import companies as company_repo

    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    if not await company_repo.get_company_by_id(company_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found")
    form = await request.form()

    def field(name: str, maximum: int) -> str | None:
        value = str(form.get(name) or "").strip()
        return value[:maximum] or None

    values = {
        "label": field("label", 100),
        "street": field("street", 255),
        "city": field("city", 100),
        "state": field("state", 100),
        "postcode": field("postcode", 20),
        "country": field("country", 100),
    }
    if not values["label"] or not values["street"]:
        return _main()._company_edit_redirect(
            company_id=company_id, error="An address label and street address are required."
        )
    try:
        await addresses_repo.create(company_id, **values)
    except Exception as exc:
        if isinstance(exc, aiomysql.IntegrityError) or "UNIQUE constraint" in str(exc):
            return _main()._company_edit_redirect(
                company_id=company_id, error="Address labels must be unique for this company."
            )
        raise
    return _main()._company_edit_redirect(company_id=company_id, success="Address added.")


async def admin_delete_company_address(company_id: int, address_id: int, request: Request):
    from app.repositories import company_addresses as addresses_repo

    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    if not await addresses_repo.delete(company_id, address_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Address not found")
    return _main()._company_edit_redirect(company_id=company_id, success="Address removed.")


async def _company_phone_form_values(request: Request) -> dict[str, str]:
    form = await request.form()
    return {
        "label": str(form.get("label") or "").strip()[:100],
        "phone": str(form.get("phone") or "").strip()[:50],
    }


async def admin_create_company_phone_number(company_id: int, request: Request):
    from app.repositories import companies as company_repo
    from app.repositories import company_phone_numbers as phone_numbers_repo

    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    if not await company_repo.get_company_by_id(company_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found")
    values = await _company_phone_form_values(request)
    if not values["label"] or not values["phone"]:
        return _main()._company_edit_redirect(
            company_id=company_id, error="A phone number needs both a label and a number."
        )
    await phone_numbers_repo.create(company_id, **values)
    return _main()._company_edit_redirect(company_id=company_id, success="Phone number added.")


async def admin_update_company_phone_number(company_id: int, phone_id: int, request: Request):
    from app.repositories import company_phone_numbers as phone_numbers_repo

    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    values = await _company_phone_form_values(request)
    if not values["label"] or not values["phone"]:
        return _main()._company_edit_redirect(
            company_id=company_id, error="A phone number needs both a label and a number."
        )
    if not await phone_numbers_repo.update(company_id, phone_id, **values):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Phone number not found")
    return _main()._company_edit_redirect(company_id=company_id, success="Phone number updated.")


async def admin_delete_company_phone_number(company_id: int, phone_id: int, request: Request):
    from app.repositories import company_phone_numbers as phone_numbers_repo

    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    if not await phone_numbers_repo.delete(company_id, phone_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Phone number not found")
    return _main()._company_edit_redirect(company_id=company_id, success="Phone number removed.")


_LOGO_LABELS = {"banner": "Banner", "icon": "Icon"}


async def _audit_company_logo(action: str, company_id: int, kind: str, request: Request, user: Mapping[str, Any]) -> None:
    from app.services import audit as audit_service

    await audit_service.record(
        action=action, request=request, user_id=int(user["id"]),
        entity_type="company", entity_id=company_id, metadata={"kind": kind},
    )


async def admin_upload_company_logo(company_id: int, kind: str, request: Request):
    from app.repositories import companies as company_repo
    from app.services import company_logos as company_logos_service

    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    if kind not in _LOGO_LABELS or not await company_repo.get_company_by_id(company_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found")
    image = (await request.form()).get("image")
    if not getattr(image, "filename", None):
        return _main()._company_edit_redirect(company_id=company_id, error="Choose an image to upload.")
    try:
        await company_logos_service.save_logo(company_id, kind, image, user_id=int(current_user["id"]))
    except HTTPException as exc:
        return _main()._company_edit_redirect(company_id=company_id, error=str(exc.detail))
    await _audit_company_logo("company.logo.upload", company_id, kind, request, current_user)
    return _main()._company_edit_redirect(company_id=company_id, success=f"{_LOGO_LABELS[kind]} saved.")


async def admin_find_company_icon(company_id: int, request: Request):
    from app.repositories import companies as company_repo
    from app.services import company_icon_finder

    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    if not await company_repo.get_company_by_id(company_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found")
    result = await company_icon_finder.find_icon(company_id, force=True)
    message = company_icon_finder.MESSAGES[result]
    if result != "found":
        return _main()._company_edit_redirect(company_id=company_id, error=message)
    await _audit_company_logo("company.logo.find", company_id, "icon", request, current_user)
    return _main()._company_edit_redirect(company_id=company_id, success=message)


async def admin_delete_company_logo(company_id: int, kind: str, request: Request):
    from app.services import company_logos as company_logos_service

    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    if not await company_logos_service.remove_logo(company_id, kind):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Logo not found")
    await _audit_company_logo("company.logo.delete", company_id, kind, request, current_user)
    return _main()._company_edit_redirect(company_id=company_id, success=f"{_LOGO_LABELS[kind]} removed.")


async def admin_create_company_variable(company_id: int, request: Request):
    from app.repositories import company_variables as company_variables_repo

    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    form = await request.form()
    name = str(form.get("name") or "").strip().upper()
    value = str(form.get("value") or "").strip()
    if not re.fullmatch(r"[A-Z][A-Z0-9_]{0,99}", name):
        return _main()._company_edit_redirect(
            company_id=company_id,
            error="Variable names must start with a letter and contain only letters, numbers, and underscores.",
        )
    try:
        variable_id = await company_variables_repo.create_definition(name)
    except Exception:
        return _main()._company_edit_redirect(
            company_id=company_id, error=f"Company variable {name} already exists."
        )
    await company_variables_repo.set_value(company_id, variable_id, value)
    return _main()._company_edit_redirect(
        company_id=company_id, success=f"Company variable {name} created."
    )


async def admin_update_company_variables(company_id: int, request: Request):
    from app.repositories import company_variables as company_variables_repo

    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    form = await request.form()
    definitions = await company_variables_repo.list_for_company(company_id)
    for definition in definitions:
        variable_id = int(definition["id"])
        await company_variables_repo.set_value(
            company_id, variable_id, str(form.get(f"variable_{variable_id}") or "").strip()
        )
    return _main()._company_edit_redirect(
        company_id=company_id, success="Company variable values updated."
    )


async def admin_create_company(request: Request):
    from app.core.logging import log_error
    from app.repositories import companies as company_repo
    from app.services import company_domains, company_icon_finder

    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    form = await request.form()
    name = company_repo.plain_text_company_name(form.get("name", ""))
    syncro_company_id = str(form.get("syncroCompanyId", "")).strip() or None
    tactical_client_id = str(form.get("tacticalClientId", "")).strip() or None
    xero_id = str(form.get("xeroId", "")).strip() or None
    hudu_id = str(form.get("huduId", "")).strip() or None
    huntress_organization_id = (
        str(form.get("huntressOrganizationId", "")).strip() or None
    )
    is_vip = _main()._parse_bool(form.get("isVip"))
    raw_email_domains = form.get("emailDomains")
    try:
        email_domains = company_domains.parse_email_domain_text(
            str(raw_email_domains) if raw_email_domains is not None else ""
        )
    except company_domains.EmailDomainError as exc:
        return await _render_companies_dashboard(
            request,
            current_user,
            error_message=str(exc),
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    if not name:
        return await _render_companies_dashboard(
            request,
            current_user,
            error_message="Enter a company name.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    payload: dict[str, Any] = {
        "name": name,
        "is_vip": 1 if is_vip else 0,
        "email_domains": email_domains,
    }
    if syncro_company_id:
        payload["syncro_company_id"] = syncro_company_id
    if xero_id:
        payload["xero_id"] = xero_id
    if tactical_client_id:
        payload["tacticalrmm_client_id"] = tactical_client_id
    if hudu_id:
        payload["hudu_id"] = hudu_id
    if huntress_organization_id:
        payload["huntress_organization_id"] = huntress_organization_id
    try:
        created = await company_repo.create_company(**payload)
    except Exception as exc:  # pragma: no cover - defensive logging
        log_error("Failed to create company", error=str(exc))
        return await _render_companies_dashboard(
            request,
            current_user,
            error_message="Unable to create company. Please try again.",
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )
    company_icon_finder.request_search(int(created["id"]))
    return _main()._companies_redirect(
        company_id=created.get("id"),
        success=f"Company {created.get('name')} created.",
    )


async def admin_assign_user_to_company(request: Request):
    from app.repositories import companies as company_repo
    from app.repositories import company_memberships as membership_repo
    from app.repositories import pending_staff_access as pending_staff_access_repo
    from app.repositories import roles as role_repo
    from app.repositories import staff as staff_repo
    from app.repositories import user_companies as user_company_repo
    from app.repositories import users as user_repo

    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    form = await request.form()
    form_keys = set(form.keys())
    user_id_raw = form.get("userId") or form.get("user_id")
    company_id_raw = form.get("companyId") or form.get("company_id")
    source_company_raw = form.get("sourceCompanyId") or form.get("source_company_id")
    job_title = str(form.get("jobTitle") or "").strip()
    role_raw = form.get("roleId") or form.get("role_id")
    staff_permission_raw = form.get("staffPermission") or form.get("staff_permission")

    assign_form_state: dict[str, Any] = {
        "company_id": source_company_raw or company_id_raw,
        "user_value": user_id_raw,
        "job_title": job_title,
        "user_id": None,
        "role_id": role_raw,
        "staff_permission": staff_permission_raw,
        "can_manage_staff": "can_manage_staff" in form_keys,
    }
    for column in _COMPANY_PERMISSION_COLUMNS:
        field = column.get("field")
        if field:
            assign_form_state[field] = field in form_keys

    resolved_company_id: int | None = None
    for raw_value in (source_company_raw, company_id_raw):
        if raw_value is None:
            continue
        try:
            resolved_company_id = int(raw_value)
            break
        except (TypeError, ValueError):
            continue

    async def _assign_error(message: str, status_code: int):
        if resolved_company_id is None:
            return _main()._companies_redirect(error=message)
        return await _render_company_edit_page(
            request,
            current_user,
            company_id=resolved_company_id,
            assign_form_values=assign_form_state,
            error_message=message,
            status_code=status_code,
        )

    if resolved_company_id is None:
        return await _assign_error(
            "Select a user or a job title.", status.HTTP_400_BAD_REQUEST
        )

    company_id = resolved_company_id
    assign_form_state["company_id"] = company_id

    if job_title:
        from app.repositories import company_job_title_access as job_title_access_repo
        from app.services import audit as audit_service

        if user_id_raw:
            return await _assign_error("Select either a user or a job title, not both.", status.HTTP_400_BAD_REQUEST)
        if not await company_repo.get_company_by_id(company_id):
            return await _assign_error("Company not found.", status.HTTP_404_NOT_FOUND)
        previous_rules = await job_title_access_repo.list_rules(company_id)
        previous = next((rule for rule in previous_rules if rule["job_title"] == job_title.lower()), None)
        if form.get("removeJobTitle") == "1":
            await job_title_access_repo.delete_rule(company_id, job_title)
            new_value = None
        else:
            available_titles = {title.lower() for title in await staff_repo.list_company_job_titles(company_id)}
            if len(job_title) > 255 or (job_title.lower() not in available_titles and previous is None):
                return await _assign_error("Select a job title from this company's staff.", status.HTTP_400_BAD_REQUEST)
            try:
                role_id = int(role_raw) if role_raw else None
            except (TypeError, ValueError):
                role_id = None
            role = await role_repo.get_role_by_id(role_id) if role_id else None
            if not role:
                return await _assign_error("Select a valid membership role for this job title.", status.HTTP_400_BAD_REQUEST)
            new_value = {"company_id": company_id, "job_title": job_title.lower(), "role_id": role_id,
                         "staff_permission": _normalize_staff_access_scope(staff_permission_raw)}
            await job_title_access_repo.save_rule(**new_value)
        await audit_service.log_action(
            action="company.job_title_access_changed", user_id=current_user.get("id"),
            entity_type="company", entity_id=company_id, previous_value=previous,
            new_value=new_value, request=request,
        )
        return _main()._company_edit_redirect(company_id=company_id, success="Job title access rule removed." if new_value is None else "Job title access rule saved.")

    user_identifier = (user_id_raw or "").strip()
    parsed_user_id: int | None = None
    user_record: dict[str, Any] | None = None
    staff_record: dict[str, Any] | None = None
    existing_assignment: dict[str, Any] | None = None
    staff_selection_id = _main()._parse_staff_selection(user_identifier)
    if staff_selection_id is not None:
        staff_record = await staff_repo.get_staff_by_id(staff_selection_id)
        if not staff_record:
            return await _assign_error(
                "Selected staff member could not be found.",
                status.HTTP_404_NOT_FOUND,
            )
        email = (staff_record.get("email") or "").strip()
        if not email:
            return await _assign_error(
                "Selected staff member does not have an email address.",
                status.HTTP_400_BAD_REQUEST,
            )
        staff_company_raw = staff_record.get("company_id")
        try:
            staff_company_id = int(staff_company_raw)
        except (TypeError, ValueError):
            staff_company_id = None
        if staff_company_id is not None and staff_company_id != company_id:
            return await _assign_error(
                "Selected staff member belongs to a different company.",
                status.HTTP_400_BAD_REQUEST,
            )

        user_record = await user_repo.get_user_by_email(email)
        if user_record and int(user_record.get("company_id") or 0) == company_id:
            parsed_user_id = int(user_record.get("id"))
            existing_assignment = await user_company_repo.get_user_company(
                parsed_user_id, company_id
            )
        else:
            staff_permission = _normalize_staff_access_scope(staff_permission_raw)

            permission_values: dict[str, bool] = {}
            for column in _COMPANY_PERMISSION_COLUMNS:
                field = column.get("field")
                if not field:
                    continue
                permission_values[field] = (
                    _main()._parse_bool(form.get(field))
                    if field in form_keys
                    else False
                )

            if "can_manage_staff" in form_keys:
                can_manage_staff_value = _main()._parse_bool(
                    form.get("can_manage_staff")
                )
            else:
                can_manage_staff_value = False

            role_id_value: int | None = None
            if role_raw:
                try:
                    role_id_value = int(role_raw)
                except (TypeError, ValueError):
                    return await _assign_error(
                        "Select a valid role for the membership.",
                        status.HTTP_400_BAD_REQUEST,
                    )
                role_record = await role_repo.get_role_by_id(role_id_value)
                if not role_record:
                    return await _assign_error(
                        "Selected role could not be found.",
                        status.HTTP_404_NOT_FOUND,
                    )

            await pending_staff_access_repo.upsert_assignment(
                staff_id=int(staff_record.get("id")),
                company_id=company_id,
                staff_permission=staff_permission,
                can_manage_staff=can_manage_staff_value,
                can_manage_licenses=permission_values.get("can_manage_licenses", False),
                can_manage_assets=permission_values.get("can_manage_assets", False),
                can_manage_invoices=permission_values.get("can_manage_invoices", False),
                can_manage_office_groups=permission_values.get(
                    "can_manage_office_groups", False
                ),
                can_manage_issues=permission_values.get("can_manage_issues", False),
                can_order_licenses=permission_values.get("can_order_licenses", False),
                can_access_shop=permission_values.get("can_access_shop", False),
                can_access_cart=permission_values.get("can_access_cart", False),
                can_access_orders=permission_values.get("can_access_orders", False),
                can_access_quotes=permission_values.get("can_access_quotes", False),
                can_access_forms=permission_values.get("can_access_forms", False),
                is_admin=permission_values.get("is_admin", False),
                role_id=role_id_value,
            )

            success_message = f"Saved pending access for {email}. Permissions will activate after sign-up."
            return _main()._company_edit_redirect(
                company_id=company_id,
                success=success_message,
            )
    else:
        try:
            parsed_user_id = int(user_identifier)
        except (TypeError, ValueError):
            return await _assign_error(
                "Select a user or a job title.", status.HTTP_400_BAD_REQUEST
            )

    assign_form_state["user_id"] = parsed_user_id
    if not assign_form_state.get("user_value"):
        assign_form_state["user_value"] = user_identifier

    if user_record is None and parsed_user_id is not None:
        user_record = await user_repo.get_user_by_id(parsed_user_id)
    company_record = await company_repo.get_company_by_id(company_id)
    if not user_record or not company_record:
        return await _assign_error(
            "User or company not found.", status.HTTP_404_NOT_FOUND
        )

    if existing_assignment is None and parsed_user_id is not None:
        existing_assignment = await user_company_repo.get_user_company(
            parsed_user_id, company_id
        )

    staff_permission = _normalize_staff_access_scope(staff_permission_raw)
    assign_form_state["staff_permission"] = staff_permission

    permission_values: dict[str, bool] = {}
    for column in _COMPANY_PERMISSION_COLUMNS:
        field = column.get("field")
        if not field:
            continue
        if field in form_keys:
            permission_values[field] = _main()._parse_bool(form.get(field))
        elif existing_assignment is not None:
            permission_values[field] = bool(existing_assignment.get(field, False))
        else:
            permission_values[field] = False
        assign_form_state[field] = permission_values[field]

    if "can_manage_staff" in form_keys:
        can_manage_staff = _main()._parse_bool(form.get("can_manage_staff"))
    elif existing_assignment is not None:
        can_manage_staff = bool(existing_assignment.get("can_manage_staff", False))
    else:
        can_manage_staff = False
    assign_form_state["can_manage_staff"] = can_manage_staff

    assign_kwargs: dict[str, Any] = {
        "user_id": parsed_user_id,
        "company_id": company_id,
        "staff_permission": staff_permission,
        "can_manage_staff": can_manage_staff,
    }
    for field, value in permission_values.items():
        assign_kwargs[field] = value

    await user_company_repo.assign_user_to_company(**assign_kwargs)

    if staff_record and staff_record.get("id") is not None:
        try:
            staff_id_int = int(staff_record.get("id"))
        except (TypeError, ValueError):
            staff_id_int = None
        if staff_id_int is not None:
            await pending_staff_access_repo.delete_assignment(
                staff_id=staff_id_int, company_id=company_id
            )

    if role_raw:
        try:
            role_id = int(role_raw)
        except (TypeError, ValueError):
            return await _assign_error(
                "Select a valid role for the membership.",
                status.HTTP_400_BAD_REQUEST,
            )
        assign_form_state["role_id"] = role_id
        role_record = await role_repo.get_role_by_id(role_id)
        if not role_record:
            return await _assign_error(
                "Selected role could not be found.",
                status.HTTP_404_NOT_FOUND,
            )
        membership = await membership_repo.get_membership_by_company_user(
            company_id, parsed_user_id
        )
        if membership:
            membership_id = membership.get("id")
            if membership_id is not None and membership.get("role_id") != role_id:
                await membership_repo.update_membership(
                    int(membership_id), role_id=role_id
                )

    return _main()._company_edit_redirect(
        company_id=company_id,
        success=(
            f"Updated access for {user_record.get('email')} at {company_record.get('name')}"
        ),
    )


async def admin_update_company(company_id: int, request: Request):
    from app.core.logging import log_error, log_info
    from app.repositories import companies as company_repo
    from app.repositories import scheduled_tasks as scheduled_tasks_repo
    from app.services import company_domains, company_icon_finder
    from app.services.scheduler import scheduler_service

    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    form = await request.form()
    name = company_repo.plain_text_company_name(form.get("name", ""))
    syncro_company_raw = str(form.get("syncroCompanyId", "")).strip()
    tactical_client_raw = str(form.get("tacticalClientId", "")).strip()
    xero_id_raw = str(form.get("xeroId", "")).strip()
    invoice_due_days_raw = str(form.get("invoiceDueDays", "")).strip()
    hudu_id_raw = str(form.get("huduId", "")).strip()
    huntress_organization_id_raw = str(form.get("huntressOrganizationId", "")).strip()
    huntress_sat_account_id_raw = str(form.get("huntressSatAccountId", "")).strip()
    trello_board_id_raw = str(form.get("trelloBoardId", "")).strip()
    trello_api_key_raw = str(form.get("trelloApiKey", "")).strip()
    trello_token_raw = str(form.get("trelloToken", "")).strip()
    is_vip = _main()._parse_bool(form.get("isVip"))
    invoice_prepay_enabled = bool(form.get("invoicePrepay"))
    invoice_postpay_enabled = bool(form.get("invoicePostpay"))
    stripe_enabled = bool(form.get("stripeEnabled"))
    xero_auto_send_subscription_invoices = bool(form.get("xeroAutoSendSubscriptionInvoices"))
    xero_auto_send_product_invoices = bool(form.get("xeroAutoSendProductInvoices"))
    require_po = bool(form.get("requirePo"))
    offboarding_email_forwarding_enabled = bool(
        form.get("offboardingEmailForwardingEnabled")
    )
    default_ticket_replies_billable = bool(form.get("defaultTicketRepliesBillable"))
    onedrive_export_selection_raw = str(form.get("onedriveExportSite") or "").strip()
    onedrive_export_site_id_raw = ""
    onedrive_export_drive_id_raw = ""
    onedrive_export_site_name_raw = ""
    if onedrive_export_selection_raw:
        try:
            selection_data = json.loads(onedrive_export_selection_raw)
        except json.JSONDecodeError:
            selection_data = {}
        if isinstance(selection_data, dict):
            onedrive_export_site_id_raw = str(
                selection_data.get("site_id") or ""
            ).strip()
            onedrive_export_drive_id_raw = str(
                selection_data.get("drive_id") or ""
            ).strip()
            onedrive_export_site_name_raw = str(
                selection_data.get("site_name") or ""
            ).strip()[:255]
    _selected_methods = [
        m
        for m, enabled in [
            ("invoice_prepay", invoice_prepay_enabled),
            ("invoice_postpay", invoice_postpay_enabled),
            ("stripe", stripe_enabled),
        ]
        if enabled
    ]
    payment_method = (
        ",".join(_selected_methods) if _selected_methods else "invoice_prepay"
    )
    raw_email_domains = form.get("emailDomains")
    email_domains_text = str(raw_email_domains) if raw_email_domains is not None else ""
    phone_raw = str(form.get("phone", "")).strip()
    existing = await company_repo.get_company_by_id(company_id)
    if not existing:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Company not found"
        )
    # A disabled integration's ID field is not on the form; keep the stored
    # link instead of clearing it, so re-enabling the module finds it intact.
    def _kept_external_id(form_key: str, column: str, submitted: str) -> str:
        if form_key in form:
            return submitted
        return str(existing.get(column) or "").strip()

    syncro_company_raw = _kept_external_id("syncroCompanyId", "syncro_company_id", syncro_company_raw)
    tactical_client_raw = _kept_external_id("tacticalClientId", "tacticalrmm_client_id", tactical_client_raw)
    xero_id_raw = _kept_external_id("xeroId", "xero_id", xero_id_raw)
    hudu_id_raw = _kept_external_id("huduId", "hudu_id", hudu_id_raw)
    huntress_organization_id_raw = _kept_external_id(
        "huntressOrganizationId", "huntress_organization_id", huntress_organization_id_raw
    )
    huntress_sat_account_id_raw = _kept_external_id(
        "huntressSatAccountId", "huntress_sat_account_id", huntress_sat_account_id_raw
    )
    trello_board_id_raw = _kept_external_id("trelloBoardId", "trello_board_id", trello_board_id_raw)
    if "onedriveExportSite" not in form:
        onedrive_export_site_id_raw = str(
            existing.get("onedrive_export_site_id") or ""
        ).strip()
        onedrive_export_drive_id_raw = str(
            existing.get("onedrive_export_drive_id") or ""
        ).strip()
        onedrive_export_site_name_raw = str(
            existing.get("onedrive_export_site_name") or ""
        ).strip()[:255]
    form_values = {
        "name": name,
        "syncro_company_id": syncro_company_raw,
        "tacticalrmm_client_id": tactical_client_raw,
        "xero_id": xero_id_raw,
        "invoice_due_days": invoice_due_days_raw,
        "hudu_id": hudu_id_raw,
        "huntress_organization_id": huntress_organization_id_raw,
        "huntress_sat_account_id": huntress_sat_account_id_raw,
        "trello_board_id": trello_board_id_raw,
        "trello_api_key": trello_api_key_raw or existing.get("trello_api_key"),
        "trello_token": trello_token_raw or existing.get("trello_token"),
        "email_domains": email_domains_text,
        "phone": phone_raw,
        "is_vip": is_vip,
        "payment_method": payment_method,
        "xero_auto_send_subscription_invoices": xero_auto_send_subscription_invoices,
        "xero_auto_send_product_invoices": xero_auto_send_product_invoices,
        "require_po": require_po,
        "offboarding_email_forwarding_enabled": offboarding_email_forwarding_enabled,
        "default_ticket_replies_billable": default_ticket_replies_billable,
        "onedrive_export_site_id": onedrive_export_site_id_raw,
        "onedrive_export_drive_id": onedrive_export_drive_id_raw,
        "onedrive_export_site_name": onedrive_export_site_name_raw,
    }
    try:
        email_domains = company_domains.parse_email_domain_text(email_domains_text)
    except company_domains.EmailDomainError as exc:
        return await _render_company_edit_page(
            request,
            current_user,
            company_id=company_id,
            form_values=form_values,
            error_message=str(exc),
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    if not name:
        return await _render_company_edit_page(
            request,
            current_user,
            company_id=company_id,
            form_values=form_values,
            error_message="Enter a company name.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    invoice_due_days: int | None = None
    if invoice_due_days_raw:
        try:
            invoice_due_days = int(invoice_due_days_raw)
        except ValueError:
            invoice_due_days = -1
        if not 0 <= invoice_due_days <= 3650:
            return await _render_company_edit_page(
                request,
                current_user,
                company_id=company_id,
                form_values=form_values,
                error_message="Invoice due days must be between 0 and 3650.",
                status_code=status.HTTP_400_BAD_REQUEST,
            )
    if onedrive_export_selection_raw and (
        not onedrive_export_site_id_raw or not onedrive_export_drive_id_raw
    ):
        return await _render_company_edit_page(
            request,
            current_user,
            company_id=company_id,
            form_values=form_values,
            error_message="Select a valid SharePoint site for OneDrive exports.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    syncro_company_id = syncro_company_raw or None
    tactical_client_id = tactical_client_raw or None
    xero_id = xero_id_raw or None
    hudu_id = hudu_id_raw or None
    huntress_organization_id = huntress_organization_id_raw or None
    huntress_sat_account_id = huntress_sat_account_id_raw or None
    trello_board_id = trello_board_id_raw or None
    trello_api_key: str | None = (
        trello_api_key_raw
        if trello_api_key_raw
        else (existing.get("trello_api_key") or None)
    )
    trello_token: str | None = (
        trello_token_raw if trello_token_raw else (existing.get("trello_token") or None)
    )
    updates: dict[str, Any] = {
        "name": name,
        "is_vip": 1 if is_vip else 0,
        "syncro_company_id": syncro_company_id,
        "tacticalrmm_client_id": tactical_client_id,
        "xero_id": xero_id,
        "invoice_due_days": invoice_due_days,
        "hudu_id": hudu_id,
        "huntress_organization_id": huntress_organization_id,
        "huntress_sat_account_id": huntress_sat_account_id,
        "trello_board_id": trello_board_id,
        "trello_api_key": trello_api_key,
        "trello_token": trello_token,
        "email_domains": email_domains,
        "phone": phone_raw or None,
        "payment_method": payment_method,
        "xero_auto_send_subscription_invoices": 1 if xero_auto_send_subscription_invoices else 0,
        "xero_auto_send_product_invoices": 1 if xero_auto_send_product_invoices else 0,
        "require_po": 1 if require_po else 0,
        "offboarding_email_forwarding_enabled": (
            1 if offboarding_email_forwarding_enabled else 0
        ),
        "default_ticket_replies_billable": (
            1 if default_ticket_replies_billable else 0
        ),
        "onedrive_export_site_id": onedrive_export_site_id_raw or None,
        "onedrive_export_site_name": onedrive_export_site_name_raw or None,
        "onedrive_export_drive_id": onedrive_export_drive_id_raw or None,
    }
    try:
        await company_repo.update_company(company_id, **updates)
    except Exception as exc:  # pragma: no cover - defensive logging
        log_error("Failed to update company", company_id=company_id, error=str(exc))
        error_message = "Unable to update company. Please try again."
        if (
            isinstance(exc, aiomysql.IntegrityError)
            and exc.args
            and exc.args[0] == 1062
        ):
            match = re.search(r"Duplicate entry '([^']+)'", str(exc))
            if match:
                error_message = f"The email domain '{match.group(1)}' is already assigned to another company."
            else:
                error_message = (
                    "One of the email domains is already assigned to another company."
                )
        return await _render_company_edit_page(
            request,
            current_user,
            company_id=company_id,
            form_values=form_values,
            error_message=error_message,
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )
    company_icon_finder.request_search(company_id)
    if huntress_organization_id:
        existing_commands = await scheduled_tasks_repo.get_commands_for_company(
            company_id
        )
        if "sync_huntress" not in existing_commands:
            huntress_task_name = (
                f"{name} - Sync Huntress data" if name else "Sync Huntress data"
            )
            await scheduled_tasks_repo.create_task(
                name=huntress_task_name,
                command="sync_huntress",
                cron=_main()._random_daily_cron(),
                company_id=company_id,
                active=True,
            )
            log_info(
                "Auto-created scheduled task after Huntress organization ID was set",
                command="sync_huntress",
                company_id=company_id,
            )
            asyncio.create_task(scheduler_service.refresh())
    return _main()._company_edit_redirect(
        company_id=company_id,
        success=f"Company {name} updated.",
    )


async def admin_update_company_staff_fields(company_id: int, request: Request):
    from app.repositories import companies as company_repo
    from app.services import staff_field_config as staff_field_config_service

    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    existing = await company_repo.get_company_by_id(company_id)
    if not existing:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Company not found"
        )
    form = await request.form()
    form_data = {str(key): form.get(key) for key in form.keys()}
    await staff_field_config_service.save_company_staff_field_admin_config(
        company_id, form_data
    )
    return _main()._company_edit_redirect(
        company_id=company_id,
        success="Staff intake field configuration updated.",
    )


async def admin_create_company_staff_custom_field(company_id: int, request: Request):
    from app.repositories import companies as company_repo
    from app.repositories import staff_custom_fields as staff_custom_fields_repo

    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    existing = await company_repo.get_company_by_id(company_id)
    if not existing:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Company not found"
        )
    form = await request.form()
    name = str(form.get("name") or "").strip().lower().replace(" ", "_")
    display_name = str(form.get("display_name") or "").strip() or None
    help_text = str(form.get("help_text") or "").strip() or None
    field_type = str(form.get("field_type") or "text").strip().lower()
    field_group = str(form.get("field_group") or "").strip() or None
    try:
        display_order = int(str(form.get("display_order") or "0").strip())
    except ValueError:
        display_order = 0
    condition_parent_name, condition_operator, condition_value = (
        _parse_staff_custom_field_condition(
            parent_name_value=str(form.get("condition_parent_name") or ""),
            operator_value=str(form.get("condition_operator") or ""),
            condition_value=str(form.get("condition_value") or ""),
        )
    )
    visible_to_job_titles = _normalize_staff_custom_field_visibility(
        form.get("visible_to_job_titles")
    )
    visible_to_requester_emails = _normalize_staff_custom_field_visibility(
        form.get("visible_to_requester_emails")
    )
    options = _custom_field_options_from_form(form)
    m365_upn = str(form.get("m365_upn") or "").strip().lower() or None
    if not name:
        return _main()._company_edit_redirect(
            company_id=company_id, error="Custom field name is required."
        )
    if field_type not in {"text", "checkbox", "date", "select", "multiselect"}:
        return _main()._company_edit_redirect(
            company_id=company_id, error="Invalid custom field type."
        )
    await staff_custom_fields_repo.create_company_definition(
        company_id=company_id,
        name=name,
        display_name=display_name,
        help_text=help_text,
        field_type=field_type,
        field_group=field_group,
        display_order=display_order,
        condition_parent_name=condition_parent_name,
        condition_operator=condition_operator,
        condition_value=condition_value,
        visible_to_job_titles=visible_to_job_titles,
        visible_to_requester_emails=visible_to_requester_emails,
        m365_upn=m365_upn,
        options=options,
    )
    return _main()._company_edit_redirect(
        company_id=company_id, success="Staff custom field created."
    )


async def admin_update_company_staff_custom_field(
    company_id: int, definition_id: int, request: Request
):
    from app.repositories import companies as company_repo
    from app.repositories import staff_custom_fields as staff_custom_fields_repo

    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    existing = await company_repo.get_company_by_id(company_id)
    if not existing:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Company not found"
        )
    form = await request.form()
    display_name = str(form.get("display_name") or "").strip() or None
    help_text = str(form.get("help_text") or "").strip() or None
    field_type = str(form.get("field_type") or "text").strip().lower()
    field_group = str(form.get("field_group") or "").strip() or None
    try:
        display_order = int(str(form.get("display_order") or "0").strip())
    except ValueError:
        display_order = 0
    is_active = str(form.get("is_active") or "").lower() in {"1", "true", "on", "yes"}
    condition_parent_name, condition_operator, condition_value = (
        _parse_staff_custom_field_condition(
            parent_name_value=str(form.get("condition_parent_name") or ""),
            operator_value=str(form.get("condition_operator") or ""),
            condition_value=str(form.get("condition_value") or ""),
        )
    )
    visible_to_job_titles = _normalize_staff_custom_field_visibility(
        form.get("visible_to_job_titles")
    )
    visible_to_requester_emails = _normalize_staff_custom_field_visibility(
        form.get("visible_to_requester_emails")
    )
    options = _custom_field_options_from_form(form)
    m365_upn = str(form.get("m365_upn") or "").strip().lower() or None
    await staff_custom_fields_repo.update_company_definition(
        definition_id,
        company_id=company_id,
        display_name=display_name,
        help_text=help_text,
        field_type=field_type,
        field_group=field_group,
        display_order=display_order,
        is_active=is_active,
        condition_parent_name=condition_parent_name,
        condition_operator=condition_operator,
        condition_value=condition_value,
        visible_to_job_titles=visible_to_job_titles,
        visible_to_requester_emails=visible_to_requester_emails,
        m365_upn=m365_upn,
        options=options,
    )
    return _main()._company_edit_redirect(
        company_id=company_id, success="Staff custom field updated."
    )


async def admin_delete_company_staff_custom_field(
    company_id: int, definition_id: int, request: Request
):
    from app.repositories import staff_custom_fields as staff_custom_fields_repo

    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    await staff_custom_fields_repo.delete_company_definition(definition_id, company_id)
    return _main()._company_edit_redirect(
        company_id=company_id, success="Staff custom field deleted."
    )


async def admin_create_company_user(request: Request):
    from app.repositories import user_companies as user_company_repo
    from app.repositories import users as user_repo
    from app.services import staff_access as staff_access_service

    current_user, redirect = await _main()._require_authenticated_user(request)
    if redirect:
        return redirect
    form = await request.form()
    company_id_raw = form.get("companyId")
    email = str(form.get("email", "")).strip().lower()
    password = str(form.get("password", ""))
    first_name = str(form.get("firstName", "")).strip() or None
    last_name = str(form.get("lastName", "")).strip() or None
    try:
        company_id = int(company_id_raw)
    except (TypeError, ValueError):
        return await _render_companies_dashboard(
            request,
            current_user,
            error_message="Select a company.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    await _ensure_company_permission(
        request,
        current_user,
        company_id,
        require_admin=True,
        require_staff_manager=True,
    )
    if not email:
        return await _render_companies_dashboard(
            request,
            current_user,
            selected_company_id=company_id,
            error_message="Enter an email address.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    if len(password) < 8:
        return await _render_companies_dashboard(
            request,
            current_user,
            selected_company_id=company_id,
            error_message="Enter a password of at least 8 characters.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    existing_user = await user_repo.get_user_by_email(email)
    if existing_user:
        return await _render_companies_dashboard(
            request,
            current_user,
            selected_company_id=company_id,
            error_message="A user with that email already exists.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    created_user = await user_repo.create_user(
        email=email,
        password=password,
        first_name=first_name,
        last_name=last_name,
        company_id=company_id,
    )
    await staff_access_service.apply_pending_access_for_user(created_user)
    await user_repo.update_user(created_user["id"], force_password_change=1)
    await user_company_repo.assign_user_to_company(
        user_id=created_user["id"],
        company_id=company_id,
    )
    return _main()._companies_redirect(
        company_id=company_id,
        success=f"User {email} created.",
    )


async def admin_invite_company_user(request: Request):
    from app.repositories import user_companies as user_company_repo
    from app.repositories import users as user_repo
    from app.services import staff_access as staff_access_service

    current_user, redirect = await _main()._require_authenticated_user(request)
    if redirect:
        return redirect
    form = await request.form()
    company_id_raw = form.get("companyId")
    email = str(form.get("email", "")).strip().lower()
    first_name = str(form.get("firstName", "")).strip() or None
    last_name = str(form.get("lastName", "")).strip() or None
    try:
        company_id = int(company_id_raw)
    except (TypeError, ValueError):
        return await _render_companies_dashboard(
            request,
            current_user,
            error_message="Select a company.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    await _ensure_company_permission(
        request,
        current_user,
        company_id,
        require_admin=True,
        require_staff_manager=True,
    )
    if not email:
        return await _render_companies_dashboard(
            request,
            current_user,
            selected_company_id=company_id,
            error_message="Enter an email address.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    existing_user = await user_repo.get_user_by_email(email)
    if existing_user:
        return await _render_companies_dashboard(
            request,
            current_user,
            selected_company_id=company_id,
            error_message="A user with that email already exists.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    temporary_password = secrets.token_urlsafe(12)
    created_user = await user_repo.create_user(
        email=email,
        password=temporary_password,
        first_name=first_name,
        last_name=last_name,
        company_id=company_id,
    )
    await staff_access_service.apply_pending_access_for_user(created_user)
    await user_repo.update_user(created_user["id"], force_password_change=1)
    await user_company_repo.assign_user_to_company(
        user_id=created_user["id"],
        company_id=company_id,
    )
    return await _render_companies_dashboard(
        request,
        current_user,
        selected_company_id=company_id,
        success_message=f"Invitation generated for {email}.",
        temporary_password=temporary_password,
        invited_email=email,
    )


async def admin_update_company_permission(
    company_id: int, user_id: int, request: Request
):
    from app.repositories import user_companies as user_company_repo

    current_user, redirect = await _main()._require_authenticated_user(request)
    if redirect:
        return redirect
    await _ensure_company_permission(
        request,
        current_user,
        company_id,
        require_admin=True,
    )
    form = await request.form()
    field = str(form.get("field", "")).strip()
    value = _main()._parse_bool(form.get("value"))
    try:
        await user_company_repo.update_permission(
            user_id=user_id,
            company_id=company_id,
            field=field,
            value=value,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc
    return JSONResponse({"success": True})


async def admin_update_staff_permission(
    company_id: int, user_id: int, request: Request
):
    from app.repositories import user_companies as user_company_repo

    current_user, redirect = await _main()._require_authenticated_user(request)
    if redirect:
        return redirect
    await _ensure_company_permission(
        request,
        current_user,
        company_id,
        require_staff_manager=True,
    )
    form = await request.form()
    permission_raw = form.get("permission")
    try:
        permission_value = int(permission_raw)
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid permission value"
        )
    await user_company_repo.update_staff_permission(
        user_id=user_id,
        company_id=company_id,
        permission=_normalize_staff_access_scope(permission_value),
    )
    return JSONResponse({"success": True})


async def admin_update_membership_role(company_id: int, user_id: int, request: Request):
    from app.repositories import company_memberships as membership_repo
    from app.repositories import roles as role_repo
    from app.services import audit as audit_service

    current_user, redirect = await _main()._require_authenticated_user(request)
    if redirect:
        return redirect
    await _ensure_company_permission(
        request,
        current_user,
        company_id,
        require_admin=True,
    )
    form = await request.form()
    role_raw = form.get("roleId") or form.get("role_id")
    try:
        role_id = int(role_raw) if role_raw is not None else None
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid role selection"
        )
    if role_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Select a role for the membership",
        )

    membership = await membership_repo.get_membership_by_company_user(
        company_id, user_id
    )
    if not membership:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Membership not found"
        )
    membership_id = membership.get("id")
    if membership_id is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Membership identifier missing",
        )

    existing_role_id = membership.get("role_id")
    if existing_role_id == role_id:
        return JSONResponse({"success": True})

    role_record = await role_repo.get_role_by_id(role_id)
    if not role_record:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Role not found"
        )
    if (
        not bool(current_user.get("is_super_admin"))
        and _role_contains_admin_only_permissions(role_record)
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only super admins can assign roles with global administration permissions",
        )

    updated = await membership_repo.update_membership(
        int(membership_id), role_id=role_id
    )

    await audit_service.log_action(
        action="membership.role_changed",
        user_id=current_user.get("id"),
        entity_type="company_membership",
        entity_id=int(membership_id),
        previous_value={"role_id": existing_role_id},
        new_value={"role_id": role_id},
        request=request,
    )

    return JSONResponse(
        {
            "success": True,
            "role_id": role_id,
            "role_name": updated.get("role_name"),
        }
    )


async def admin_remove_pending_company_assignment(
    company_id: int, staff_id: int, request: Request
):
    from app.repositories import pending_staff_access as pending_staff_access_repo
    from app.services import audit as audit_service

    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect

    pending_assignment = await pending_staff_access_repo.get_assignment(
        staff_id=staff_id, company_id=company_id
    )
    if not pending_assignment:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Pending staff access not found",
        )

    await pending_staff_access_repo.delete_assignment(
        staff_id=staff_id, company_id=company_id
    )

    await audit_service.log_action(
        action="pending_staff_access.removed",
        user_id=current_user.get("id"),
        entity_type="pending_staff_access",
        entity_id=staff_id,
        previous_value=pending_assignment,
        new_value=None,
        request=request,
    )

    return JSONResponse({"success": True})


async def admin_remove_company_assignment(
    company_id: int, user_id: int, request: Request
):
    from app.repositories import user_companies as user_company_repo

    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    await user_company_repo.remove_assignment(user_id=user_id, company_id=company_id)
    return JSONResponse({"success": True})


async def admin_add_billing_contact(company_id: int, request: Request):
    """Add a staff member as a billing contact for a company."""
    from app.repositories import billing_contacts as billing_contacts_repo
    from app.repositories import companies as company_repo
    from app.repositories import staff as staff_repo

    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect

    payload = await request.json()
    staff_id = payload.get("staff_id") or payload.get("staffId")

    if not staff_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="staff_id required"
        )

    try:
        staff_id_int = int(staff_id)
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid staff_id"
        )

    company = await company_repo.get_company_by_id(company_id)
    if not company:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Company not found"
        )

    staff = await staff_repo.get_staff_by_id(staff_id_int)
    if not staff:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Staff member not found",
        )
    if staff.get("company_id") != company_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Staff member must belong to the company",
        )

    contact = await billing_contacts_repo.add_billing_contact(company_id, staff_id_int)
    return JSONResponse(
        {
            "success": True,
            "contact": {
                "staff_id": contact.get("staff_id"),
                "email": contact.get("email"),
                "first_name": contact.get("first_name"),
                "last_name": contact.get("last_name"),
            },
        }
    )


async def admin_remove_billing_contact(
    company_id: int, staff_id: int, request: Request
):
    """Remove a staff member as a billing contact for a company."""
    from app.repositories import billing_contacts as billing_contacts_repo

    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect

    await billing_contacts_repo.remove_billing_contact(company_id, staff_id)
    return JSONResponse({"success": True})


async def admin_add_billing_contact_email(company_id: int, request: Request):
    """Add a custom (non-staff) email address as a billing contact."""
    from email_validator import EmailNotValidError, validate_email

    from app.repositories import billing_contacts as billing_contacts_repo
    from app.repositories import companies as company_repo

    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect

    try:
        payload = await request.json()
    except ValueError:
        payload = None
    if not isinstance(payload, Mapping):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid request body"
        )

    raw_email = str(payload.get("email") or "").strip()
    if not raw_email:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Email address required"
        )
    if len(raw_email) > 255:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Email address is too long"
        )
    try:
        email = validate_email(raw_email, check_deliverability=False).normalized
    except EmailNotValidError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid email address: {exc}",
        )

    name = str(payload.get("name") or "").strip()[:255] or None

    company = await company_repo.get_company_by_id(company_id)
    if not company:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Company not found"
        )

    staff_contacts = await billing_contacts_repo.list_staff_billing_contacts_for_company(
        company_id
    )
    if any(
        str(contact.get("email") or "").strip().lower() == email.lower()
        for contact in staff_contacts
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="That address already belongs to a staff billing contact",
        )

    contact = await billing_contacts_repo.add_billing_contact_email(
        company_id, email, name
    )
    return JSONResponse(
        {
            "success": True,
            "contact": {
                "kind": "email",
                "email_id": contact.get("email_id"),
                "staff_id": None,
                "email": contact.get("email"),
                "name": contact.get("name"),
            },
        }
    )


async def admin_remove_billing_contact_email(
    company_id: int, email_id: int, request: Request
):
    """Remove a custom billing email address from a company."""
    from app.repositories import billing_contacts as billing_contacts_repo

    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect

    await billing_contacts_repo.remove_billing_contact_email(company_id, email_id)
    return JSONResponse({"success": True})


async def admin_company_m365_provision(
    company_id: int, request: Request, tenant_id: str = Query(...)
):
    """Start admin-consent OAuth flow to auto-provision an enterprise app for a company."""
    from app.services import m365 as m365_service

    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    tenant_id = tenant_id.strip()
    if not tenant_id:
        return _main()._company_edit_redirect(
            company_id=company_id,
            error="Tenant ID is required to auto-provision.",
        )
    redirect_uri = _main()._build_m365_redirect_uri(request)
    code_verifier, code_challenge = m365_service.generate_pkce_pair()
    oauth_client_id = await m365_service.get_effective_pkce_client_id_for_company(
        company_id, redirect_uri=redirect_uri
    )
    state = await _main()._new_m365_oauth_state(
        request, company_id=company_id, tenant_id=tenant_id, flow="provision",
        return_to="company_edit", code_verifier=code_verifier,
        client_id=oauth_client_id, redirect_uri=redirect_uri,
    )
    params = {
        "client_id": oauth_client_id,
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "response_mode": "query",
        "scope": m365_service.PROVISION_SCOPE,
        "state": state,
        "prompt": "consent",
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "domain_hint": tenant_id,
    }
    authorize_url = (
        "https://login.microsoftonline.com/organizations/oauth2/v2.0/authorize"
        f"?{urlencode(params)}"
    )
    return RedirectResponse(url=authorize_url, status_code=status.HTTP_303_SEE_OTHER)


async def admin_company_m365_discover(company_id: int, request: Request):
    """Sign in as Global Admin to discover the tenant ID for a company."""
    from app.services import m365 as m365_service

    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    redirect_uri = _main()._build_m365_redirect_uri(request)
    code_verifier, code_challenge = m365_service.generate_pkce_pair()
    oauth_client_id = await m365_service.get_effective_pkce_client_id_for_company(
        company_id, redirect_uri=redirect_uri
    )

    state_payload: dict = {
        "company_id": company_id,
        "flow": "discover",
        "return_to": "company_edit",
        "code_verifier": code_verifier,
        "client_id": oauth_client_id,
        "redirect_uri": redirect_uri,
    }

    state = await _main()._new_m365_oauth_state(request, **state_payload)
    params: dict = {
        "client_id": oauth_client_id,
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "response_mode": "query",
        "scope": m365_service.DISCOVER_SCOPE,
        "state": state,
        "prompt": "select_account",
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }

    authorize_url = (
        "https://login.microsoftonline.com/organizations/oauth2/v2.0/authorize"
        f"?{urlencode(params)}"
    )
    return RedirectResponse(url=authorize_url, status_code=status.HTTP_303_SEE_OTHER)


async def admin_save_company_m365_credentials(company_id: int, request: Request):
    from app.core.logging import log_info
    from app.repositories import companies as company_repo
    from app.repositories import m365 as m365_repo
    from app.services import m365 as m365_service

    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    existing_company = await company_repo.get_company_by_id(company_id)
    if not existing_company:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Company not found"
        )
    form = await request.form()
    tenant_id = str(form.get("tenantId", "")).strip()
    client_id = str(form.get("clientId", "")).strip()
    client_secret = str(form.get("clientSecret", "")).strip()
    if not tenant_id or not client_id:
        return _main()._company_edit_redirect(
            company_id=company_id,
            error="Tenant ID and Client ID are required.",
        )
    existing_creds = await m365_repo.get_credentials(company_id)
    if not client_secret and not existing_creds:
        return _main()._company_edit_redirect(
            company_id=company_id,
            error="Client secret is required when adding Microsoft 365 credentials for the first time.",
        )
    if client_secret:
        await m365_service.upsert_credentials(
            company_id=company_id,
            tenant_id=tenant_id,
            client_id=client_id,
            client_secret=client_secret,
        )
    else:
        existing_secret = existing_creds.get("client_secret")
        if not existing_secret:
            return _main()._company_edit_redirect(
                company_id=company_id,
                error="Existing client secret is missing. Please provide a new client secret.",
            )
        await m365_repo.upsert_credentials(
            company_id=company_id,
            tenant_id=tenant_id,
            client_id=client_id,
            client_secret=existing_secret,
            refresh_token=existing_creds.get("refresh_token"),
            access_token=existing_creds.get("access_token"),
            token_expires_at=existing_creds.get("token_expires_at"),
        )
    log_info(
        "Microsoft 365 credentials updated via admin company edit",
        company_id=company_id,
        user_id=current_user.get("id"),
    )
    return _main()._company_edit_redirect(
        company_id=company_id,
        success="Microsoft 365 credentials saved.",
    )


async def admin_delete_company_m365_credentials(company_id: int, request: Request):
    from app.core.logging import log_info
    from app.repositories import companies as company_repo
    from app.services import m365 as m365_service

    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    existing_company = await company_repo.get_company_by_id(company_id)
    if not existing_company:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Company not found"
        )
    await m365_service.delete_credentials(company_id)
    log_info(
        "Microsoft 365 credentials deleted via admin company edit",
        company_id=company_id,
        user_id=current_user.get("id"),
    )
    return _main()._company_edit_redirect(
        company_id=company_id,
        success="Microsoft 365 credentials removed.",
    )


async def _company_tray_settings_context(company_id: int, request: Request) -> dict[str, Any]:
    from app.repositories import tray as tray_repo
    from app.repositories import tray_ticket_questions as tq_repo

    tokens = await tray_repo.list_install_tokens(company_id=company_id)
    company_questions = await tq_repo.list_questions(
        scope="company", company_id=company_id, active_only=False
    )
    global_questions = await tq_repo.list_questions(scope="global", active_only=False)
    condition_rows = await tq_repo.list_conditions_for_questions(
        [int(q["id"]) for q in company_questions]
    )
    conditions_by_question: dict[int, list[dict[str, Any]]] = {}
    for row in condition_rows:
        conditions_by_question.setdefault(int(row["question_id"]), []).append(dict(row))
    for question in company_questions:
        question["conditions"] = conditions_by_question.get(int(question["id"]), [])
    portal_url = (
        str(_main().settings.portal_url).rstrip("/")
        if _main().settings.portal_url
        else str(request.base_url.replace(scheme="https")).rstrip("/")
    )
    return {
        "tray_tokens": tokens,
        "tokens": tokens,
        "new_token": request.query_params.get("new_token"),
        "portal_url": portal_url,
        "company_questions": company_questions,
        "global_questions": global_questions,
    }


def _company_tray_redirect(
    company_id: int, *, success: str | None = None, new_token: str | None = None,
) -> RedirectResponse:
    response = _main()._company_edit_redirect(company_id=company_id, success=success)
    url = f"/admin/companies/{company_id}/edit"
    if new_token:
        url += "?" + urlencode({"new_token": new_token})
    response.headers["location"] = url + "#ce-tray"
    return response


async def admin_company_tray_settings_page(
    company_id: int,
    request: Request,
    new_token: str | None = None,
):
    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    await _get_company_or_404(company_id)
    return _company_tray_redirect(
        company_id, success=request.query_params.get("success"), new_token=new_token,
    )


async def admin_company_remote_control_save(company_id: int, request: Request):
    """Save whether technicians may use RustDesk without the user approving."""

    from app.repositories import companies as companies_repo
    from app.services import audit as audit_service

    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    company = await companies_repo.get_company_by_id(company_id)
    if not company:
        raise HTTPException(status_code=404, detail="Company not found")
    form = await request.form()
    unattended = 1 if form.get("rustdesk_unattended_access") else 0
    await companies_repo.update_company(company_id, rustdesk_unattended_access=unattended)
    await audit_service.record(
        action="company.remote_control.settings",
        request=request,
        user_id=current_user.get("id"),
        entity_type="company",
        entity_id=company_id,
        metadata={"rustdesk_unattended_access": bool(unattended)},
    )
    response = _main()._company_edit_redirect(company_id=company_id, success="Remote control settings saved.")
    response.headers["location"] = f"/admin/companies/{company_id}/edit#ce-remote-control"
    return response


async def admin_company_tray_settings_save(company_id: int, request: Request):
    from app.repositories import companies as companies_repo

    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect

    form = await request.form()

    company = await companies_repo.get_company_by_id(company_id)
    if not company:
        raise HTTPException(status_code=404, detail="Company not found")

    customer_chat_enabled = 1 if form.get("customer_chat_enabled") else 0
    tray_chat_enabled = 1 if form.get("tray_chat_enabled") else 0
    tray_notifications_enabled = 1 if form.get("tray_notifications_enabled") else 0

    updates: dict[str, Any] = {
        "customer_chat_enabled": customer_chat_enabled,
        "tray_chat_enabled": tray_chat_enabled,
        "tray_notifications_enabled": tray_notifications_enabled,
        "tray_setup_tickets_enabled": 1 if form.get("tray_setup_tickets_enabled") else 0,
    }
    # The RMM pack owns the agent; without it the setting is left as it is.
    rmm_available = _main()._feature_pack_available("rmm")
    turn_on_rmm_deploy = False
    if rmm_available:
        rmm_agent_auto_deploy = 1 if form.get("rmm_agent_auto_deploy") else 0
        updates["rmm_agent_auto_deploy"] = rmm_agent_auto_deploy
        turn_on_rmm_deploy = bool(rmm_agent_auto_deploy) and not company.get("rmm_agent_auto_deploy")

    await companies_repo.update_company(company_id, **updates)
    message = "Tray settings saved."
    if turn_on_rmm_deploy:
        from app.services import rmm_agent_deploy

        # A company can have many devices: push in the background so saving
        # the settings returns straight away.
        rmm_agent_deploy.start_company_deploy(int(company_id), user_id=int(current_user["id"]))
        message += (
            " The RMM agent is being rolled out in the background to devices"
            " without it; devices enrolled later get it when they connect."
        )
    return _company_tray_redirect(company_id, success=message)


async def admin_company_tray_create_token(company_id: int, request: Request):
    from app.repositories import companies as companies_repo
    from app.repositories import tray as tray_repo
    from app.services import tray as tray_service

    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect

    form = await request.form()

    company = await companies_repo.get_company_by_id(company_id)
    if not company:
        raise HTTPException(status_code=404, detail="Company not found")

    label = (
        str(form.get("label", "")).strip()
        or f"{company.get('name') or 'Company'} token"
    )[:150]
    raw_token = tray_service.generate_install_token()
    await tray_repo.create_install_token(
        label=label,
        company_id=company_id,
        token_hash=tray_service.hash_token(raw_token),
        token_prefix=tray_service.token_prefix(raw_token),
        created_by_user_id=int(current_user["id"]),
    )
    trmm_client_id = str(company.get("tacticalrmm_client_id") or "").strip()
    from app.services import asset_presence

    # The token is only published to Tactical RMM while that module is on.
    if trmm_client_id and await asset_presence.module_enabled("tacticalrmm"):
        try:
            await tray_service.update_trmm_client_token_field(
                trmm_client_id=trmm_client_id,
                token=raw_token,
            )
        except Exception as exc:
            from app.core.logging import log_error

            log_error(
                "Failed to publish company tray token to Tactical RMM",
                company_id=company_id,
                error=str(exc),
            )
    return _company_tray_redirect(company_id, new_token=raw_token)


async def admin_company_tray_revoke_token(
    company_id: int, token_id: int, request: Request
):
    from app.repositories import tray as tray_repo

    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect

    await tray_repo.revoke_install_token(token_id)
    return _company_tray_redirect(company_id, success="Token revoked.")


# ---------------------------------------------------------------------------
# Per-company ticket question handlers
# ---------------------------------------------------------------------------


async def _get_company_or_404(company_id: int):
    from app.repositories import companies as companies_repo

    company = await companies_repo.get_company_by_id(company_id)
    if not company:
        raise HTTPException(status_code=404, detail="Company not found")
    return company


async def admin_company_ticket_question_new_page(company_id: int, request: Request):
    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    company = await _get_company_or_404(company_id)
    from app.repositories import tray_ticket_questions as tq_repo

    # All questions available as parent candidates for conditions
    all_questions = await tq_repo.list_questions(active_only=False)
    extra = {
        "title": f"New question — {company.get('name')}",
        "company": company,
        "question": None,
        "all_questions": all_questions,
        "error_message": None,
    }
    return await _main()._render_template(
        "admin/tray/company_ticket_question_form.html",
        request,
        current_user,
        extra=extra,
    )


async def admin_company_ticket_question_create(company_id: int, request: Request):
    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    company = await _get_company_or_404(company_id)
    from app.repositories import tray_ticket_questions as tq_repo

    form = await request.form()
    field_type = str(form.get("field_type") or "text").strip()
    label = str(form.get("label") or "").strip()
    placeholder = str(form.get("placeholder") or "").strip() or None
    is_required = bool(form.get("is_required"))
    is_active = bool(form.get("is_active"))
    sort_order = int(form.get("sort_order") or 0)
    options_text = str(form.get("options_text") or "")
    options = [o.strip() for o in options_text.splitlines() if o.strip()]

    if not label:
        all_questions = await tq_repo.list_questions(active_only=False)
        extra = {
            "title": f"New question — {company.get('name')}",
            "company": company,
            "question": None,
            "all_questions": all_questions,
            "error_message": "Label is required.",
        }
        return await _main()._render_template(
            "admin/tray/company_ticket_question_form.html",
            request,
            current_user,
            extra=extra,
        )

    record = await tq_repo.create_question(
        scope="company",
        company_id=int(company_id),
        field_type=field_type,
        label=label,
        placeholder=placeholder,
        is_required=is_required,
        options=options,
        sort_order=sort_order,
        is_active=is_active,
        created_by_user_id=int(current_user["id"]),
    )

    parent_ids = form.getlist("cond_parent_id[]")
    operators = form.getlist("cond_operator[]")
    expected_vals = form.getlist("cond_expected[]")
    conditions = [
        {"parent_question_id": int(p), "operator": o, "expected_value": e}
        for p, o, e in zip(parent_ids, operators, expected_vals)
        if p
    ]
    if conditions:
        await tq_repo.replace_conditions_for_question(int(record["id"]), conditions)

    return _company_tray_redirect(company_id, success="Question created.")


async def admin_company_ticket_question_edit_page(
    company_id: int, question_id: int, request: Request
):
    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    company = await _get_company_or_404(company_id)
    from app.repositories import tray_ticket_questions as tq_repo

    question = await tq_repo.get_question(question_id)
    if not question or question.get("company_id") != company_id:
        return _company_tray_redirect(company_id)
    question["conditions"] = await tq_repo.list_conditions_for_question(question_id)
    all_questions = await tq_repo.list_questions(active_only=False)
    extra = {
        "title": f"Edit question — {company.get('name')}",
        "company": company,
        "question": question,
        "all_questions": all_questions,
        "error_message": None,
    }
    return await _main()._render_template(
        "admin/tray/company_ticket_question_form.html",
        request,
        current_user,
        extra=extra,
    )


async def admin_company_ticket_question_update(
    company_id: int, question_id: int, request: Request
):
    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    company = await _get_company_or_404(company_id)
    from app.repositories import tray_ticket_questions as tq_repo

    question = await tq_repo.get_question(question_id)
    if not question or question.get("company_id") != company_id:
        return _company_tray_redirect(company_id)

    form = await request.form()
    field_type = str(form.get("field_type") or "text").strip()
    label = str(form.get("label") or "").strip()
    placeholder = str(form.get("placeholder") or "").strip() or None
    is_required = bool(form.get("is_required"))
    is_active = bool(form.get("is_active"))
    sort_order = int(form.get("sort_order") or 0)
    options_text = str(form.get("options_text") or "")
    options = [o.strip() for o in options_text.splitlines() if o.strip()]

    if not label:
        question["conditions"] = await tq_repo.list_conditions_for_question(question_id)
        all_questions = await tq_repo.list_questions(active_only=False)
        extra = {
            "title": f"Edit question — {company.get('name')}",
            "company": company,
            "question": question,
            "all_questions": all_questions,
            "error_message": "Label is required.",
        }
        return await _main()._render_template(
            "admin/tray/company_ticket_question_form.html",
            request,
            current_user,
            extra=extra,
        )

    await tq_repo.update_question(
        question_id,
        field_type=field_type,
        label=label,
        placeholder=placeholder,
        is_required=is_required,
        options=options,
        sort_order=sort_order,
        is_active=is_active,
    )

    parent_ids = form.getlist("cond_parent_id[]")
    operators = form.getlist("cond_operator[]")
    expected_vals = form.getlist("cond_expected[]")
    conditions = [
        {"parent_question_id": int(p), "operator": o, "expected_value": e}
        for p, o, e in zip(parent_ids, operators, expected_vals)
        if p
    ]
    await tq_repo.replace_conditions_for_question(question_id, conditions)

    return _company_tray_redirect(company_id, success="Question updated.")


async def admin_company_ticket_question_delete(
    company_id: int, question_id: int, request: Request
):
    current_user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    from app.repositories import tray_ticket_questions as tq_repo

    question = await tq_repo.get_question(question_id)
    if question and question.get("company_id") == company_id:
        await tq_repo.delete_question(question_id)

    return _company_tray_redirect(company_id, success="Question deleted.")


async def admin_company_chocolatey_sources(company_id: int, request: Request):
    from app.services import chocolatey_sources, audit
    from app.repositories import companies as company_repo
    user, redirect = await _main()._require_authenticated_user(request)
    if redirect:
        return redirect
    await _ensure_company_permission(request, user, company_id, require_admin=True)
    if not _main()._feature_pack_available("rmm"):
        raise HTTPException(404, "RMM is unavailable")
    company = await company_repo.get_company_by_id(company_id)
    if not company:
        raise HTTPException(404, "Company not found")
    if request.method == "GET":
        try:
            sources, error = await chocolatey_sources.for_company(company_id), None
        except ValueError as exc:
            sources, error = [], str(exc)
        return await _main()._render_template("admin/chocolatey_sources.html", request, user,
            extra={"title": "Chocolatey sources", "company": company,
                   "chocolatey_sources": sources, "chocolatey_sources_error": error})
    form = await request.form()
    keys = form.getlist("sources")
    try:
        await chocolatey_sources.save(company_id, keys)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    await audit.record(action="rmm.chocolatey.sources", request=request, user_id=user.get("id"),
                       entity_type="company", entity_id=company_id, metadata={"enabled_sources": keys})
    from app.security.flash import flash_redirect
    return flash_redirect(f"/admin/companies/{company_id}/edit#ce-chocolatey-sources", "Chocolatey sources saved.", "success")
