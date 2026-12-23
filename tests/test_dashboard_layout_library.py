from __future__ import annotations

import asyncio
import json
import inspect
from pathlib import Path
import sqlite3
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.api.routes import dashboard as dashboard_routes
from app.core.database import Database
from app.repositories import dashboard_layouts as layouts_repo
from app.services import dashboard_layouts as layouts_service

MIGRATION = Path("migrations/643_dashboard_layout_library.sql")


@pytest.fixture
def anyio_backend():
    return "asyncio"


class _SQLiteCursor:
    def __init__(self, cursor):
        self.cursor = cursor
        self.rowcount = cursor.rowcount
        self.lastrowid = cursor.lastrowid

    async def fetchone(self):
        return self.cursor.fetchone()

    async def fetchall(self):
        return self.cursor.fetchall()


class _SQLiteConnection:
    def __init__(self):
        self.connection = sqlite3.connect(":memory:")
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA foreign_keys = ON")

    async def execute(self, sql, params=()):
        return _SQLiteCursor(self.connection.execute(sql, params))

    async def commit(self):
        self.connection.commit()

    async def close(self):
        self.connection.close()


@pytest.fixture
async def library_db(monkeypatch):
    database = Database()
    database._use_sqlite = True
    database._sqlite_conn = _SQLiteConnection()
    await database.execute("CREATE TABLE companies (id INTEGER PRIMARY KEY, name TEXT)")
    await database.execute("CREATE TABLE users (id INTEGER PRIMARY KEY)")
    for company_id in (1, 2, 3):
        await database.execute(
            "INSERT INTO companies (id, name) VALUES (?, ?)", (company_id, f"Co {company_id}")
        )
    sql = database._adapt_sql_for_sqlite(MIGRATION.read_text(encoding="utf-8"))
    for statement in database._split_sql_statements(sql):
        await database.execute(statement)
    monkeypatch.setattr(layouts_repo, "db", database)
    try:
        yield database
    finally:
        await database.disconnect()


def _layout(title: str = "Layout") -> dict:
    return layouts_service.validate_layout(
        {"title": title, "panels": [{"id": "a", "type": "link", "url": "/tickets/new"}]}
    )


def test_migration_has_phase_header_and_is_idempotent():
    text = MIGRATION.read_text(encoding="utf-8")
    assert text.startswith("-- phase: expand")
    assert "CREATE TABLE IF NOT EXISTS dashboard_layout_library" in text
    assert "CREATE TABLE IF NOT EXISTS company_dashboard_assignments" in text
    assert "WHERE NOT EXISTS" in text


def test_seeded_security_posture_layout_is_valid():
    text = MIGRATION.read_text(encoding="utf-8")
    raw = text.split("'{", 1)[1].split("}'", 1)[0]
    layout = layouts_service.validate_layout(json.loads("{" + raw + "}"))
    assert layout["title"] == "Security posture"
    assert {panel["type"] for panel in layout["panels"]} == {"link", "stat", "graph"}


@pytest.mark.anyio
async def test_seed_runs_once_and_is_not_default(library_db):
    items = await layouts_repo.list_library()
    assert [item["name"] for item in items] == ["Security posture"]
    assert items[0]["is_default"] is False
    assert await layouts_repo.get_default_library() is None


@pytest.mark.anyio
async def test_create_update_and_only_one_default(library_db):
    first = await layouts_repo.create_library("Standard", None, _layout("Standard"), 1)
    second = await layouts_repo.create_library("Secure", "Desc", _layout("Secure"), 1)

    await layouts_repo.set_default_library(first)
    await layouts_repo.set_default_library(second)
    flagged = [item["id"] for item in await layouts_repo.list_library() if item["is_default"]]
    assert flagged == [second]
    assert (await layouts_repo.get_default_library())["id"] == second

    await layouts_repo.update_library(second, "Secure v2", None, _layout("Secure v2"), 1)
    item = await layouts_repo.get_library(second)
    assert item["name"] == "Secure v2"
    assert item["layout"]["title"] == "Secure v2"

    await layouts_repo.set_default_library(None)
    assert await layouts_repo.get_default_library() is None


@pytest.mark.anyio
async def test_assignment_moves_companies_and_falls_back(library_db):
    standard = await layouts_repo.create_library("Standard", None, _layout(), 1)
    secure = await layouts_repo.create_library("Secure", None, _layout(), 1)

    await layouts_repo.assign_companies(standard, [1, 2], 1)
    await layouts_repo.assign_companies(secure, [2, 3], 1)
    assert await layouts_repo.list_assigned_company_ids(standard) == [1]
    assert await layouts_repo.list_assigned_company_ids(secure) == [2, 3]
    assert (await layouts_repo.get_company_assignment(2))["id"] == secure

    await layouts_repo.assign_companies(secure, [3], 1)
    assert await layouts_repo.get_company_assignment(2) is None
    assert await layouts_repo.list_assignments() == {1: standard, 3: secure}

    counts = {item["id"]: item["assigned_count"] for item in await layouts_repo.list_library()}
    assert counts[standard] == 1 and counts[secure] == 1

    await layouts_repo.delete_library(secure)
    assert await layouts_repo.get_library(secure) is None
    assert await layouts_repo.list_assignments() == {1: standard}


def test_clone_name_avoids_existing_names():
    assert layouts_service.clone_name("Secure", {"Other"}) == "Secure (copy)"
    assert (
        layouts_service.clone_name("Secure", {"secure (copy)", "Secure (copy 2)"})
        == "Secure (copy 3)"
    )


def test_library_details_require_a_name():
    with pytest.raises(layouts_service.InvalidDashboardLayout):
        layouts_service.clean_library_details("   ", None)
    assert layouts_service.clean_library_details("  A   B ", "  ") == ("A B", None)


def _request() -> Request:
    request = Request({"type": "http", "method": "GET", "path": "/api/dashboard", "headers": []})
    request.state.active_company_id = 7
    request.state.active_membership = {"menu_permissions": {"menu.dashboard": "read"}}
    return request


def _stub_viewer(monkeypatch, *, assigned=None, company=None, default=None):
    monkeypatch.setattr(dashboard_routes.membership_repo, "user_has_permission_in_any_company", AsyncMock(return_value=False))
    monkeypatch.setattr(dashboard_routes.layouts_repo, "get_personal", AsyncMock(return_value=None))
    monkeypatch.setattr(dashboard_routes.layouts_repo, "get_company_assignment", AsyncMock(return_value=assigned))
    monkeypatch.setattr(dashboard_routes.layouts_repo, "get_company", AsyncMock(return_value=company))
    monkeypatch.setattr(dashboard_routes.layouts_repo, "get_default_library", AsyncMock(return_value=default))
    monkeypatch.setattr(
        dashboard_routes.layouts_service, "resolve_layout", AsyncMock(side_effect=lambda layout, **_: layout)
    )


def _view():
    return asyncio.run(dashboard_routes.get_dashboard(_request(), {"id": 42, "is_super_admin": False}))


def test_customer_sees_assigned_layout_before_older_company_layout(monkeypatch):
    _stub_viewer(
        monkeypatch,
        assigned={"id": 5, "name": "Secure", "layout": _layout("Secure")},
        company=_layout("Old company"),
        default={"id": 6, "name": "Standard", "layout": _layout("Standard")},
    )
    result = _view()
    assert result["source"] == "assigned"
    assert result["layout_name"] == "Secure"
    assert result["can_manage_library"] is False


def test_customer_without_assignment_sees_default_layout(monkeypatch):
    _stub_viewer(monkeypatch, default={"id": 6, "name": "Standard", "layout": _layout("Standard")})
    result = _view()
    assert result["source"] == "default"
    assert result["layout"]["title"] == "Standard"


def test_customer_with_nothing_configured_sees_built_in_layout(monkeypatch):
    _stub_viewer(monkeypatch)
    result = _view()
    assert result["source"] == "built-in"
    assert result["layout"]["title"] == layouts_service.DEFAULT_LAYOUT["title"]


def test_assign_rejects_unknown_companies(monkeypatch):
    monkeypatch.setattr(dashboard_routes.layouts_repo, "get_library", AsyncMock(return_value={"id": 1, "name": "A"}))
    monkeypatch.setattr(dashboard_routes.company_repo, "list_companies", AsyncMock(return_value=[{"id": 1}]))
    assign = AsyncMock()
    monkeypatch.setattr(dashboard_routes.layouts_repo, "assign_companies", assign)
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            dashboard_routes.assign_library_layout(
                1,
                dashboard_routes.LibraryAssignmentPayload(company_ids=[1, 99]),
                _request(),
                {"id": 1, "is_super_admin": True},
            )
        )
    assert exc_info.value.status_code == 422
    assign.assert_not_awaited()


def test_library_routes_require_technician():
    paths = {
        route.path: route
        for route in dashboard_routes.router.routes
        if route.path.startswith("/api/dashboard/library")
    }
    assert paths
    for route in paths.values():
        dependencies = {dep.call for dep in route.dependant.dependencies}
        assert dashboard_routes.require_layout_manager in dependencies, route.path
    default = inspect.signature(dashboard_routes.require_layout_manager).parameters["user"].default
    assert default.dependency is dashboard_routes.require_helpdesk_technician


@pytest.mark.anyio
async def test_editors_keep_panels_they_cannot_run(monkeypatch):
    layout = layouts_service.validate_layout(
        {"title": "T", "panels": [{"id": "s", "type": "stat", "report": "secret"}]}
    )
    monkeypatch.setattr(layouts_service.reporting_repo, "get_query_by_slug", AsyncMock(return_value={"id": 3}))
    monkeypatch.setattr(layouts_service.reporting_repo, "user_has_permission", AsyncMock(return_value=False))

    viewer = await layouts_service.resolve_layout(layout, company_id=1, can_run_all=False, user_id=2)
    editor = await layouts_service.resolve_layout(
        layout, company_id=1, can_run_all=False, user_id=2, include_restricted=True
    )
    assert viewer["panels"] == []
    assert editor["panels"][0]["restricted"] is True
    assert "value" not in editor["panels"][0]


def _count_panel(**overrides):
    panel = {
        "id": "s",
        "type": "stat",
        "title": "Failed backups",
        "report": "r",
        "function": "count",
        "compare_value": 0,
        "action_label": "View report",
        "action_url": "/reporting?report=4",
        "greater_action_label": "Get protected",
        "greater_action_url": "https://example.com/backup",
    }
    panel.update(overrides)
    return layouts_service.validate_layout({"title": "T", "panels": [panel]})["panels"][0]


def test_any_tile_can_carry_a_button():
    layout = layouts_service.validate_layout(
        {
            "title": "T",
            "panels": [
                {"id": "g", "type": "graph", "report": "r", "action_label": "Open", "action_url": "/assets"},
                {"id": "v", "type": "variable", "variable": "x", "action_url": "mailto:help@example.com"},
            ],
        }
    )
    graph, variable = layout["panels"]
    assert layouts_service.resolve_action(graph) == {"url": "/assets", "label": "Open"}
    assert layouts_service.resolve_action(variable)["label"] == "Open"
    assert "less_action_url" not in graph


def test_count_button_follows_the_comparison_result():
    panel = _count_panel()
    assert layouts_service.resolve_action({**panel, "value": 3}) == {
        "url": "https://example.com/backup",
        "label": "Get protected",
    }
    assert layouts_service.resolve_action({**panel, "value": 0}) == {
        "url": "/reporting?report=4",
        "label": "View report",
    }
    assert layouts_service.resolve_action({**panel, "error": "x"})["url"] == "/reporting?report=4"


def test_count_outcome_label_alone_keeps_the_main_url():
    panel = _count_panel(less_action_label="All good", compare_value=5)
    assert layouts_service.resolve_action({**panel, "value": 1}) == {
        "url": "/reporting?report=4",
        "label": "All good",
    }


def test_tile_without_button_has_no_action():
    panel = _count_panel(action_url="", greater_action_url="")
    assert layouts_service.resolve_action({**panel, "value": 9}) is None


@pytest.mark.parametrize("url", ["javascript:alert(1)", "data:text/html,x", "example.com"])
def test_button_urls_reject_unsafe_schemes(url):
    with pytest.raises(layouts_service.InvalidDashboardLayout):
        _count_panel(less_action_url=url)
    with pytest.raises(layouts_service.InvalidDashboardLayout):
        _count_panel(action_url=url)


@pytest.mark.anyio
async def test_resolved_count_panel_gets_outcome_button(monkeypatch):
    layout = layouts_service.validate_layout({"title": "T", "panels": [_count_panel()]})
    monkeypatch.setattr(layouts_service.reporting_repo, "get_query_by_slug", AsyncMock(return_value={"id": 3, "sql_query": "SELECT 1"}))
    monkeypatch.setattr(
        layouts_service.reporting_service,
        "run_query_with_context",
        AsyncMock(return_value={"rows": [{"a": 1}, {"a": 2}], "columns": ["a"]}),
    )
    resolved = await layouts_service.resolve_layout(layout, company_id=1, can_run_all=True, user_id=1)
    assert resolved["panels"][0]["value"] == 2
    assert resolved["panels"][0]["action"]["url"] == "https://example.com/backup"
