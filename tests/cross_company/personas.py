"""The people and keys of company A that try to reach company B.

Technicians and super admins are not here: both work across every company by
design. The super admin run is the control that proves the probe can see
company B's data at all.
"""

from __future__ import annotations

import json
from typing import Any

from .database import COMPANY_A, Database

_FIRST_USER = 810001


def _all_permissions() -> dict[str, str]:
    """Every permission a company can be given, without the technician ones."""
    from app.security.menu_permissions import MENU_PERMISSIONS

    technicians_only = {"menu.admin.technician", "helpdesk.technician", "company.switch_all"}
    return {item.key: "write" for item in MENU_PERMISSIONS if item.key not in technicians_only}


def roles() -> dict[str, Any]:
    """Persona name -> the id of a built-in role, or the permissions of one made for the test."""
    return {
        "owner": 1,
        "administrator": 2,
        "member": 3,
        "every_permission": _all_permissions(),
        "no_permissions": {},
    }


API_KEY = "limited_api_key"
SUPER_ADMIN = "super_admin"
NAMES = ("owner", "administrator", "member", "every_permission", "no_permissions", API_KEY)


def add_user(database: Database, name: str) -> int:
    user_id = _FIRST_USER + ([*roles(), SUPER_ADMIN]).index(name)
    database.execute(
        "INSERT INTO users (id, email, password_hash, first_name, last_name, company_id, is_super_admin, is_active) "
        "VALUES (%s, %s, 'x', %s, 'Tester', %s, %s, 1)",
        (user_id, f"{name.replace('_', '-')}@company-a.example", name, COMPANY_A, int(name == SUPER_ADMIN)),
    )
    database.execute(
        "INSERT INTO user_totp_authenticators (user_id, name, secret) VALUES (%s, 'App', 'JBSWY3DPEHPK3PXP')", (user_id,)
    )
    role = roles().get(name)
    if role is None:
        return user_id
    if not isinstance(role, int):
        database.execute(
            "INSERT INTO roles (id, name, permissions) VALUES (%s, %s, %s)",
            (user_id, f"probe-{name}", json.dumps(role)),
        )
        role = user_id
    database.execute(
        "INSERT INTO company_memberships (company_id, user_id, role_id, status) VALUES (%s, %s, %s, 'active')",
        (COMPANY_A, user_id, role),
    )
    switches = [
        column.name for column in database.columns["user_companies"] if column.lower.startswith(("can_", "is_"))
    ] + ["staff_permission"]
    level = {"every_permission": 1, "owner": 1, "administrator": 1}.get(name, 0)
    values = [3 if switch == "staff_permission" and level else level for switch in switches]
    names = ", ".join(f"`{switch}`" for switch in switches)
    marks = ", ".join("%s" for _ in switches)
    database.execute(
        f"INSERT INTO user_companies (user_id, company_id, {names}) VALUES (%s, %s, {marks})",
        (user_id, COMPANY_A, *values),
    )
    return user_id
