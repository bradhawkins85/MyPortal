"""The company staff list as the Staff page shows it: filtered, sorted and paged."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from app.core.database import db
from app.repositories import staff as staff_repo
from app.repositories import staff_custom_fields as staff_custom_fields_repo
from app.repositories.email_match import email_match
from app.repositories.staff_onboarding_workflows import EXECUTION_STATE_ORDER

_FIRST_NAME = "LOWER(COALESCE(s.first_name, ''))"
_LAST_NAME = "LOWER(COALESCE(s.last_name, ''))"

_LATEST_WORKFLOW = (
    " FROM staff_onboarding_workflow_executions AS latest WHERE latest.staff_id = e.staff_id"
    " ORDER BY latest.requested_at DESC, latest.id DESC LIMIT 1)"
)
# The workflow the page shows for someone: of those started by their latest
# request, the one staff_workflow_repo.list_executions_for_staff_ids picks.
_SHOWN_WORKFLOW = (
    " FROM staff_onboarding_workflow_executions AS e WHERE e.staff_id = s.id"
    " AND (e.id = (SELECT latest.id" + _LATEST_WORKFLOW
    + " OR e.request_batch = (SELECT latest.request_batch" + _LATEST_WORKFLOW + ")"
    " ORDER BY CASE e.state "
    + " ".join(f"WHEN '{state}' THEN {rank}" for state, rank in EXECUTION_STATE_ORDER.items())
    + " ELSE 4 END, e.id DESC LIMIT 1"
)

# Column keys on the Staff page, and the SQL each one sorts by.
STAFF_SORTS: dict[str, str] = {
    "first-name": _FIRST_NAME,
    "last-name": _LAST_NAME,
    "email": "LOWER(COALESCE(s.email, ''))",
    "mobile": "COALESCE(s.mobile_phone, '')",
    "code": "COALESCE(svc.code, '')",
    "onboarded": "s.date_onboarded",
    "m365-sign-in": "s.m365_last_sign_in",
    "onboarding-workflow": (
        "LOWER(COALESCE((SELECT e.state" + _SHOWN_WORKFLOW + "), s.onboarding_status, 'requested'))"
    ),
    "enabled": "s.enabled",
}
PORTAL_LAST_LOGIN_SORT = "portal-last-login"
CUSTOM_SORT_PREFIX = "custom-"

# Where each kind of custom field keeps its value; anything else is text.
_CUSTOM_VALUE_COLUMNS = {"checkbox": "COALESCE(v.value_boolean, 0)", "date": "v.value_date"}

_SOURCE = " FROM staff AS s LEFT JOIN staff_verification_codes AS svc ON svc.staff_id = s.id"


@dataclass(frozen=True)
class StaffFilters:
    company_id: int
    enabled: bool | None = None
    include_ex_staff: bool = False
    # Staff whose address is on another domain are left out; empty allows all.
    email_domains: frozenset[str] = frozenset()
    department: str | None = None
    search: str = ""
    # Custom fields the viewer may see, by name. Only these are searched,
    # sorted by or returned.
    custom_fields: Mapping[str, dict[str, Any]] = field(default_factory=dict)
    awaiting_offboarding_approval: bool = False


def _portal_last_login() -> str:
    return (
        "(SELECT MAX(u.last_login_at) FROM users AS u WHERE " + email_match("u.email", "s.email")  # nosec B608 - fixed SQL
        + " AND (u.company_id = s.company_id OR COALESCE(u.is_super_admin, 0) = 1))"
    )


def _where(filters: StaffFilters) -> tuple[str, list[Any]]:
    clauses = ["s.company_id = ?"]
    params: list[Any] = [filters.company_id]
    if filters.enabled is not None:
        clauses.append("s.enabled = ?")
        params.append(1 if filters.enabled else 0)
    if not filters.include_ex_staff:
        clauses.append("s.is_ex_staff = 0")
        clauses.append("LOWER(SUBSTR(COALESCE(s.email, ''), 1, 8)) <> 'package_'")
    if filters.email_domains:
        options = ["TRIM(COALESCE(s.email, '')) = ''"]
        for domain in sorted(filters.email_domains):
            options.append("SUBSTR(LOWER(TRIM(s.email)), ?) = ?")
            params.extend([-(len(domain) + 1), "@" + domain])
        clauses.append("(" + " OR ".join(options) + ")")
    if filters.department is not None:
        clauses.append("LOWER(TRIM(COALESCE(s.department, ''))) = ?")
        params.append(filters.department.strip().lower())
    if filters.awaiting_offboarding_approval:
        clauses.append(
            "(LOWER(TRIM(COALESCE(s.account_action, ''))) = 'offboard requested'"
            " OR LOWER(TRIM(COALESCE(s.onboarding_status, ''))) = 'offboarding_awaiting_approval')"
        )
    field_ids = [int(definition["id"]) for definition in filters.custom_fields.values()]
    # Each word may match a different field, so "jane sales" finds Jane in Sales.
    for word in filters.search.split()[:10]:
        like = f"%{word}%"
        options = [
            "s.first_name LIKE ?", "s.last_name LIKE ?", "s.email LIKE ?", "s.mobile_phone LIKE ?",
            "s.department LIKE ?", "s.job_title LIKE ?", "svc.code LIKE ?",
            "EXISTS (SELECT 1 FROM staff_phone_numbers AS p WHERE p.staff_id = s.id AND p.phone LIKE ?)",
        ]
        params.extend([like] * len(options))
        if field_ids:
            options.append(
                "EXISTS (SELECT 1 FROM staff_custom_field_values AS v WHERE v.staff_id = s.id"  # nosec B608 - placeholders only
                " AND v.field_definition_id IN (" + ", ".join(["?"] * len(field_ids)) + ") AND v.value_text LIKE ?)"
            )
            params.extend([*field_ids, like])
        clauses.append("(" + " OR ".join(options) + ")")
    return " WHERE " + " AND ".join(clauses), params


def _sort_column(filters: StaffFilters, sort: str) -> tuple[str, list[Any]]:
    if sort in STAFF_SORTS:
        return STAFF_SORTS[sort], []
    if sort == PORTAL_LAST_LOGIN_SORT:
        return _portal_last_login(), []
    definition = filters.custom_fields.get(sort.removeprefix(CUSTOM_SORT_PREFIX))
    if definition is None or not sort.startswith(CUSTOM_SORT_PREFIX):
        raise ValueError("Unsupported staff sort")
    value = _CUSTOM_VALUE_COLUMNS.get(str(definition.get("field_type")), "LOWER(v.value_text)")
    return (
        "(SELECT " + value + " FROM staff_custom_field_values AS v"  # nosec B608 - fixed fragments, bound values
        " WHERE v.staff_id = s.id AND v.field_definition_id = ?)",
        [int(definition["id"])],
    )


async def count_staff(filters: StaffFilters) -> int:
    where, params = _where(filters)
    row = await db.fetch_one(
        "SELECT COUNT(*) AS count" + _SOURCE + where,  # nosec B608 - fixed fragments, bound values
        tuple(params),
    )
    return int(row["count"]) if row else 0


async def list_staff(
    filters: StaffFilters,
    *,
    limit: int | None = None,
    offset: int = 0,
    sort: str = "last-name",
    descending: bool = False,
    include_portal_last_login: bool = False,
) -> list[dict[str, Any]]:
    """Return matching staff; without a ``limit``, all of them."""
    where, params = _where(filters)
    column, sort_params = _sort_column(filters, sort)
    way = " DESC" if descending else " ASC"
    # The id settles ties, so nobody is repeated or skipped between pages.
    order_by = ", ".join(part + way for part in (column, _LAST_NAME, _FIRST_NAME, "s.id"))
    sql = "SELECT s.*, svc.code AS verification_code, svc.admin_name AS verification_admin_name"
    if include_portal_last_login:
        sql += ", " + _portal_last_login() + " AS portal_last_login_at"
    sql += _SOURCE + where + " ORDER BY " + order_by
    params.extend(sort_params)
    if limit is not None:
        sql += " LIMIT ? OFFSET ?"
        params.extend([limit, offset])
    members = [staff_repo._map_staff_row(row) for row in await db.fetch_all(sql, tuple(params))]
    values = await staff_custom_fields_repo.get_all_staff_field_values(
        filters.company_id, [int(member["id"]) for member in members]
    )
    for member in members:
        member["custom_fields"] = {
            name: value
            for name, value in values.get(int(member["id"]), {}).items()
            if name in filters.custom_fields
        }
    return members
