from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Optional

from app.core.database import db
from app.core.request_cache import cached_per_request
from app.security.menu_permissions import compact_menu_permissions, menu_permissions_to_legacy

_ALLOWED_ROLE_UPDATE_COLUMNS = frozenset({"name", "description", "permissions", "is_system"})


@cached_per_request
async def list_roles() -> list[dict[str, Any]]:
    rows = await db.fetch_all("SELECT * FROM roles ORDER BY name")
    return [_normalise(row) for row in rows]


async def get_role_by_id(role_id: int) -> Optional[dict[str, Any]]:
    row = await db.fetch_one("SELECT * FROM roles WHERE id = %s", (role_id,))
    if not row:
        return None
    return _normalise(row)


async def get_role_by_name(name: str) -> Optional[dict[str, Any]]:
    row = await db.fetch_one("SELECT * FROM roles WHERE name = %s", (name,))
    if not row:
        return None
    return _normalise(row)


async def create_role(*, name: str, description: str | None = None, permissions: Any | None = None, is_system: bool = False) -> dict[str, Any]:
    now = datetime.utcnow()
    await db.execute(
        """
        INSERT INTO roles (name, description, permissions, is_system, created_at, updated_at)
        VALUES (%s, %s, %s, %s, %s, %s)
        """,
        (
            name,
            description,
            json.dumps(compact_menu_permissions(permissions or {})),
            1 if is_system else 0,
            now,
            now,
        ),
    )
    created = await get_role_by_name(name)
    if not created:
        raise RuntimeError("Failed to create role")
    return created


async def update_role(role_id: int, **updates: Any) -> dict[str, Any]:
    unknown = set(updates) - _ALLOWED_ROLE_UPDATE_COLUMNS
    if unknown:
        raise ValueError(f"Unsupported role fields: {', '.join(sorted(unknown))}")
    if not updates:
        role = await get_role_by_id(role_id)
        if not role:
            raise ValueError("Role not found")
        return role
    columns = []
    params: list[Any] = []
    for column, value in updates.items():
        if column == "permissions" and value is not None:
            value = json.dumps(compact_menu_permissions(value))
        columns.append(f"{column} = %s")
        params.append(value)
    columns.append("updated_at = %s")
    params.append(datetime.utcnow())
    params.append(role_id)
    sql = f"UPDATE roles SET {', '.join(columns)} WHERE id = %s"  # nosec B608
    await db.execute(sql, tuple(params))
    updated = await get_role_by_id(role_id)
    if not updated:
        raise ValueError("Role not found after update")
    return updated


async def count_members_by_role() -> dict[int, int]:
    rows = await db.fetch_all(
        "SELECT role_id, COUNT(*) AS member_count FROM company_memberships GROUP BY role_id"
    )
    return {int(row["role_id"]): int(row["member_count"]) for row in rows if row.get("role_id") is not None}


async def list_members_for_role(role_id: int) -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        """
        SELECT m.id AS membership_id, m.user_id, m.company_id, m.status,
               u.email, u.first_name, u.last_name, c.name AS company_name
        FROM company_memberships AS m
        INNER JOIN users AS u ON u.id = m.user_id
        INNER JOIN companies AS c ON c.id = m.company_id
        WHERE m.role_id = %s
        ORDER BY c.name, u.first_name, u.last_name, u.email
        """,
        (role_id,),
    )
    members: list[dict[str, Any]] = []
    for row in rows:
        first = (row.get("first_name") or "").strip()
        last = (row.get("last_name") or "").strip()
        email = row.get("email") or ""
        members.append(
            {
                "membership_id": int(row["membership_id"]),
                "user_id": int(row["user_id"]),
                "company_id": int(row["company_id"]),
                "company_name": row.get("company_name") or "",
                "name": " ".join(part for part in (first, last) if part) or email,
                "email": email,
                "status": row.get("status") or "active",
            }
        )
    return members


async def delete_role(role_id: int) -> None:
    await db.execute("DELETE FROM roles WHERE id = %s", (role_id,))


def _normalise(row: dict[str, Any]) -> dict[str, Any]:
    permissions_raw = row.get("permissions")
    if isinstance(permissions_raw, str):
        try:
            decoded_permissions = json.loads(permissions_raw)
        except json.JSONDecodeError:
            decoded_permissions = {}
    else:
        decoded_permissions = permissions_raw or {}
    permissions = compact_menu_permissions(decoded_permissions)
    return {
        **row,
        "permissions": permissions,
        "menu_permissions": permissions,
        "legacy_permissions": menu_permissions_to_legacy(decoded_permissions),
        "is_system": bool(row.get("is_system", 0)),
    }
