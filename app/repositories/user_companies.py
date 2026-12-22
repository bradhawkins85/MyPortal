from __future__ import annotations

import json
from contextlib import suppress
from typing import Any, List, Optional

from app.core.database import db
from app.core.request_cache import cached_per_request
from app.repositories import companies as company_repo
from app.repositories import company_memberships as membership_repo
from app.repositories import roles as role_repo
from app.security.menu_permissions import menu_has_access, menu_permissions_to_legacy, normalize_menu_permissions

_STAFF_PERMISSION_NONE = 0
_STAFF_PERMISSION_DEPARTMENT = 1
_STAFF_PERMISSION_ALL = 3
TECHNICIAN_SWITCH_ALL_PERMISSION = "company.switch_all"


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


_BOOLEAN_FIELDS = {
    "can_manage_licenses",
    "can_manage_staff",
    "can_manage_assets",
    "can_manage_invoices",
    "can_manage_office_groups",
    "can_manage_issues",
    "can_order_licenses",
    "can_access_shop",
    "can_access_cart",
    "can_access_orders",
    "can_access_quotes",
    "can_access_forms",
    "can_view_compliance",
    "can_view_bcp",
    "can_view_m365_best_practices",
    "can_view_compliance_checks",
    "can_manage_compliance_checks",
    "can_view_m365_user_mailboxes",
    "can_view_m365_shared_mailboxes",
    "can_access_chat",
    "is_admin",
}

_PERMISSION_FIELDS = {
    "can_manage_licenses",
    "can_manage_office_groups",
    "can_manage_assets",
    "can_manage_invoices",
    "can_manage_issues",
    "can_order_licenses",
    "can_access_shop",
    "can_access_cart",
    "can_access_orders",
    "can_access_quotes",
    "can_access_forms",
    "can_view_compliance",
    "can_view_bcp",
    "can_view_m365_best_practices",
    "can_view_compliance_checks",
    "can_manage_compliance_checks",
    "can_view_m365_user_mailboxes",
    "can_view_m365_shared_mailboxes",
    "can_access_chat",
    "is_admin",
}

# Map role-based permissions to legacy boolean field names
_PERMISSION_MAPPING = {
    "licenses.manage": "can_manage_licenses",
    "licenses.order": "can_order_licenses",
    "staff.manage": "can_manage_staff",
    "shop.access": "can_access_shop",
    "cart.access": "can_access_cart",
    "orders.access": "can_access_orders",
    "forms.access": "can_access_forms",
    "assets.manage": "can_manage_assets",
    "invoices.manage": "can_manage_invoices",
    "office_groups.manage": "can_manage_office_groups",
    "issues.manage": "can_manage_issues",
    "company.admin": "is_admin",
    "compliance.access": "can_view_compliance",
    "continuity.access": "can_view_bcp",
    "m365_best_practices.access": "can_view_m365_best_practices",
    "compliance_checks.access": "can_view_compliance_checks",
    "compliance_checks.manage": "can_manage_compliance_checks",
    "m365_user_mailboxes.access": "can_view_m365_user_mailboxes",
    "m365_shared_mailboxes.access": "can_view_m365_shared_mailboxes",
    "chat.access": "can_access_chat",
}


def _enrich_with_role_permissions(data: dict[str, Any], role_permissions_raw: Any) -> None:
    """Enrich user_company data with permissions from their role.
    
    This function updates the boolean permission fields based on the role's permissions,
    enabling backward compatibility while migrating to the role-based permission system.
    Role permissions take precedence over legacy boolean fields.
    """
    if not role_permissions_raw:
        return
    
    try:
        role_permissions = json.loads(role_permissions_raw) if isinstance(role_permissions_raw, str) else role_permissions_raw or {}
    except json.JSONDecodeError:
        role_permissions = {}

    menu_permissions = normalize_menu_permissions(role_permissions)
    legacy_permissions = set(menu_permissions_to_legacy(menu_permissions))
    data["menu_permissions"] = menu_permissions

    # Update boolean fields based on role permissions. Role permissions override legacy fields.
    for role_perm, field_name in _PERMISSION_MAPPING.items():
        if role_perm in legacy_permissions:
            data[field_name] = True
        elif field_name in _PERMISSION_FIELDS:
            data[field_name] = False

    data["can_access_shop"] = menu_has_access(menu_permissions, "menu.shop")
    data["can_access_cart"] = menu_has_access(menu_permissions, "menu.shop", write=True)
    for field, key in (
        ("can_access_quotes", "menu.quotes"),
        ("can_access_orders", "menu.orders"),
        ("can_manage_invoices", "menu.invoices"),
    ):
        data[field] = menu_has_access(menu_permissions, key)


def _normalise(row: dict[str, Any]) -> dict[str, Any]:
    normalised = dict(row)
    for key in _BOOLEAN_FIELDS:
        if key in normalised:
            normalised[key] = bool(int(normalised.get(key, 0)))
    if "staff_permission" in normalised and normalised["staff_permission"] is not None:
        normalised["staff_permission"] = _normalize_staff_access_scope(normalised["staff_permission"])
    if "company_id" in normalised and normalised["company_id"] is not None:
        normalised["company_id"] = int(normalised["company_id"])
    if "user_id" in normalised and normalised["user_id"] is not None:
        normalised["user_id"] = int(normalised["user_id"])
    if row.get("job_title_staff_permission") is not None:
        for field in _BOOLEAN_FIELDS:
            normalised[field] = False
        normalised["staff_permission"] = _normalize_staff_access_scope(row["job_title_staff_permission"])
    return normalised


async def _ensure_company_membership(company_id: int, user_id: int) -> None:
    with suppress(Exception):
        membership = await membership_repo.get_membership_by_company_user(company_id, user_id)
        if membership and int(membership.get("id") or 0) > 0:
            membership_id = membership.get("id")
            if membership_id and membership.get("status") != "active":
                await membership_repo.update_membership(int(membership_id), status="active")
            return

        default_role = await role_repo.get_role_by_name("Member")
        role_id = default_role.get("id") if default_role else None
        if role_id is None:
            roles = await role_repo.list_roles()
            for record in roles:
                candidate_id = record.get("id")
                if candidate_id is not None:
                    role_id = candidate_id
                    break
        if role_id is None:
            return

        await membership_repo.create_membership(
            company_id=company_id,
            user_id=user_id,
            role_id=int(role_id),
            status="active",
        )


async def _suspend_company_membership(company_id: int, user_id: int) -> None:
    with suppress(Exception):
        membership = await membership_repo.get_membership_by_company_user(company_id, user_id)
        if not membership:
            return
        membership_id = membership.get("id")
        if not membership_id:
            return
        if membership.get("status") != "suspended":
            await membership_repo.update_membership(int(membership_id), status="suspended")


def build_user_company_from_role_permissions(
    *,
    user_id: Any,
    company: dict[str, Any],
    role_permissions: Any,
    role_id: Any | None = None,
    role_name: str | None = None,
    is_global_access: bool = False,
) -> dict[str, Any]:
    """Build a legacy user_company-shaped record from role permissions.

    This is used for role-only memberships and for Technician users who are
    allowed to switch into every company without writing a per-company
    ``user_companies`` row. The returned payload keeps all legacy booleans
    denied by default and only enables capabilities granted by the designated
    role permissions.
    """

    company_id_raw = company.get("id") or company.get("company_id")
    try:
        company_id = int(company_id_raw)
    except (TypeError, ValueError):
        return {}

    data: dict[str, Any] = {
        "user_id": user_id,
        "company_id": company_id,
        "company_name": company.get("name") or company.get("company_name"),
        "syncro_company_id": company.get("syncro_company_id"),
        "staff_permission": _STAFF_PERMISSION_NONE,
    }
    for field in _BOOLEAN_FIELDS:
        data.setdefault(field, False)

    normalised = _normalise(data)
    _enrich_with_role_permissions(normalised, role_permissions)
    if role_id is not None:
        try:
            normalised["membership_role_id"] = int(role_id)
        except (TypeError, ValueError):
            normalised["membership_role_id"] = role_id
    if role_name is not None:
        normalised["membership_role_name"] = role_name
    if is_global_access:
        normalised["is_global_company_access"] = True
    return normalised


def _membership_row_to_user_company(row: dict[str, Any]) -> dict[str, Any]:
    """Build a legacy user_company-shaped record from an active role membership."""

    result = build_user_company_from_role_permissions(
        user_id=row.get("user_id"),
        company={
            "company_id": row.get("company_id"),
            "company_name": row.get("company_name"),
            "syncro_company_id": row.get("syncro_company_id"),
        },
        role_permissions=row.get("role_permissions"),
        role_id=row.get("role_id"),
        role_name=row.get("role_name"),
    )

    if row.get("staff_permission") is not None:
        result["staff_permission"] = _normalize_staff_access_scope(row["staff_permission"])
    return result


async def _get_active_membership_company(user_id: int, company_id: int) -> Optional[dict[str, Any]]:
    row = await db.fetch_one(
        """
        SELECT
            m.user_id,
            m.company_id,
            c.name AS company_name,
            c.syncro_company_id,
            m.role_id,
            m.staff_permission,
            r.name AS role_name,
            r.permissions AS role_permissions
        FROM effective_company_memberships AS m
        INNER JOIN companies AS c ON c.id = m.company_id
        INNER JOIN roles AS r ON r.id = m.role_id
        WHERE m.user_id = %s AND m.company_id = %s AND m.status = 'active'
        """,
        (user_id, company_id),
    )
    if not row:
        return None
    return _membership_row_to_user_company(row)


async def _get_technician_company(user_id: int, company_id: int) -> Optional[dict[str, Any]]:
    technician_membership = await membership_repo.get_first_membership_with_permission(
        user_id, TECHNICIAN_SWITCH_ALL_PERMISSION
    )
    if not technician_membership:
        return None

    company = await company_repo.get_company_by_id(company_id)
    if not company:
        return None

    return build_user_company_from_role_permissions(
        user_id=user_id,
        company=company,
        role_permissions=technician_membership.get("permissions"),
        role_id=technician_membership.get("role_id"),
        role_name=technician_membership.get("role_name"),
        is_global_access=True,
    )


@cached_per_request
async def get_user_company(user_id: int, company_id: int) -> Optional[dict[str, Any]]:
    row = await db.fetch_one(
        """
        SELECT 
            uc.*,
            m.staff_permission AS job_title_staff_permission,
            r.permissions AS role_permissions
        FROM user_companies AS uc
        LEFT JOIN effective_company_memberships AS m
            ON m.company_id = uc.company_id AND m.user_id = uc.user_id AND m.status = 'active'
        LEFT JOIN roles AS r ON r.id = m.role_id
        WHERE uc.user_id = %s AND uc.company_id = %s
        """,
        (user_id, company_id),
    )
    if not row:
        membership_company = await _get_active_membership_company(user_id, company_id)
        if membership_company is not None:
            return membership_company
        return await _get_technician_company(user_id, company_id)
    
    normalised = _normalise(row)
    _enrich_with_role_permissions(normalised, row.get("role_permissions"))
    return normalised


@cached_per_request
async def list_companies_for_user(user_id: int) -> List[dict[str, Any]]:
    rows = await db.fetch_all(
        """
        SELECT 
            uc.*,
            m.staff_permission AS job_title_staff_permission,
            c.name AS company_name, 
            c.syncro_company_id,
            r.permissions AS role_permissions
        FROM user_companies AS uc
        INNER JOIN companies AS c ON c.id = uc.company_id
        LEFT JOIN effective_company_memberships AS m
            ON m.company_id = uc.company_id AND m.user_id = uc.user_id AND m.status = 'active'
        LEFT JOIN roles AS r ON r.id = m.role_id
        WHERE uc.user_id = %s
        ORDER BY c.name
        """,
        (user_id,),
    )
    companies: List[dict[str, Any]] = []
    seen_company_ids: set[int] = set()
    for row in rows:
        normalised = _normalise(row)
        normalised["company_name"] = row.get("company_name")
        if "syncro_company_id" in row:
            normalised["syncro_company_id"] = row.get("syncro_company_id")
        _enrich_with_role_permissions(normalised, row.get("role_permissions"))
        company_id = normalised.get("company_id")
        if company_id is not None:
            seen_company_ids.add(int(company_id))
        companies.append(normalised)

    membership_rows = await db.fetch_all(
        """
        SELECT
            m.user_id,
            m.company_id,
            c.name AS company_name,
            c.syncro_company_id,
            m.role_id,
            r.name AS role_name,
            m.staff_permission,
            r.permissions AS role_permissions
        FROM effective_company_memberships AS m
        INNER JOIN companies AS c ON c.id = m.company_id
        INNER JOIN roles AS r ON r.id = m.role_id
        WHERE m.user_id = %s AND m.status = 'active'
        ORDER BY c.name
        """,
        (user_id,),
    )
    for row in membership_rows:
        membership_company = _membership_row_to_user_company(row)
        company_id = membership_company.get("company_id")
        if company_id is None or int(company_id) in seen_company_ids:
            continue
        seen_company_ids.add(int(company_id))
        companies.append(membership_company)

    companies.sort(
        key=lambda company: (
            (company.get("company_name") or "").lower(),
            int(company.get("company_id") or 0),
        )
    )
    return companies


async def assign_user_to_company(
    *,
    user_id: int,
    company_id: int,
    can_manage_licenses: bool = False,
    can_manage_staff: bool = False,
    staff_permission: int = 0,
    can_manage_office_groups: bool = False,
    can_manage_issues: bool = False,
    can_manage_assets: bool = False,
    can_manage_invoices: bool = False,
    can_order_licenses: bool = False,
    can_access_shop: bool = False,
    can_access_cart: bool = False,
    can_access_orders: bool = False,
    can_access_quotes: bool = False,
    can_access_forms: bool = False,
    is_admin: bool = False,
) -> None:
    staff_permission_value = _normalize_staff_access_scope(staff_permission)
    can_manage_staff_flag = 1 if can_manage_staff else 0
    await db.execute(
        """
        INSERT INTO user_companies (
            user_id,
            company_id,
            can_manage_licenses,
            can_manage_staff,
            staff_permission,
            can_manage_office_groups,
            can_manage_issues,
            can_manage_assets,
            can_manage_invoices,
            can_order_licenses,
            can_access_shop,
            can_access_cart,
            can_access_orders,
            can_access_quotes,
            can_access_forms,
            is_admin
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON DUPLICATE KEY UPDATE
            can_manage_licenses = VALUES(can_manage_licenses),
            can_manage_staff = VALUES(can_manage_staff),
            staff_permission = VALUES(staff_permission),
            can_manage_office_groups = VALUES(can_manage_office_groups),
            can_manage_issues = VALUES(can_manage_issues),
            can_manage_assets = VALUES(can_manage_assets),
            can_manage_invoices = VALUES(can_manage_invoices),
            can_order_licenses = VALUES(can_order_licenses),
            can_access_shop = VALUES(can_access_shop),
            can_access_cart = VALUES(can_access_cart),
            can_access_orders = VALUES(can_access_orders),
            can_access_quotes = VALUES(can_access_quotes),
            can_access_forms = VALUES(can_access_forms),
            is_admin = VALUES(is_admin)
        """,
        (
            user_id,
            company_id,
            1 if can_manage_licenses else 0,
            can_manage_staff_flag,
            staff_permission_value,
            1 if can_manage_office_groups else 0,
            1 if can_manage_issues else 0,
            1 if can_manage_assets else 0,
            1 if can_manage_invoices else 0,
            1 if can_order_licenses else 0,
            1 if can_access_shop else 0,
            1 if can_access_cart else 0,
            1 if can_access_orders else 0,
            1 if can_access_quotes else 0,
            1 if can_access_forms else 0,
            1 if is_admin else 0,
        ),
    )
    await _ensure_company_membership(company_id, user_id)


async def upsert_user_company(
    *,
    user_id: int,
    company_id: int,
    can_manage_staff: bool = False,
    staff_permission: int = 0,
    is_admin: bool = False,
) -> None:
    await assign_user_to_company(
        user_id=user_id,
        company_id=company_id,
        can_manage_staff=can_manage_staff,
        staff_permission=staff_permission,
        is_admin=is_admin,
    )


async def list_assignments(company_id: int | None = None) -> List[dict[str, Any]]:
    sql = """
        SELECT
            uc.*,
            m.staff_permission AS job_title_staff_permission,
            m.job_title AS membership_job_title,
            u.email,
            u.first_name,
            u.last_name,
            c.name AS company_name,
            c.is_vip,
            m.id AS membership_id,
            m.role_id AS membership_role_id,
            r.name AS membership_role_name,
            r.permissions AS role_permissions
        FROM user_companies AS uc
        INNER JOIN users AS u ON u.id = uc.user_id
        INNER JOIN companies AS c ON c.id = uc.company_id
        LEFT JOIN effective_company_memberships AS m
            ON m.company_id = uc.company_id AND m.user_id = uc.user_id
        LEFT JOIN roles AS r ON r.id = m.role_id
    """
    params: list[Any] = []
    if company_id is not None:
        sql += " WHERE uc.company_id = %s"
        params.append(company_id)
    sql += " ORDER BY u.email, c.name"
    rows = await db.fetch_all(sql, tuple(params))
    assignments: List[dict[str, Any]] = []
    for row in rows:
        normalised = _normalise(row)
        normalised["email"] = row.get("email")
        normalised["first_name"] = row.get("first_name")
        normalised["last_name"] = row.get("last_name")
        normalised["company_name"] = row.get("company_name")
        normalised["membership_id"] = (
            int(row["membership_id"])
            if row.get("membership_id") is not None
            else None
        )
        normalised["membership_role_id"] = (
            int(row["membership_role_id"])
            if row.get("membership_role_id") is not None
            else None
        )
        normalised["membership_role_name"] = row.get("membership_role_name")
        if "is_vip" in row and row.get("is_vip") is not None:
            try:
                normalised["is_vip"] = bool(int(row.get("is_vip")))
            except (TypeError, ValueError):
                normalised["is_vip"] = False
        _enrich_with_role_permissions(normalised, row.get("role_permissions"))
        assignments.append(normalised)
    return assignments


async def update_permission(
    *, user_id: int, company_id: int, field: str, value: bool
) -> None:
    if field not in _PERMISSION_FIELDS:
        raise ValueError(f"Unsupported permission field: {field}")
    # `field` is validated against the explicit permission-field allowlist above; values remain bound.
    await db.execute(  # nosec B608
        "UPDATE user_companies SET " + field + " = %s WHERE user_id = %s AND company_id = %s",  # nosec B608
        (1 if value else 0, user_id, company_id),
    )


async def update_staff_permission(
    *, user_id: int, company_id: int, permission: int
) -> None:
    permission_value = _normalize_staff_access_scope(permission)
    await db.execute(
        """
        UPDATE user_companies
        SET staff_permission = %s
        WHERE user_id = %s AND company_id = %s
        """,
        (
            permission_value,
            user_id,
            company_id,
        ),
    )


async def remove_assignment(*, user_id: int, company_id: int) -> None:
    await db.execute(
        "DELETE FROM user_companies WHERE user_id = %s AND company_id = %s",
        (user_id, company_id),
    )
    await _suspend_company_membership(company_id, user_id)
