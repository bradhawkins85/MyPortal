"""Tickets and Reporting access must not make a customer a helpdesk technician.

``helpdesk.technician`` opens every company's data, so only the Technician
switch (``menu.admin.technician``) or an explicit stored grant may give it.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app import main
from app.api.dependencies import auth as auth_dependencies
from app.features.reporting import handlers as reporting_handlers
from app.repositories import company_memberships as membership_repo
from app.repositories import roles as role_repo
from app.security.menu_permissions import menu_permissions_to_legacy, normalize_menu_permissions

HELPDESK = "helpdesk.technician"


@pytest.mark.parametrize("menu_key", ["menu.tickets", "menu.reporting"])
@pytest.mark.parametrize("level", ["read", "write"])
def test_company_menu_access_does_not_grant_technician(menu_key, level):
    assert HELPDESK not in menu_permissions_to_legacy({menu_key: level})


def test_technician_switch_grants_technician():
    legacy = menu_permissions_to_legacy({"menu.admin.technician": "write"})
    assert {HELPDESK, "company.switch_all"} <= set(legacy)


def test_old_list_role_keeps_technician_without_gaining_company_switching():
    stored = [HELPDESK, "portal.access"]

    assert HELPDESK in menu_permissions_to_legacy(stored)
    assert "company.switch_all" not in menu_permissions_to_legacy(stored)

    menu = normalize_menu_permissions(stored)
    assert menu["menu.tickets"] == "read"
    assert menu["menu.reporting"] == "read"
    assert menu["menu.admin.technician"] == "none"


@pytest.mark.parametrize("nested_key", ["legacy", "permissions"])
def test_old_list_nested_in_a_menu_payload_keeps_technician(nested_key):
    stored = {"menu": {"menu.tickets": "read"}, nested_key: [HELPDESK]}
    assert HELPDESK in menu_permissions_to_legacy(stored)


def test_role_record_keeps_explicit_technician_grant():
    """Super Admin "view as role" reads ``legacy_permissions`` from the role."""
    old = role_repo._normalise({"id": 1, "permissions": json.dumps([HELPDESK])})
    customer = role_repo._normalise({"id": 2, "permissions": json.dumps({"menu.tickets": "write"})})

    assert HELPDESK in old["legacy_permissions"]
    assert HELPDESK not in customer["legacy_permissions"]


def _membership(monkeypatch, permissions):
    async def memberships(user_id, status=None):
        return [membership_repo._normalise_membership(
            {"company_id": 1, "user_id": user_id, "status": "active", "permissions": json.dumps(permissions)}
        )]

    monkeypatch.setattr(membership_repo, "list_memberships_for_user", memberships)
    monkeypatch.setattr(
        membership_repo.user_repo, "get_user_by_id", AsyncMock(return_value={"id": 5, "is_super_admin": 0})
    )
    monkeypatch.setattr(membership_repo.db, "fetch_all", AsyncMock(return_value=[]))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "permissions",
    [{"menu.tickets": "read"}, {"menu.tickets": "write"}, {"menu.reporting": "write"}],
)
async def test_cross_company_guard_refuses_customer_roles(monkeypatch, permissions):
    _membership(monkeypatch, permissions)
    with pytest.raises(HTTPException) as caught:
        await auth_dependencies.require_helpdesk_technician({"id": 5, "is_super_admin": False})
    assert caught.value.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("permissions", [{"menu.admin.technician": "write"}, [HELPDESK]])
async def test_cross_company_guard_accepts_technicians(monkeypatch, permissions):
    _membership(monkeypatch, permissions)
    user = {"id": 5, "is_super_admin": False}
    assert await auth_dependencies.require_helpdesk_technician(user) == user


async def _reporting_access(monkeypatch, permissions):
    _membership(monkeypatch, permissions)
    user = {"id": 5, "is_super_admin": False}
    monkeypatch.setattr(main, "_require_authenticated_user", AsyncMock(return_value=(user, None)))
    request = SimpleNamespace(
        state=SimpleNamespace(active_membership={"menu_permissions": permissions}, active_company_id=1)
    )
    return await reporting_handlers._require_reporting_access(request)


@pytest.mark.asyncio
@pytest.mark.parametrize("level", ["read", "write"])
async def test_reporting_page_still_opens_with_reporting_permission(monkeypatch, level):
    user, is_super_admin, redirect = await _reporting_access(monkeypatch, {"menu.reporting": level})
    assert user["id"] == 5
    assert is_super_admin is False
    assert redirect is None


@pytest.mark.asyncio
async def test_reporting_page_refuses_ticket_only_users(monkeypatch):
    with pytest.raises(HTTPException) as caught:
        await _reporting_access(monkeypatch, {"menu.tickets": "write"})
    assert caught.value.status_code == 403
