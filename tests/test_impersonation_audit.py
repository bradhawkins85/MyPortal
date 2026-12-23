"""Audit rows written while impersonating must name the administrator behind them."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from jinja2 import ChoiceLoader, DictLoader

from app import main as main_module
from app.api.routes import audit_logs as audit_logs_api
from app.repositories import audit_logs as audit_repo
from app.repositories import auth as auth_repo
from app.repositories import users as user_repo
from app.schemas.audit_logs import AuditLogResponse
from app.security.session import SessionManager
from app.services import audit, erasure_ledger
from app.services import scheduler as scheduler_module
from app.services.mcp.ollama import serialise_audit_log

ADMIN, TARGET, OTHER = 1, 2, 3
MIGRATION = Path(__file__).parent.parent / "migrations" / "675_audit_logs_impersonator.sql"


@pytest.fixture(autouse=True)
def audit_db(monkeypatch):
    """Back the audit repository with a real database so its SQL is exercised."""

    connection = sqlite3.connect(":memory:", check_same_thread=False)
    connection.row_factory = sqlite3.Row
    connection.executescript(
        """
        CREATE TABLE users (id INTEGER, email TEXT);
        INSERT INTO users VALUES (1, 'admin@example.com'), (2, 'customer@example.com'), (3, 'other@example.com');
        CREATE TABLE audit_logs (
            id INTEGER PRIMARY KEY, user_id INTEGER, impersonator_user_id INTEGER, action TEXT,
            entity_type TEXT, entity_id INTEGER, previous_value TEXT, new_value TEXT, metadata TEXT,
            api_key TEXT, ip_address TEXT, request_id TEXT, created_at TEXT
        );
        """
    )

    async def execute(sql, params=()):
        connection.execute(sql.replace("%s", "?"), params)

    async def fetch_all(sql, params=()):
        return [dict(row) for row in connection.execute(sql.replace("%s", "?"), params)]

    async def fetch_one(sql, params=()):
        rows = await fetch_all(sql, params)
        return rows[0] if rows else None

    monkeypatch.setattr(audit_repo.db, "execute", execute)
    monkeypatch.setattr(audit_repo.db, "fetch_all", fetch_all)
    monkeypatch.setattr(audit_repo.db, "fetch_one", fetch_one)


@pytest.fixture
def sign_in(monkeypatch):
    """Load a session cookie the way every request does and return the request."""

    monkeypatch.setattr(erasure_ledger, "blocks_session", AsyncMock(return_value=False))
    monkeypatch.setattr(auth_repo, "update_session", AsyncMock())
    monkeypatch.setattr(
        auth_repo,
        "get_session_by_id",
        AsyncMock(return_value={"id": 11, "user_id": ADMIN, "is_active": 1}),
    )
    monkeypatch.setattr(
        user_repo,
        "get_user_by_id",
        AsyncMock(return_value={"id": ADMIN, "is_active": 1, "is_super_admin": 1}),
    )

    async def run(*, impersonating=True):
        now = datetime.utcnow()
        record = {
            "id": 22, "user_id": TARGET, "session_token": "digest", "csrf_token": "csrf", "is_active": 1,
            "created_at": now, "expires_at": now + timedelta(hours=1), "last_seen_at": now,
            "impersonator_user_id": ADMIN if impersonating else None,
            "impersonator_session_id": 11 if impersonating else None,
            "impersonation_started_at": now if impersonating else None,
        }
        monkeypatch.setattr(auth_repo, "get_session_by_token", AsyncMock(return_value=record))
        manager = SessionManager()
        request = SimpleNamespace(
            state=SimpleNamespace(), cookies={manager.session_cookie_name: "raw"}, headers={}, client=None
        )
        assert await manager.load_session(request) is not None
        return request

    return run


def render_template(name, context):
    """Render a page's own blocks without the signed-in application shell."""

    env = main_module.templates.env
    shell = "{% block header_title %}{% endblock %}{% block content %}{% endblock %}{% block scripts %}{% endblock %}"
    loader = ChoiceLoader([DictLoader({"base.html": shell}), env.loader])
    return env.overlay(loader=loader).get_template(name).render(context)


async def only_row():
    rows = await audit_repo.list_audit_logs()
    assert len(rows) == 1
    return rows[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("helper", [audit.log_action, audit.record], ids=["log_action", "record"])
@pytest.mark.parametrize("pass_request", [True, False], ids=["with-request", "without-request"])
async def test_action_while_impersonating_names_the_administrator(sign_in, helper, pass_request):
    request = await sign_in()
    await helper(
        action="ticket.update", user_id=TARGET, entity_type="ticket", entity_id=7,
        request=request if pass_request else None,
    )
    row = await only_row()
    assert (row["user_id"], row["user_email"]) == (TARGET, "customer@example.com")
    assert (row["impersonator_user_id"], row["impersonator_email"]) == (ADMIN, "admin@example.com")


@pytest.mark.asyncio
async def test_request_session_is_used_when_the_context_was_bound_elsewhere(sign_in):
    # A session loaded inside a child task does not change this task's context.
    request = await asyncio.create_task(sign_in())
    await audit.log_action(action="ticket.update", user_id=TARGET, request=request)
    assert (await only_row())["impersonator_user_id"] == ADMIN


@pytest.mark.asyncio
async def test_action_without_a_user_still_names_the_administrator(sign_in):
    request = await sign_in()
    await audit.log_action(action="ticket.update", user_id=None, request=request)
    assert (await only_row())["impersonator_user_id"] == ADMIN


@pytest.mark.asyncio
async def test_ordinary_session_has_no_impersonator_even_after_an_impersonated_one(sign_in):
    await sign_in()
    request = await sign_in(impersonating=False)
    await audit.log_action(action="ticket.update", user_id=TARGET, request=request)
    await audit.log_action(action="ticket.update", user_id=TARGET)
    assert [row["impersonator_user_id"] for row in await audit_repo.list_audit_logs()] == [None, None]


@pytest.mark.asyncio
@pytest.mark.parametrize("user_id", [ADMIN, OTHER], ids=["the-administrator", "someone-signing-in"])
async def test_events_by_anyone_else_are_not_marked_as_impersonated(sign_in, user_id):
    # impersonation.stop is recorded as the administrator, and a login form can
    # be posted from a browser that still holds the impersonated session.
    request = await sign_in()
    await audit.log_action(action="auth.login.succeed", user_id=user_id, request=request)
    assert (await only_row())["impersonator_user_id"] is None


@pytest.mark.asyncio
async def test_administrator_is_written_to_the_disk_log(sign_in, monkeypatch):
    lines = []
    monkeypatch.setattr(audit, "log_audit_event", lambda *args, **meta: lines.append(meta))
    request = await sign_in()
    await audit.log_action(action="ticket.update", user_id=TARGET, request=request)
    await audit.log_action(action="ticket.update", user_id=OTHER, request=request)
    assert lines[0]["impersonator_user_id"] == ADMIN
    assert "impersonator_user_id" not in lines[1]


@pytest.mark.asyncio
async def test_scheduled_jobs_do_not_inherit_the_person_who_refreshed_the_scheduler(sign_in, monkeypatch):
    from app.core.logging import set_request_context
    from app.services import deployment_slot

    monkeypatch.setattr(deployment_slot, "is_serving_slot", lambda: True)
    ran = asyncio.Event()

    async def job():
        await audit.record(action="backup.job.complete", source="scheduled", actor="backup")
        ran.set()

    scheduler = scheduler_module._SlotGatedScheduler()
    scheduler.start()

    async def save_a_schedule():
        await sign_in()
        set_request_context(user_id=TARGET, request_id="req-1")
        scheduler.add_job(job)

    try:
        await asyncio.create_task(save_a_schedule())
        await asyncio.wait_for(ran.wait(), timeout=5)
    finally:
        scheduler.shutdown(wait=False)
    row = await only_row()
    assert (row["user_id"], row["impersonator_user_id"], row["request_id"]) == (None, None, None)


@pytest.mark.asyncio
async def test_administrators_impersonated_actions_can_be_found(sign_in):
    request = await sign_in()
    await audit.log_action(action="ticket.update", user_id=TARGET, request=request)
    await audit.log_action(action="ticket.create", user_id=OTHER)

    for filters in ({"impersonator_user_id": ADMIN}, {"search": "admin@example.com"}):
        rows = await audit_repo.list_audit_logs(**filters)
        assert [row["action"] for row in rows] == ["ticket.update"]
        assert await audit_repo.count_audit_logs(**filters) == 1

    row = await audit_repo.get_audit_log(rows[0]["id"])
    assert row["impersonator_email"] == "admin@example.com"


@pytest.mark.asyncio
async def test_api_and_mcp_return_the_administrator(sign_in):
    request = await sign_in()
    await audit.log_action(action="ticket.update", user_id=TARGET, request=request)
    row = await only_row()
    for payload in (AuditLogResponse(**row).model_dump(), serialise_audit_log(row)):
        assert payload["impersonator_user_id"] == ADMIN
        assert payload["impersonator_email"] == "admin@example.com"


@pytest.mark.asyncio
async def test_api_filters_by_administrator(monkeypatch):
    listed = AsyncMock(return_value=[])
    monkeypatch.setattr(audit_logs_api.audit_repo, "list_audit_logs", listed)
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(audit_logs_api.router)
    app.dependency_overrides[audit_logs_api.require_database] = lambda: None
    app.dependency_overrides[audit_logs_api.require_super_admin] = lambda: {"id": ADMIN}
    response = TestClient(app).get("/audit-logs", params={"impersonator_user_id": ADMIN})
    assert response.status_code == 200
    assert listed.await_args.kwargs["impersonator_user_id"] == ADMIN


@pytest.mark.asyncio
async def test_audit_page_shows_and_filters_by_the_administrator(sign_in, monkeypatch):
    request = await sign_in()
    await audit.log_action(action="ticket.update", user_id=TARGET, request=request)
    await audit.log_action(action="ticket.create", user_id=OTHER)

    captured = {}

    async def render(template, request, user, *, extra):
        captured.update(extra)
        return template

    monkeypatch.setattr(main_module, "_require_super_admin_page", AsyncMock(return_value=({"id": ADMIN}, None)))
    monkeypatch.setattr(main_module, "_render_template", render)
    await main_module.admin_audit_logs(request, impersonator_user_id=str(ADMIN))
    assert [log["action"] for log in captured["logs"]] == ["ticket.update"]
    assert captured["filters"]["impersonator_user_id"] == "1"

    html = render_template("admin/audit_logs.html", captured)
    assert "customer@example.com" in html
    assert html.count(">Impersonated</span>") == 1
    assert "by admin@example.com" in html
    assert 'name="impersonator_user_id" value="1"' in html


def test_session_review_marks_impersonated_rows():
    rows = [
        {"action": "ticket.update", "impersonator_user_id": ADMIN, "impersonator_email": "admin@example.com"},
        {"action": "ticket.create", "impersonator_user_id": 9, "impersonator_email": None},
        {"action": "ticket.delete", "impersonator_user_id": None},
    ]
    body = render_template("admin/session_detail.html", {"session_detail": {}, "correlated_audit_logs": rows})
    assert "by admin@example.com" in body
    assert "by user #9" in body
    assert body.count(">Impersonated</span>") == 2


def test_migration_adds_the_column_and_index():
    sql = MIGRATION.read_text(encoding="utf-8")
    assert sql.startswith("-- phase: expand")
    assert "ADD COLUMN IF NOT EXISTS impersonator_user_id INT NULL" in sql
    assert "ON audit_logs(impersonator_user_id, created_at)" in sql


def test_audit_page_accepts_the_blank_boxes_its_filter_form_submits(monkeypatch):
    """The form always sends every box, so a blank ID must mean "no filter"."""

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    listed = AsyncMock(return_value=[])
    monkeypatch.setattr(main_module.audit_repo, "list_audit_logs", listed)
    monkeypatch.setattr(main_module, "_require_super_admin_page", AsyncMock(return_value=({"id": ADMIN}, None)))
    monkeypatch.setattr(main_module, "_render_template", AsyncMock(return_value="ok"))
    app = FastAPI()
    app.add_api_route("/admin/audit-logs", main_module.admin_audit_logs)
    response = TestClient(app).get("/admin/audit-logs?entity_id=&user_id=&impersonator_user_id=1&limit=100")
    assert response.status_code == 200
    filters = listed.await_args.kwargs
    assert (filters["entity_id"], filters["user_id"], filters["impersonator_user_id"]) == (None, None, ADMIN)
