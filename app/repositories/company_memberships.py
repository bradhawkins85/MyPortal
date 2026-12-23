from __future__ import annotations

import json
from datetime import datetime
from typing import Any, List, Optional

from app.core.database import db
from app.core.request_cache import cached_per_request
from app.repositories import users as user_repo
from app.repositories import user_permissions as user_permissions_repo
from app.security.menu_permissions import compact_menu_permissions, menu_permissions_to_legacy

_VALID_STATUSES = {"invited", "active", "suspended"}
_ALLOWED_MEMBERSHIP_UPDATE_COLUMNS = frozenset({
    "company_id", "user_id", "role_id", "status", "invited_by", "invited_at",
    "joined_at", "last_seen_at",
})


async def list_company_memberships(company_id: int) -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        """
        SELECT m.*, u.email AS user_email, u.first_name, u.last_name, r.name AS role_name, r.permissions
        FROM effective_company_memberships AS m
        INNER JOIN users AS u ON u.id = m.user_id
        INNER JOIN roles AS r ON r.id = m.role_id
        WHERE m.company_id = %s
        ORDER BY u.email
        """,
        (company_id,),
    )
    result = []
    direct = await user_permissions_repo.list_company_permissions_by_user(company_id) if rows else {}
    for row in rows:
        membership = _normalise_membership(row)
        # Add user-specific permissions
        user_permissions = direct.get(int(membership["user_id"]), [])
        membership["user_permissions"] = user_permissions
        # Combine role and user permissions for total permissions
        membership["combined_permissions"] = _combined_permission_names(
            membership.get("permissions"), user_permissions
        )
        result.append(membership)
    return result


async def get_membership_by_id(membership_id: int) -> Optional[dict[str, Any]]:
    row = await db.fetch_one(
        """
        SELECT m.*, u.email AS user_email, u.first_name, u.last_name, r.name AS role_name, r.permissions
        FROM company_memberships AS m
        INNER JOIN users AS u ON u.id = m.user_id
        INNER JOIN roles AS r ON r.id = m.role_id
        WHERE m.id = %s
        """,
        (membership_id,),
    )
    if not row:
        return None
    membership = _normalise_membership(row)
    # Add user-specific permissions
    user_permissions = await user_permissions_repo.list_user_permissions(
        membership["user_id"], membership["company_id"]
    )
    membership["user_permissions"] = user_permissions
    # Combine role and user permissions
    membership["combined_permissions"] = _combined_permission_names(
        membership.get("permissions"), user_permissions
    )
    return membership


@cached_per_request
async def get_membership_by_company_user(company_id: int, user_id: int) -> Optional[dict[str, Any]]:
    row = await db.fetch_one(
        """
        SELECT m.*, u.email AS user_email, u.first_name, u.last_name, r.name AS role_name, r.permissions
        FROM effective_company_memberships AS m
        INNER JOIN users AS u ON u.id = m.user_id
        INNER JOIN roles AS r ON r.id = m.role_id
        WHERE m.company_id = %s AND m.user_id = %s
        """,
        (company_id, user_id),
    )
    if not row:
        return None
    return _normalise_membership(row)


@cached_per_request
async def list_memberships_for_user(user_id: int, *, status: str | None = "active") -> List[dict[str, Any]]:
    rows = await db.fetch_all(
        """
        SELECT m.*, u.email AS user_email, u.first_name, u.last_name, r.name AS role_name, r.permissions
        FROM effective_company_memberships AS m
        INNER JOIN users AS u ON u.id = m.user_id
        INNER JOIN roles AS r ON r.id = m.role_id
        WHERE m.user_id = %s AND (%s IS NULL OR m.status = %s)
        ORDER BY m.company_id
        """,
        (user_id, status, status),
    )
    return [_normalise_membership(row) for row in rows]


async def create_membership(
    *,
    company_id: int,
    user_id: int,
    role_id: int,
    status: str = "active",
    invited_by: int | None = None,
) -> dict[str, Any]:
    if status not in _VALID_STATUSES:
        raise ValueError("Invalid membership status")
    now = datetime.utcnow()
    joined_at: datetime | None = None
    if status == "active":
        joined_at = now
    await db.execute(
        """
        INSERT INTO company_memberships (company_id, user_id, role_id, status, invited_by, invited_at, joined_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        """,
        (
            company_id,
            user_id,
            role_id,
            status,
            invited_by,
            now,
            joined_at,
        ),
    )
    created = await get_membership_by_company_user(company_id, user_id)
    if not created:
        raise RuntimeError("Failed to create membership")
    return created


async def update_membership(membership_id: int, **updates: Any) -> dict[str, Any]:
    unknown = set(updates) - _ALLOWED_MEMBERSHIP_UPDATE_COLUMNS
    if unknown:
        raise ValueError(f"Unsupported membership fields: {', '.join(sorted(unknown))}")
    if not updates:
        membership = await get_membership_by_id(membership_id)
        if not membership:
            raise ValueError("Membership not found")
        return membership

    params: list[Any] = []
    columns: list[str] = []
    status = updates.get("status")
    if status is not None:
        if status not in _VALID_STATUSES:
            raise ValueError("Invalid membership status")
    for column, value in updates.items():
        if column == "status" and value == "active":
            columns.append("joined_at = IFNULL(joined_at, %s)")
            params.append(datetime.utcnow())
        columns.append(column + " = %s")
        params.append(value)
    params.append(membership_id)
    sql = "UPDATE company_memberships SET " + ", ".join(columns) + " WHERE id = %s"  # nosec B608
    await db.execute(sql, tuple(params))
    updated = await get_membership_by_id(membership_id)
    if not updated:
        raise ValueError("Membership not found after update")
    return updated


async def delete_membership(membership_id: int) -> None:
    await db.execute("DELETE FROM company_memberships WHERE id = %s", (membership_id,))


async def get_first_membership_with_permission(user_id: int, permission: str) -> Optional[dict[str, Any]]:
    """Return the first active membership whose role grants ``permission``.

    Role permissions may be stored as legacy string lists or as the newer
    tri-state menu permission map, so this uses the same permission matching
    logic as :func:`user_has_permission_in_any_company`.
    """

    memberships = await list_memberships_for_user(user_id, status="active")
    for membership in memberships:
        if _permission_matches(membership.get("permissions") or [], permission):
            return membership
    return None


async def user_has_company_permission(user_id: int, company_id: int | None, permission: str) -> bool:
    """Return whether the user holds ``permission`` in ``company_id``.

    This is the check for anything that belongs to a company. It looks only at
    the active membership of that company: its role, plus permissions given to
    the user there directly. Super admins hold every permission, and a role a
    super admin is previewing decides on its own.
    """
    from app.services.role_switching import effective_role_has_permission

    simulated_decision = effective_role_has_permission(permission)
    if simulated_decision is not None:
        return simulated_decision

    user_record = await user_repo.get_user_by_id(user_id)
    if user_record and bool(user_record.get("is_super_admin")):
        return True

    if company_id is None:
        return False

    membership = await get_membership_by_company_user(company_id, user_id)
    if not membership or membership.get("status") != "active":
        return False
    if permission in (membership.get("legacy_permissions") or []):
        return True

    direct = await user_permissions_repo.list_user_permissions(user_id, company_id)
    return _permission_matches(direct, permission)


async def user_has_permission_in_any_company(user_id: int, permission: str) -> bool:
    """Return whether the user holds ``permission`` in at least one company.

    The answer says nothing about any particular company, so never use it to
    decide access to one company's data: use :func:`user_has_company_permission`.
    It is for permissions that cover every company by design, such as
    ``helpdesk.technician``. ``tests/test_company_permission_checks.py`` lists
    the code allowed to call it.
    """
    # A selected Super Admin simulation role is authoritative for this request:
    # do not fall through to the account's real Super Admin bypass or direct
    # user grants.
    from app.services.role_switching import effective_role_has_permission

    simulated_decision = effective_role_has_permission(permission)
    if simulated_decision is not None:
        return simulated_decision
    # Check if user is super admin first
    user_record = await user_repo.get_user_by_id(user_id)
    if user_record and bool(user_record.get("is_super_admin")):
        return True

    # Check role-based permissions from memberships. Roles may be stored as the
    # current tri-state menu permission map or as the older list of permission
    # strings, so always expand to the legacy permission names before matching.
    memberships = await list_memberships_for_user(user_id, status="active")
    if any(_permission_matches(m.get("permissions") or [], permission) for m in memberships):
        return True

    # Then permissions given to the user directly, which count only for
    # companies where they are an active member.
    company_ids = {int(m["company_id"]) for m in memberships if m.get("company_id")}
    if not company_ids:
        return False
    direct = await user_permissions_repo.list_permissions_by_company(user_id)
    return any(
        _permission_matches(permissions, permission)
        for company_id, permissions in direct.items()
        if company_id in company_ids
    )


async def user_has_role_permission(user_id: int, permission: str) -> bool:
    """Return whether a user is a Super Admin or an active role grants a permission.

    Unlike :func:`user_has_permission_in_any_company`, this deliberately excludes per-user
    grants.  It is intended for eligibility rules, such as ticket assignment,
    that explicitly require membership of a qualifying role.
    """
    user_record = await user_repo.get_user_by_id(user_id)
    if user_record and bool(user_record.get("is_super_admin")):
        return True

    memberships = await list_memberships_for_user(user_id, status="active")
    return any(
        _permission_matches(membership.get("permissions") or [], permission)
        for membership in memberships
    )


@cached_per_request
async def list_users_with_permission(permission: str) -> List[dict[str, Any]]:
    """Return role-qualified users and Super Admins for privileged selectors.

    Super Admin accounts intentionally remain eligible even when they have no
    active membership carrying ``permission``.  Ticket assignment selectors
    use this helper, and administrators must be assignable without weakening
    the role-permission filter for ordinary users.
    """
    rows = await db.fetch_all(
        """
        SELECT
            u.id AS user_id,
            u.email,
            u.first_name,
            u.last_name,
            u.mobile_phone,
            u.company_id,
            u.is_super_admin,
            r.permissions
        FROM users AS u
        LEFT JOIN effective_company_memberships AS m
            ON m.user_id = u.id
            AND LOWER(m.status) = 'active'
        LEFT JOIN roles AS r ON r.id = m.role_id
        WHERE m.user_id IS NOT NULL OR u.is_super_admin = 1
        ORDER BY u.email
        """,
    )

    eligible_users: dict[int, dict[str, Any]] = {}
    for row in rows:
        permissions_raw = row.get("permissions")
        if isinstance(permissions_raw, str):
            try:
                permissions = json.loads(permissions_raw)
            except json.JSONDecodeError:
                permissions = []
        else:
            permissions = permissions_raw or []

        is_super_admin = bool(row.get("is_super_admin", 0))
        if not _permission_matches(permissions, permission) and not is_super_admin:
            continue

        try:
            user_id = int(row.get("user_id"))
        except (TypeError, ValueError):
            continue

        eligible_users[user_id] = {
            "id": user_id,
            "email": row.get("email"),
            "first_name": row.get("first_name"),
            "last_name": row.get("last_name"),
            "mobile_phone": row.get("mobile_phone"),
            "company_id": row.get("company_id"),
            "is_super_admin": is_super_admin,
        }

    def _sort_key(record: dict[str, Any]) -> tuple[str, int]:
        email = record.get("email") or ""
        return (email.lower(), record["id"])

    return sorted(eligible_users.values(), key=_sort_key)


async def list_user_ids_with_direct_permission(permission: str) -> set[int]:
    """Return users granted ``permission`` personally, not through a role.

    As in :func:`user_has_permission_in_any_company`, a personal grant counts only for a
    company where the user is an active member.
    """
    rows = await db.fetch_all(
        """
        SELECT up.user_id, up.permission
        FROM user_permissions AS up
        INNER JOIN effective_company_memberships AS m
            ON m.user_id = up.user_id
            AND m.company_id = up.company_id
            AND m.status = 'active'
        """
    )
    return {int(row["user_id"]) for row in rows if _permission_matches([row["permission"]], permission)}


async def list_impersonatable_memberships() -> list[dict[str, Any]]:
    # Get users with active memberships
    rows = await db.fetch_all(
        """
        SELECT
            m.id AS membership_id,
            m.user_id,
            m.company_id,
            m.status,
            u.email,
            u.first_name,
            u.last_name,
            u.is_super_admin,
            c.name AS company_name,
            r.name AS role_name,
            r.permissions,
            0 AS is_admin
        FROM effective_company_memberships AS m
        INNER JOIN users AS u ON u.id = m.user_id
        INNER JOIN roles AS r ON r.id = m.role_id
        LEFT JOIN companies AS c ON c.id = m.company_id
        
        UNION
        
        -- Also include users with pending staff access who have registered
        -- but exclude if they already have a membership record
        SELECT
            NULL AS membership_id,
            u.id AS user_id,
            p.company_id,
            'pending' AS status,
            u.email,
            u.first_name,
            u.last_name,
            u.is_super_admin,
            c.name AS company_name,
            r.name AS role_name,
            r.permissions,
            p.is_admin
        FROM pending_staff_access AS p
        INNER JOIN staff AS s ON s.id = p.staff_id
        INNER JOIN users AS u ON LOWER(u.email) = LOWER(s.email)
        LEFT JOIN companies AS c ON c.id = p.company_id
        LEFT JOIN roles AS r ON r.id = p.role_id
        WHERE (p.role_id IS NOT NULL OR p.is_admin = 1)
        AND NOT EXISTS (
            SELECT 1 FROM effective_company_memberships AS m2
            WHERE m2.user_id = u.id AND m2.company_id = p.company_id
        )
        
        ORDER BY LOWER(email), user_id, company_name
        """,
    )
    return [dict(row) for row in rows]


def _decode_permissions(raw: Any) -> Any:
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return []
    return raw or []


def _legacy_permission_set(raw: Any) -> set[str]:
    decoded = _decode_permissions(raw)
    direct_permissions = (
        {item for item in decoded if isinstance(item, str)}
        if isinstance(decoded, list)
        else set()
    )
    return direct_permissions | set(menu_permissions_to_legacy(decoded))


def _permission_matches(raw: Any, permission: str) -> bool:
    return permission in _legacy_permission_set(raw)


def _combined_permission_names(role_permissions: Any, user_permissions: Any) -> list[str]:
    """Return hashable legacy permission names from mixed stored payloads.

    Role permissions can be either the legacy string list or the current
    tri-state menu mapping.  Normalising before combining prevents mapping
    entries from being inserted into a set when older or partially migrated
    role records contain object-shaped list items.
    """
    return sorted(
        _legacy_permission_set(role_permissions)
        | _legacy_permission_set(user_permissions)
    )


def _normalise_membership(row: dict[str, Any]) -> dict[str, Any]:
    permissions = _decode_permissions(row.get("permissions"))
    menu_permissions = compact_menu_permissions(permissions)
    return {
        **row,
        "permissions": permissions,
        "menu_permissions": menu_permissions,
        "legacy_permissions": sorted(_legacy_permission_set(permissions)),
        "is_active": row.get("status") == "active",
    }
