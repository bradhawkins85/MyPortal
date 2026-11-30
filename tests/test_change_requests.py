"""Change requests: planning, approval through the approval matrix and RMM alert holds."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from starlette.datastructures import ImmutableMultiDict

from app.core.database import db
from app.features.changes import PACK
from app.repositories import change_requests as repo
from app.services import change_requests as changes

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 11, 30, 12, 0)


def _form(items):
    return ImmutableMultiDict([(key, str(value)) for key, value in items])


def _change(**overrides):
    base = {"id": 7, "company_id": 5, "ticket_id": None, "title": "Replace core switch", "change_type": "normal",
            "risk": "high", "description": "Old switch failing", "impact": "15 min outage", "rollback_plan": "Reconnect",
            "planned_start": NOW + timedelta(days=2), "planned_end": NOW + timedelta(days=2, hours=2),
            "asset_ids": [10, 11], "hold_alerts": True, "status": "draft", "maintenance_window_ids": []}
    base.update(overrides)
    return base


def test_routes_and_job():
    paths = {route.path for router in PACK.routers for route in router.routes}
    assert {"/admin/changes", "/admin/changes/{change_id:int}", "/admin/changes/{change_id:int}/submit",
            "/admin/changes/{change_id:int}/close", "/admin/changes/{change_id:int}/delete", "/api/changes",
            "/api/changes/{change_id}"} <= paths
    assert changes.refresh_job in PACK.background_jobs


def test_parse_form_converts_local_times_and_limits_devices():
    values = changes.parse_form(_form([
        ("company_id", "5"), ("title", "  Replace   switch "), ("change_type", "emergency"), ("risk", "high"),
        ("planned_start", "2026-12-02T22:00"), ("planned_end", "2026-12-03T01:00"),
        ("asset_ids", "10"), ("asset_ids", "99"), ("hold_alerts", "1")]),
        company_ids={5}, asset_ids_for={5: {10, 11}}, zone_name="Australia/Sydney")
    assert values["title"] == "Replace switch" and values["asset_ids"] == [10]
    assert values["planned_start"] == datetime(2026, 12, 2, 11, 0)  # 22:00 AEDT is 11:00 UTC
    assert values["hold_alerts"] and values["change_type"] == "emergency"
    with pytest.raises(changes.ChangeError) as excinfo:
        changes.parse_form(_form([("company_id", "6"), ("title", ""), ("change_type", "big"), ("risk", "huge"),
                                  ("planned_start", "2026-12-02T22:00")]),
                           company_ids={5}, asset_ids_for={}, zone_name="UTC")
    assert set(excinfo.value.errors) == {"company_id", "title", "change_type", "risk", "planned_end"}
    with pytest.raises(changes.ChangeError) as excinfo:
        changes.parse_form(_form([("company_id", "5"), ("title", "X"), ("planned_start", "2026-12-02T22:00"),
                                  ("planned_end", "2026-12-02T21:00")]),
                           company_ids={5}, asset_ids_for={}, zone_name="UTC")
    assert "planned_end" in excinfo.value.errors


def test_decide_from_approvals():
    assert changes.decide(None) is None
    assert changes.decide({"decisions": []}) is None
    assert changes.decide({"decisions": [{"status": "approved"}, {"status": "pending"}]}) is None
    assert changes.decide({"decisions": [{"status": "approved"}, {"status": "denied"}]}) == "rejected"
    assert changes.decide({"decisions": [{"status": "approved"}, {"status": "approved"}]}) == "approved"


def test_ticket_html_escapes():
    html = changes.ticket_html(_change(title="<script>x</script>", rollback_plan="a\nb"), {10: "SW-01"})
    assert "<script>" not in html and "&lt;script&gt;" in html and "a<br>b" in html and "SW-01, Asset 11" in html


@pytest.fixture
def services(monkeypatch):
    from app.repositories import approval_matrix as approval_repo
    from app.services import rmm_maintenance
    from app.services import tickets as tickets_service

    mocks = {
        "create_ticket": AsyncMock(return_value={"id": 300}),
        "configs": AsyncMock(return_value=[{"id": 4}]),
        "assign": AsyncMock(),
        "workflow": AsyncMock(return_value=None),
        "set_status": AsyncMock(),
        "window": AsyncMock(side_effect=[91, 92, 93]),
        "end_now": AsyncMock(),
        "delete": AsyncMock(),
    }
    monkeypatch.setattr(tickets_service, "create_ticket", mocks["create_ticket"])
    monkeypatch.setattr(tickets_service, "resolve_status_or_default", AsyncMock(return_value="open"))
    monkeypatch.setattr(approval_repo, "list_configurations", mocks["configs"])
    monkeypatch.setattr(approval_repo, "assign_to_ticket", mocks["assign"])
    monkeypatch.setattr(approval_repo, "get_ticket_workflow", mocks["workflow"])
    monkeypatch.setattr(repo, "set_status", mocks["set_status"])
    monkeypatch.setattr(repo, "company_assets", AsyncMock(return_value=[{"id": 10, "name": "SW-01"}]))
    monkeypatch.setattr(rmm_maintenance, "create", mocks["window"])
    monkeypatch.setattr(rmm_maintenance, "end_now", mocks["end_now"])
    monkeypatch.setattr(rmm_maintenance, "delete", mocks["delete"])
    return mocks


@pytest.mark.asyncio
async def test_submit_asks_for_approval_then_holds_alerts(services):
    assert await changes.submit(_change(), user_id=3) == "pending_approval"
    ticket = services["create_ticket"].await_args.kwargs
    assert ticket["subject"] == "Change #7: Replace core switch" and ticket["priority"] == "high"
    assert ticket["category"] == "Change" and ticket["external_reference"] == "change-request:7"
    services["assign"].assert_awaited_once_with(ticket_id=300, configuration_id=4, assigned_by_user_id=3)
    services["set_status"].assert_awaited_with(7, "pending_approval", ticket_id=300)

    pending = _change(status="pending_approval", ticket_id=300)
    services["workflow"].return_value = {"decisions": [{"status": "pending"}]}
    assert (await changes.refresh(pending))["status"] == "pending_approval"
    services["workflow"].return_value = {"decisions": [{"status": "approved"}]}
    approved = await changes.refresh(pending)
    assert approved["status"] == "approved"
    windows = [call.args[0] for call in services["window"].await_args_list]
    assert [window["asset_id"] for window in windows] == [10, 11]
    assert windows[0]["starts_at"] == NOW + timedelta(days=2) and windows[0]["schedule_type"] == "once"
    services["set_status"].assert_awaited_with(7, "approved", window_ids=[91, 92])


@pytest.mark.asyncio
async def test_standard_changes_are_pre_approved(services):
    assert await changes.submit(_change(change_type="standard", asset_ids=[]), user_id=3) == "approved"
    services["configs"].assert_not_awaited()
    assert services["window"].await_args.args[0]["asset_id"] is None  # the whole company
    with pytest.raises(changes.ChangeError):
        await changes.submit(_change(status="approved"), user_id=3)


@pytest.mark.asyncio
async def test_rejection_and_closing(services, monkeypatch):
    services["workflow"].return_value = {"decisions": [{"status": "denied"}]}
    assert (await changes.refresh(_change(status="pending_approval", ticket_id=300)))["status"] == "rejected"
    services["window"].assert_not_awaited()
    monkeypatch.setattr(changes, "_utcnow", lambda: NOW)
    await changes.close(_change(status="approved", maintenance_window_ids=[91]), status="cancelled", outcome="")
    services["delete"].assert_awaited_once_with(91)  # not started yet
    await changes.close(_change(status="approved", maintenance_window_ids=[92], planned_start=NOW - timedelta(hours=1)),
                        status="completed", outcome="Done")
    services["end_now"].assert_awaited_once_with(92)
    for change, result in ((_change(status="draft"), "completed"), (_change(status="completed"), "cancelled"),
                           (_change(status="approved"), "bogus")):
        with pytest.raises(changes.ChangeError):
            await changes.close(change, status=result, outcome=None)


def test_templates_render():
    from tests.test_rmm_scripts import _environment

    env = _environment()
    env.globals["static_url"] = lambda path: path
    item = changes.view({**_change(title="<b>Switch</b>"), "company_name": "Contoso", "ticket_number": "1300"},
                        {10: "SW-01"})
    html = env.get_template("changes/index.html").render(
        groups={"open": [], "draft": [item], "closed": []}, count=1, companies=[{"id": 5, "name": "Contoso"}],
        company_filter=None, editing={**_change(), "planned_start_local": "2026-12-02T22:00"},
        errors={"title": "Say what is changing."}, assets={5: [{"id": 10, "name": "SW-01"}]},
        change_types=changes.CHANGE_TYPES, risks=changes.RISKS, zone_name="UTC")
    assert "&lt;b&gt;Switch&lt;/b&gt;" in html and 'name="asset_ids" value="10" checked' in html
    assert "Say what is changing." in html and 'action="/admin/changes/7"' in html
    detail = env.get_template("changes/detail.html").render(
        change=item, workflow={"decisions": [{"approver_name": "Pat", "status": "pending", "decided_at": None}]})
    assert "Send for approval" in detail and "Pat" in detail and "Delete draft" in detail and "SW-01" in detail
    approved = changes.view({**_change(status="approved", maintenance_window_ids=[91]), "company_name": "C"})
    detail = env.get_template("changes/detail.html").render(change=approved, workflow=None)
    assert 'value="completed"' in detail and "Held by 1 maintenance window" in detail and "Send for approval" not in detail


def test_migration_runs_on_sqlite():
    connection = sqlite3.connect(":memory:")
    for table in ("companies", "tickets", "users", "assets"):
        connection.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, name TEXT, ticket_number TEXT, email TEXT)")
    for statement in db._split_sql_statements(db._adapt_sql_for_sqlite(
            (ROOT / "migrations/599_change_requests.sql").read_text())):
        connection.execute(statement)
    connection.execute("INSERT INTO change_requests (company_id, title) VALUES (5, 'X')")
    assert connection.execute("SELECT status, change_type, risk, hold_alerts FROM change_requests").fetchone() == (
        "draft", "normal", "medium", 1)


@pytest.mark.asyncio
async def test_repository_binds_values(monkeypatch):
    calls = []

    def record(sql, params=None):
        calls.append((sql, params or ()))

    monkeypatch.setattr(db, "fetch_all", AsyncMock(side_effect=lambda sql, params=None: record(sql, params) or []))
    monkeypatch.setattr(db, "fetch_one", AsyncMock(side_effect=lambda sql, params=None: record(sql, params)))
    monkeypatch.setattr(db, "execute", AsyncMock(side_effect=lambda sql, params=None: record(sql, params)))
    monkeypatch.setattr(db, "execute_returning_lastrowid",
                        AsyncMock(side_effect=lambda sql, params=None: record(sql, params) or 1))
    values = {key: _change()[key] for key in ("company_id", "title", "description", "change_type", "risk", "impact",
                                              "rollback_plan", "planned_start", "planned_end", "hold_alerts", "asset_ids")}
    await repo.list_changes()
    await repo.list_changes(company_id=5)
    await repo.list_pending()
    await repo.get_change(1)
    await repo.create_change(values, user_id=1)
    await repo.update_change(1, values)
    await repo.set_status(1, "approved", window_ids=[1])
    await repo.delete_change(1)
    await repo.company_assets(5)
    for sql, params in calls:
        assert sql.count("%s") == len(params), sql
