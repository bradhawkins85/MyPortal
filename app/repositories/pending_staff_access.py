from __future__ import annotations

from collections.abc import Iterable
from typing import Any, Optional

from app.core.database import db

_STAFF_PERMISSION_NONE = 0
_STAFF_PERMISSION_DEPARTMENT = 1
_STAFF_PERMISSION_ALL = 3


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
    "is_admin",
}


def _normalise(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    normalised = dict(row)
    for key in _BOOLEAN_FIELDS:
        if key in normalised:
            normalised[key] = bool(int(normalised.get(key, 0)))
    if "staff_permission" in normalised and normalised["staff_permission"] is not None:
        normalised["staff_permission"] = _normalize_staff_access_scope(normalised["staff_permission"])
    if "company_id" in normalised and normalised["company_id"] is not None:
        normalised["company_id"] = int(normalised["company_id"])
    if "staff_id" in normalised and normalised["staff_id"] is not None:
        normalised["staff_id"] = int(normalised["staff_id"])
    if "role_id" in normalised and normalised["role_id"] is not None:
        normalised["role_id"] = int(normalised["role_id"])
    return normalised


async def upsert_assignment(
    *,
    staff_id: int,
    company_id: int,
    staff_permission: int = 0,
    can_manage_staff: bool = False,
    can_manage_licenses: bool = False,
    can_manage_assets: bool = False,
    can_manage_invoices: bool = False,
    can_manage_office_groups: bool = False,
    can_manage_issues: bool = False,
    can_order_licenses: bool = False,
    can_access_shop: bool = False,
    can_access_cart: bool = False,
    can_access_orders: bool = False,
    can_access_quotes: bool = False,
    can_access_forms: bool = False,
    is_admin: bool = False,
    role_id: int | None = None,
) -> dict[str, Any]:
    staff_permission_value = _normalize_staff_access_scope(staff_permission)
    await db.execute(
        """
        INSERT INTO pending_staff_access (
            staff_id,
            company_id,
            staff_permission,
            can_manage_staff,
            can_manage_licenses,
            can_manage_assets,
            can_manage_invoices,
            can_manage_office_groups,
            can_manage_issues,
            can_order_licenses,
            can_access_shop,
            can_access_cart,
            can_access_orders,
            can_access_quotes,
            can_access_forms,
            is_admin,
            role_id
        ) VALUES (
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
        )
        ON DUPLICATE KEY UPDATE
            staff_permission = VALUES(staff_permission),
            can_manage_staff = VALUES(can_manage_staff),
            can_manage_licenses = VALUES(can_manage_licenses),
            can_manage_assets = VALUES(can_manage_assets),
            can_manage_invoices = VALUES(can_manage_invoices),
            can_manage_office_groups = VALUES(can_manage_office_groups),
            can_manage_issues = VALUES(can_manage_issues),
            can_order_licenses = VALUES(can_order_licenses),
            can_access_shop = VALUES(can_access_shop),
            can_access_cart = VALUES(can_access_cart),
            can_access_orders = VALUES(can_access_orders),
            can_access_quotes = VALUES(can_access_quotes),
            can_access_forms = VALUES(can_access_forms),
            is_admin = VALUES(is_admin),
            role_id = VALUES(role_id)
        """,
        (
            staff_id,
            company_id,
            staff_permission_value,
            1 if can_manage_staff else 0,
            1 if can_manage_licenses else 0,
            1 if can_manage_assets else 0,
            1 if can_manage_invoices else 0,
            1 if can_manage_office_groups else 0,
            1 if can_manage_issues else 0,
            1 if can_order_licenses else 0,
            1 if can_access_shop else 0,
            1 if can_access_cart else 0,
            1 if can_access_orders else 0,
            1 if can_access_quotes else 0,
            1 if can_access_forms else 0,
            1 if is_admin else 0,
            role_id,
        ),
    )
    return await get_assignment(staff_id=staff_id, company_id=company_id)


async def get_assignment(*, staff_id: int, company_id: int) -> Optional[dict[str, Any]]:
    row = await db.fetch_one(
        """
        SELECT *
        FROM pending_staff_access
        WHERE staff_id = %s AND company_id = %s
        """,
        (staff_id, company_id),
    )
    return _normalise(row)


async def list_assignments_for_company(company_id: int) -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        """
        SELECT *
        FROM pending_staff_access
        WHERE company_id = %s
        """,
        (company_id,),
    )
    return [entry for entry in (_normalise(row) for row in rows) if entry]


async def list_assignments_by_company(
    company_ids: Iterable[int],
) -> dict[int, list[dict[str, Any]]]:
    """:func:`list_assignments_for_company` for many companies in one query."""
    identifiers = sorted({int(company_id) for company_id in company_ids})
    if not identifiers:
        return {}
    rows = await db.fetch_all(
        "SELECT * FROM pending_staff_access WHERE company_id IN ("  # nosec B608
        + ", ".join(["%s"] * len(identifiers))
        + ")",
        tuple(identifiers),
    )
    grouped: dict[int, list[dict[str, Any]]] = {}
    for entry in (_normalise(row) for row in rows):
        if entry:
            grouped.setdefault(int(entry["company_id"]), []).append(entry)
    return grouped


async def list_assignments_for_staff(staff_id: int) -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        """
        SELECT *
        FROM pending_staff_access
        WHERE staff_id = %s
        """,
        (staff_id,),
    )
    return [entry for entry in (_normalise(row) for row in rows) if entry]


async def delete_assignment(*, staff_id: int, company_id: int) -> None:
    await db.execute(
        "DELETE FROM pending_staff_access WHERE staff_id = %s AND company_id = %s",
        (staff_id, company_id),
    )
