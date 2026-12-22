"""Holidays feature pack: admin page, form handlers, REST API and menu."""

from __future__ import annotations

from datetime import date
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.responses import RedirectResponse
from fastapi.testclient import TestClient
from starlette.datastructures import FormData

from app.api.dependencies.auth import get_current_user
from app.features.holidays import PACK
from app.features.holidays import api as holidays_api
from app.features.holidays import routes as holidays_routes
from app.security.menu_permissions import MENU_PERMISSIONS

CHRISTMAS = {"id": 1, "name": "Christmas 2026", "starts_on": date(2026, 12, 18), "ends_on": date(2027, 1, 11)}


class _Request:
    def __init__(self, form: dict[str, str] | None = None):
        self._form = FormData(list((form or {}).items()))
        self.headers: dict[str, str] = {}
        self.client = None
        self.state = type("S", (), {})()

    async def form(self):
        return self._form


@pytest.fixture
def admin(monkeypatch):
    main = holidays_routes._main()
    monkeypatch.setattr(main, "_require_super_admin_page", AsyncMock(return_value=({"id": 9, "is_super_admin": True}, None)))
    monkeypatch.setattr(holidays_routes.audit_service, "log_action", AsyncMock())
    after_change = AsyncMock()
    monkeypatch.setattr(holidays_routes.holidays_service, "after_change", after_change)
    return after_change


def test_pack_declares_page_and_api_routes():
    declared = {
        (method, route.path)
        for router in PACK.routers
        for route in router.routes
        for method in (route.methods or set())
    }
    assert PACK.slug == "holidays"
    assert {
        ("GET", "/admin/holidays"),
        ("POST", "/admin/holidays"),
        ("POST", "/admin/holidays/{holiday_id}"),
        ("POST", "/admin/holidays/{holiday_id}/delete"),
        ("GET", "/api/holidays"),
        ("POST", "/api/holidays"),
        ("GET", "/api/holidays/{holiday_id}"),
        ("PUT", "/api/holidays/{holiday_id}"),
        ("DELETE", "/api/holidays/{holiday_id}"),
    } <= declared


def test_menu_permission_registered_admin_only():
    entry = next(p for p in MENU_PERMISSIONS if p.key == "menu.admin.holidays")
    assert entry.admin_only is True


@pytest.mark.anyio("asyncio")
async def test_page_requires_super_admin(monkeypatch):
    redirect = RedirectResponse("/", status_code=303)
    main = holidays_routes._main()
    monkeypatch.setattr(main, "_require_super_admin_page", AsyncMock(return_value=(None, redirect)))
    create = AsyncMock()
    monkeypatch.setattr(holidays_routes.holidays_repo, "create_holiday", create)

    assert await holidays_routes.admin_holidays_page(_Request()) is redirect
    assert await holidays_routes.admin_create_holiday(_Request({"name": "X"})) is redirect
    create.assert_not_called()


@pytest.mark.anyio("asyncio")
async def test_create_holiday_via_form(monkeypatch, admin):
    create = AsyncMock(return_value=CHRISTMAS)
    monkeypatch.setattr(holidays_routes.holidays_repo, "create_holiday", create)

    response = await holidays_routes.admin_create_holiday(
        _Request({"name": " Christmas 2026 ", "startsOn": "2026-12-18", "endsOn": "2027-01-11"})
    )

    assert response.status_code == 303
    assert response.headers["location"].startswith("/admin/holidays")
    create.assert_awaited_once_with(name="Christmas 2026", starts_on=date(2026, 12, 18), ends_on=date(2027, 1, 11))
    admin.assert_awaited_once()


@pytest.mark.anyio("asyncio")
async def test_create_rejects_end_before_start(monkeypatch, admin):
    create = AsyncMock()
    monkeypatch.setattr(holidays_routes.holidays_repo, "create_holiday", create)

    response = await holidays_routes.admin_create_holiday(
        _Request({"name": "Christmas", "startsOn": "2027-01-11", "endsOn": "2026-12-18"})
    )

    assert response.status_code == 303
    create.assert_not_called()
    admin.assert_not_called()


@pytest.mark.anyio("asyncio")
async def test_delete_holiday_via_form(monkeypatch, admin):
    monkeypatch.setattr(holidays_routes.holidays_repo, "get_holiday", AsyncMock(return_value=CHRISTMAS))
    delete = AsyncMock(return_value=True)
    monkeypatch.setattr(holidays_routes.holidays_repo, "delete_holiday", delete)

    response = await holidays_routes.admin_delete_holiday(1, _Request())

    assert response.status_code == 303
    delete.assert_awaited_once_with(1)
    admin.assert_awaited_once()


def test_group_holidays_current_upcoming_past():
    records = [
        CHRISTMAS,
        {"id": 2, "name": "Easter 2027", "starts_on": date(2027, 3, 26), "ends_on": date(2027, 3, 29)},
        {"id": 3, "name": "Show day", "starts_on": date(2026, 8, 12), "ends_on": date(2026, 8, 12)},
    ]
    groups = holidays_routes.group_holidays(records, date(2026, 12, 21))
    assert [h["name"] for h in groups["current"]] == ["Christmas 2026"]
    assert [h["name"] for h in groups["upcoming"]] == ["Easter 2027"]
    assert [h["name"] for h in groups["past"]] == ["Show day"]
    assert groups["current"][0]["days"] == 25
    assert groups["current"][0]["reopens"] == date(2027, 1, 12)


@pytest.fixture
def api_client(monkeypatch):
    app = FastAPI()
    app.include_router(holidays_api.router)
    app.dependency_overrides[get_current_user] = lambda: {"id": 9, "is_super_admin": True}
    monkeypatch.setattr(holidays_api.audit_service, "log_action", AsyncMock())
    monkeypatch.setattr(holidays_api.holidays_service, "after_change", AsyncMock())
    return TestClient(app)


def test_api_crud(monkeypatch, api_client):
    repo = holidays_api.holidays_repo
    monkeypatch.setattr(repo, "list_holidays", AsyncMock(return_value=[CHRISTMAS]))
    monkeypatch.setattr(repo, "get_holiday", AsyncMock(return_value=CHRISTMAS))
    monkeypatch.setattr(repo, "create_holiday", AsyncMock(return_value=CHRISTMAS))
    monkeypatch.setattr(repo, "update_holiday", AsyncMock(return_value={**CHRISTMAS, "name": "Xmas"}))
    monkeypatch.setattr(repo, "delete_holiday", AsyncMock(return_value=True))
    body = {"name": "Christmas 2026", "starts_on": "2026-12-18", "ends_on": "2027-01-11"}

    assert api_client.get("/api/holidays").json()[0]["name"] == "Christmas 2026"
    assert api_client.post("/api/holidays", json=body).status_code == 201
    assert api_client.get("/api/holidays/1").json()["ends_on"] == "2027-01-11"
    assert api_client.put("/api/holidays/1", json={**body, "name": "Xmas"}).json()["name"] == "Xmas"
    assert api_client.delete("/api/holidays/1").status_code == 204


def test_api_rejects_invalid_range(api_client, monkeypatch):
    create = AsyncMock()
    monkeypatch.setattr(holidays_api.holidays_repo, "create_holiday", create)
    response = api_client.post(
        "/api/holidays", json={"name": "Bad", "starts_on": "2027-01-11", "ends_on": "2026-12-18"}
    )
    assert response.status_code == 422
    create.assert_not_called()


def test_api_missing_holiday_404(api_client, monkeypatch):
    monkeypatch.setattr(holidays_api.holidays_repo, "get_holiday", AsyncMock(return_value=None))
    assert api_client.get("/api/holidays/99").status_code == 404


def test_api_forbidden_for_non_admin(monkeypatch):
    app = FastAPI()
    app.include_router(holidays_api.router)
    app.dependency_overrides[get_current_user] = lambda: {"id": 5, "is_super_admin": False}
    assert TestClient(app).get("/api/holidays").status_code == 403
