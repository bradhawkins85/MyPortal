"""Permission checks must say which company they are about.

A check that ignores the company lets a role held in one company open another
company's data, so the company-less check has its own explicit name and only
reviewed callers may use it.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app import main
from app.repositories import company_memberships as membership_repo

ROOT = Path(__file__).resolve().parent.parent

# Where the answer is not about one company. The technician permissions
# (helpdesk.technician, company.switch_all) belong to the provider's own staff
# and cover every company by design. The two others only decide whether an area
# opens at all; the records shown there are limited to companies separately.
REVIEWED_ANY_COMPANY_CALLERS = {
    "app/api/dependencies/auth.py",
    "app/api/routes/asset_custom_fields.py",
    "app/api/routes/companies.py",
    "app/api/routes/dashboard.py",
    "app/api/routes/licenses.py",
    "app/api/routes/staff.py",
    "app/api/routes/tickets.py",
    "app/features/marketing/routes.py",
    "app/main.py",
    "app/services/agent_actions.py",
    "app/services/ai_quality_access.py",
    "app/services/chat_access.py",
    "app/services/company_access.py",
    "app/services/rag_retrieval.py",
}


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _python_files():
    return [path for path in (ROOT / "app").rglob("*.py") if "__pycache__" not in path.parts]


def test_the_check_without_a_company_is_gone():
    assert not hasattr(membership_repo, "user_has_permission")


def test_only_reviewed_code_asks_about_any_company():
    call = re.compile(r"\.user_has_permission_in_any_company\(")
    callers = {
        str(path.relative_to(ROOT)) for path in _python_files() if call.search(path.read_text(encoding="utf-8"))
    }
    assert callers == REVIEWED_ANY_COMPANY_CALLERS


def _patch_user(monkeypatch, *, memberships, direct=None, is_super_admin=False):
    rows = {
        company_id: membership_repo._normalise_membership(
            {
                "company_id": company_id,
                "user_id": 5,
                "status": status,
                "permissions": json.dumps(permissions),
            }
        )
        for company_id, (status, permissions) in memberships.items()
    }

    async def by_company(company_id, user_id):
        return rows.get(company_id)

    async def direct_permissions(user_id, company_id):
        return (direct or {}).get(company_id, [])

    monkeypatch.setattr(membership_repo, "get_membership_by_company_user", by_company)
    monkeypatch.setattr(membership_repo.user_permissions_repo, "list_user_permissions", direct_permissions)
    monkeypatch.setattr(
        membership_repo.user_repo,
        "get_user_by_id",
        AsyncMock(return_value={"id": 5, "is_super_admin": is_super_admin}),
    )


@pytest.mark.anyio
async def test_a_role_counts_only_in_its_own_company(monkeypatch):
    _patch_user(monkeypatch, memberships={1: ("active", ["bcp:edit"]), 2: ("active", [])})

    assert await membership_repo.user_has_company_permission(5, 1, "bcp:edit") is True
    assert await membership_repo.user_has_company_permission(5, 2, "bcp:edit") is False
    assert await membership_repo.user_has_company_permission(5, None, "bcp:edit") is False


@pytest.mark.anyio
async def test_a_personal_grant_counts_only_in_its_own_company(monkeypatch):
    _patch_user(
        monkeypatch,
        memberships={1: ("active", []), 2: ("active", [])},
        direct={1: ["bcp:edit"]},
    )

    assert await membership_repo.user_has_company_permission(5, 1, "bcp:edit") is True
    assert await membership_repo.user_has_company_permission(5, 2, "bcp:edit") is False


@pytest.mark.anyio
async def test_a_suspended_membership_grants_nothing(monkeypatch):
    _patch_user(monkeypatch, memberships={1: ("suspended", ["bcp:edit"])}, direct={1: ["bcp:edit"]})
    assert await membership_repo.user_has_company_permission(5, 1, "bcp:edit") is False


@pytest.mark.anyio
async def test_super_admins_hold_every_company_permission(monkeypatch):
    _patch_user(monkeypatch, memberships={}, is_super_admin=True)
    assert await membership_repo.user_has_company_permission(5, 1, "bcp:edit") is True


@pytest.mark.anyio
async def test_the_continuity_menu_checks_the_open_company(monkeypatch):
    """Editing plans in company 1 must not show edit controls in company 2."""
    asked = []

    async def company_permission(user_id, company_id, permission):
        asked.append((user_id, company_id, permission))
        return company_id == 1

    monkeypatch.setattr(main.membership_repo, "user_has_company_permission", company_permission)

    assert await main._can_edit_bcp({"id": 5}, 1) is True
    assert await main._can_edit_bcp({"id": 5}, 2) is False
    assert await main._can_edit_bcp({"id": 5}, None) is False
    assert await main._can_edit_bcp({"id": 5, "is_super_admin": True}, None) is True
    assert asked == [(5, 1, "bcp:edit"), (5, 2, "bcp:edit")]
