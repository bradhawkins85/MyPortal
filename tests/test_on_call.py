"""On-call rotas, cover, escalation policies and paging."""
from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from starlette.datastructures import ImmutableMultiDict

from app.core.database import db
from app.features.on_call import PACK
from app.repositories import on_call as repo
from app.services import on_call

ROOT = Path(__file__).resolve().parents[1]
ROTA = {"id": 1, "name": "After hours", "timezone": "Australia/Sydney", "handover_time": "09:00", "shift_days": 7,
        "starts_on": date(2026, 11, 2), "member_ids": [10, 20, 30]}  # 2 Nov 2026 is a Monday


def _sydney(year, month, day, hour, minute=0):
    from zoneinfo import ZoneInfo
    from datetime import timezone

    return datetime(year, month, day, hour, minute, tzinfo=ZoneInfo("Australia/Sydney")).astimezone(
        timezone.utc).replace(tzinfo=None)


def test_pack_registers_routes_and_job():
    paths = {route.path for router in PACK.routers for route in router.routes}
    assert {"/admin/on-call", "/admin/on-call/rotas", "/admin/on-call/rotas/{rota_id:int}",
            "/admin/on-call/rotas/{rota_id:int}/overrides", "/admin/on-call/policies",
            "/admin/on-call/pages/{page_id:int}/acknowledge", "/api/on-call/now", "/api/on-call/pages"} <= paths
    assert on_call.run_job in PACK.background_jobs
    from app.core.notifications import DEFAULT_NOTIFICATION_EVENTS

    assert DEFAULT_NOTIFICATION_EVENTS["oncall.page"]["default_channel_email"] is True


def test_rota_hands_over_weekly_at_local_time():
    assert on_call.shift_at(ROTA, _sydney(2026, 11, 2, 8, 59)) is None  # before the first handover
    first = on_call.shift_at(ROTA, _sydney(2026, 11, 2, 9, 0))
    assert first["user_id"] == 10 and first["next_user_id"] == 20 and first["ends_at"] == _sydney(2026, 11, 9, 9)
    assert on_call.shift_at(ROTA, _sydney(2026, 11, 9, 8, 59))["user_id"] == 10
    assert on_call.shift_at(ROTA, _sydney(2026, 11, 9, 9, 0))["user_id"] == 20
    assert on_call.shift_at(ROTA, _sydney(2026, 11, 23, 12))["user_id"] == 10  # wrapped around
    daily = {**ROTA, "shift_days": 1, "member_ids": [10, 20]}
    assert [on_call.shift_at(daily, _sydney(2026, 11, day, 10))["user_id"] for day in (2, 3, 4)] == [10, 20, 10]
    assert on_call.shift_at({**ROTA, "member_ids": []}, _sydney(2026, 11, 3, 10)) is None


def test_handover_keeps_local_time_across_daylight_saving():
    # Sydney leaves daylight saving on 4 April 2027: handover stays at 09:00 local.
    rota = {**ROTA, "starts_on": date(2027, 3, 29), "member_ids": [10, 20]}
    before = on_call.shift_at(rota, _sydney(2027, 4, 5, 8, 59))
    after = on_call.shift_at(rota, _sydney(2027, 4, 5, 9, 0))
    assert before["user_id"] == 10 and after["user_id"] == 20
    assert before["ends_at"] == _sydney(2027, 4, 5, 9, 0)


def test_cover_wins_over_the_rota_and_upcoming_shifts():
    at = _sydney(2026, 11, 4, 22)
    cover = [{"rota_id": 1, "user_id": 99, "starts_at": at - timedelta(hours=1), "ends_at": at + timedelta(hours=1),
              "reason": "Swap"}]
    now = on_call.on_call_at(ROTA, cover, at)
    assert now["user_id"] == 99 and now["override"] and now["next_user_id"] == 10
    assert on_call.on_call_at(ROTA, cover, at + timedelta(hours=2))["user_id"] == 10
    assert on_call.on_call_at(ROTA, [{**cover[0], "rota_id": 2}], at)["user_id"] == 10
    shifts = on_call.upcoming_shifts(ROTA, at, count=3)
    assert [shift["user_id"] for shift in shifts] == [10, 20, 30]
    early = on_call.upcoming_shifts(ROTA, _sydney(2026, 10, 1, 9), count=2)
    assert [shift["user_id"] for shift in early] == [10, 20]


def _form(**values):
    items = []
    for key, value in values.items():
        for item in value if isinstance(value, list) else [value]:
            items.append((key, str(item)))
    return ImmutableMultiDict(items)


def test_rota_form_orders_members_by_position():
    values = on_call.parse_rota(_form(name="After hours", timezone="Australia/Sydney", handover_time="09:00",
                                      shift_days="7", starts_on="2026-11-02", member_ids=[10, 20, 30, 99, 10],
                                      position_10="3", position_20="1", position_30="2"),
                                technician_ids={10, 20, 30})
    assert values["member_ids"] == [20, 30, 10] and values["starts_on"] == date(2026, 11, 2)
    with pytest.raises(on_call.OnCallError) as excinfo:
        on_call.parse_rota(_form(name="", timezone="Mars/Base", handover_time="25:00", shift_days="0", starts_on="x"),
                           technician_ids={10})
    assert set(excinfo.value.errors) == {"name", "timezone", "handover_time", "shift_days", "starts_on", "member_ids"}


def test_override_form_uses_the_rota_time_zone():
    from zoneinfo import ZoneInfo

    values = on_call.parse_override(_form(user_id="10", starts_at="2026-12-24T17:00", ends_at="2026-12-27T09:00"),
                                    technician_ids={10}, zone=ZoneInfo("Australia/Sydney"))
    assert values["starts_at"] == _sydney(2026, 12, 24, 17) and values["reason"] is None
    with pytest.raises(on_call.OnCallError) as excinfo:
        on_call.parse_override(_form(user_id="5", starts_at="2026-12-27T09:00", ends_at="2026-12-24T09:00"),
                               technician_ids={10}, zone=ZoneInfo("UTC"))
    assert set(excinfo.value.errors) == {"user_id", "ends_at"}


def test_policy_form_and_summary():
    values = on_call.parse_policy(_form(name="Urgent after hours", rota_id="1", company_id="all",
                                        priorities=["urgent", "high", "bogus"], outside_hours_only="1",
                                        step_0_target="on_call", step_0_after="30", step_1_target="next",
                                        step_1_after="15", step_2_target="", step_3_target="user",
                                        step_3_user_id="30", step_3_after="45", is_enabled="1"),
                                  rota_ids={1}, company_ids={5}, technician_ids={10, 20, 30})
    assert values["steps"] == [{"target": "on_call", "user_id": None, "after_minutes": 0},
                               {"target": "next", "user_id": None, "after_minutes": 15},
                               {"target": "user", "user_id": 30, "after_minutes": 45}]
    assert values["priorities"] == ["urgent", "high"] and values["company_id"] is None and values["outside_hours_only"]
    lines = on_call.describe_policy({**values, "company_id": None}, {30: "Sam"})
    assert lines == ["Urgent, High tickets for every company, raised outside business hours.",
                     "Straight away, page whoever is on call.",
                     "If nobody responds within 15 min, page the next person on the rota.",
                     "If nobody responds within 45 min, page Sam."]
    with pytest.raises(on_call.OnCallError) as excinfo:
        on_call.parse_policy(_form(name="X", company_id="7", step_0_target="on_call", step_1_target="user",
                                   step_1_user_id="99"),
                             rota_ids={1}, company_ids={5}, technician_ids={10})
    assert set(excinfo.value.errors) == {"company_id", "rota_id", "step_1"}
    with pytest.raises(on_call.OnCallError) as excinfo:
        on_call.parse_policy(_form(name="X"), rota_ids=set(), company_ids=set(), technician_ids=set())
    assert "steps" in excinfo.value.errors


@pytest.mark.asyncio
async def test_policy_matching(monkeypatch):
    monkeypatch.setattr(on_call, "_outside_hours", AsyncMock(return_value=True))
    policy = {"company_id": 5, "priorities": ["urgent"], "outside_hours_only": True}
    ticket = {"company_id": 5, "priority": "Urgent", "created_at": datetime(2026, 11, 30, 2)}
    assert await on_call.matches(policy, ticket)
    assert not await on_call.matches(policy, {**ticket, "company_id": 6})
    assert not await on_call.matches(policy, {**ticket, "priority": "low"})
    monkeypatch.setattr(on_call, "_outside_hours", AsyncMock(return_value=False))
    assert not await on_call.matches(policy, ticket)
    assert await on_call.matches({**policy, "outside_hours_only": False, "priorities": []}, {**ticket, "priority": None})


@pytest.mark.asyncio
async def test_run_pages_escalates_and_stops(monkeypatch):
    now = datetime(2026, 11, 30, 14, 0)  # 01:00 in Sydney
    policy = {"id": 7, "name": "Urgent", "rota_id": 1, "company_id": None, "priorities": [], "outside_hours_only": False,
              "steps": [{"target": "on_call", "after_minutes": 0}, {"target": "next", "after_minutes": 15},
                        {"target": "user", "user_id": 30, "after_minutes": 30}],
              "created_at": now - timedelta(days=1)}
    rota = {**ROTA, "starts_on": date(2026, 11, 30)}
    monkeypatch.setattr(repo, "list_policies", AsyncMock(return_value=[policy]))
    monkeypatch.setattr(repo, "list_rotas", AsyncMock(return_value=[{**rota, "starts_on": date(2026, 11, 23)}]))
    monkeypatch.setattr(repo, "list_overrides", AsyncMock(return_value=[]))
    from app.services import scheduling

    monkeypatch.setattr(scheduling, "list_technicians", AsyncMock(return_value=[{"id": 10}, {"id": 20}, {"id": 30}]))
    notify = AsyncMock()
    monkeypatch.setattr(on_call, "_notify", notify)
    ticket = {"id": 55, "ticket_number": "1055", "subject": "Server down", "company_id": 5, "priority": "urgent",
              "created_at": now - timedelta(minutes=2), "company_name": "Contoso"}
    monkeypatch.setattr(repo, "candidate_tickets", AsyncMock(return_value=[ticket]))
    monkeypatch.setattr(repo, "page_ticket_ids", AsyncMock(return_value=set()))
    create = AsyncMock(return_value=900)
    monkeypatch.setattr(repo, "create_page", create)
    monkeypatch.setattr(repo, "list_open_pages", AsyncMock(return_value=[]))
    assert await on_call.run(now) == {"started": 1, "escalated": 0, "closed": 0}
    # 23 Nov + 1 week = 30 Nov 09:00 Sydney: the second member (20) is on call.
    assert create.await_args.kwargs["paged_user_ids"] == [20]
    assert notify.await_args.args[0] == [20] and notify.await_args.kwargs == {"step_number": 1}

    page = {"id": 900, "policy_id": 7, "ticket_id": 55, "step_index": 0, "started_at": now,
            "last_paged_at": now, "paged_user_ids": [20], "ticket_status": "open", "ticket_number": "1055",
            "subject": "Server down", "company_name": "Contoso"}
    monkeypatch.setattr(repo, "list_open_pages", AsyncMock(return_value=[page]))
    monkeypatch.setattr(repo, "page_ticket_ids", AsyncMock(return_value={55}))
    monkeypatch.setattr(repo, "responders_since", AsyncMock(return_value=[]))
    advance = AsyncMock()
    monkeypatch.setattr(repo, "advance_page", advance)
    assert (await on_call.run(now + timedelta(minutes=14)))["escalated"] == 0
    assert (await on_call.run(now + timedelta(minutes=15)))["escalated"] == 1
    assert advance.await_args.kwargs["step_index"] == 1 and advance.await_args.kwargs["paged_user_ids"] == [20, 30]
    assert notify.await_args.args[0] == [30]  # the next person on the rota

    close = AsyncMock()
    monkeypatch.setattr(repo, "close_page", close)
    monkeypatch.setattr(repo, "responders_since", AsyncMock(return_value=[1234, 30]))  # 1234 is the requester
    assert (await on_call.run(now + timedelta(minutes=20)))["closed"] == 1
    assert close.await_args.kwargs["status"] == "acknowledged" and close.await_args.kwargs["user_id"] == 30
    monkeypatch.setattr(repo, "responders_since", AsyncMock(return_value=[1234]))
    monkeypatch.setattr(repo, "list_open_pages", AsyncMock(return_value=[{**page, "ticket_status": "Resolved"}]))
    assert (await on_call.run(now + timedelta(minutes=21)))["closed"] == 1
    assert close.await_args.kwargs["status"] == "closed"


@pytest.mark.asyncio
async def test_old_tickets_are_not_paged_by_a_new_policy(monkeypatch):
    now = datetime(2026, 11, 30, 14, 0)
    policy = {"id": 7, "name": "P", "rota_id": None, "company_id": None, "priorities": [], "outside_hours_only": False,
              "steps": [{"target": "user", "user_id": 10, "after_minutes": 0}], "created_at": now}
    monkeypatch.setattr(repo, "list_policies", AsyncMock(return_value=[policy]))
    monkeypatch.setattr(repo, "list_rotas", AsyncMock(return_value=[]))
    monkeypatch.setattr(repo, "list_open_pages", AsyncMock(return_value=[]))
    from app.services import scheduling

    monkeypatch.setattr(scheduling, "list_technicians", AsyncMock(return_value=[]))
    monkeypatch.setattr(repo, "candidate_tickets", AsyncMock(return_value=[
        {"id": 1, "created_at": now - timedelta(hours=1)}]))
    monkeypatch.setattr(repo, "page_ticket_ids", AsyncMock(return_value=set()))
    create = AsyncMock()
    monkeypatch.setattr(repo, "create_page", create)
    assert (await on_call.run(now))["started"] == 0
    create.assert_not_awaited()


@pytest.mark.asyncio
async def test_notify_uses_the_oncall_event(monkeypatch):
    from app.services import notifications

    emit = AsyncMock()
    monkeypatch.setattr(notifications, "emit_notification", emit)
    await on_call._notify([10, 20], {"id": 55, "ticket_number": "1055", "subject": "Down", "company_name": "C"},
                          {"name": "Urgent"}, 900, step_number=2)
    assert emit.await_count == 2
    call = emit.await_args.kwargs
    assert call["event_type"] == "oncall.page" and call["user_id"] == 20
    assert call["message"].startswith("Escalation 2: On call: ticket #1055 Down (C)")
    assert call["metadata"]["page_id"] == 900


def test_migration_runs_on_sqlite():
    sql = (ROOT / "migrations/595_on_call.sql").read_text()
    adapted = db._adapt_sql_for_sqlite(sql)
    connection = sqlite3.connect(":memory:")
    for table in ("companies", "users", "tickets"):
        connection.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY)")
    for statement in db._split_sql_statements(adapted):
        connection.execute(statement)
    connection.execute("INSERT INTO on_call_rotas (name, starts_on) VALUES ('R', '2026-11-02')")
    row = connection.execute("SELECT timezone, handover_time, shift_days FROM on_call_rotas").fetchone()
    assert row == ("UTC", "09:00", 7)


def test_page_renders_with_editors():
    from tests.test_rmm_scripts import _environment

    env = _environment()
    env.globals["static_url"] = lambda path: path
    rota = {**ROTA, "now": {"user_id": 10, "next_user_id": 20, "override": True, "ends_at": datetime(2026, 12, 1)},
            "upcoming": [{"user_id": 10, "starts_at": datetime(2026, 11, 30)}], "overrides": [
                {"id": 4, "user_id": 10, "user_email": "a@x", "starts_at": datetime(2026, 11, 30),
                 "ends_at": datetime(2026, 12, 1), "reason": "<b>Swap</b>"}],
            "member_names": ["Ann", "Bob", "Cy"]}
    policy = {"id": 7, "name": "Urgent", "rota_name": "After hours", "company_name": None, "outside_hours_only": True,
              "is_enabled": False, "summary": ["Tickets of any priority for every company."]}
    page = {"id": 900, "ticket_id": 55, "ticket_number": "1055", "subject": "Down", "company_name": "C",
            "policy_name": "Urgent", "step_index": 0, "started_at": datetime(2026, 11, 30), "paged_names": ["Bob"]}
    common = dict(rotas=[rota], policies=[policy], pages=[page], people={10: "Ann", 20: "Bob"},
                  technicians=[{"id": 10, "name": "Ann"}, {"id": 20, "name": "Bob"}], companies=[{"id": 5, "name": "C"}],
                  can_edit=True, errors={"name": "Name the rota."}, targets=on_call.TARGETS,
                  priorities=on_call.PRIORITIES, max_steps=on_call.MAX_STEPS, timezones=["UTC", "Australia/Sydney"],
                  current_user={"id": 10}, now=datetime(2026, 11, 30))
    html = env.get_template("on_call/index.html").render(
        rota_editing={"id": 1, "name": "After hours", "member_ids": [10], "positions": {10: 1}, "timezone": "UTC",
                      "handover_time": "09:00", "shift_days": 7, "starts_on": "2026-11-02"},
        policy_editing=None, cover_for=None, **common)
    assert "Ann" in html and "Cover" in html and "&lt;b&gt;Swap&lt;/b&gt;" in html and "Acknowledge" in html
    assert 'action="/admin/on-call/rotas/1"' in html and "Name the rota." in html and "Off" in html
    policy_html = env.get_template("on_call/index.html").render(
        rota_editing=None, cover_for={"id": 1, "name": "After hours", "timezone": "UTC"},
        policy_editing={"id": None, "priorities": ["urgent"], "outside_hours_only": True, "is_enabled": True,
                        "company_id": "all", "steps": [{"target": "on_call", "after_minutes": 0}]}, **common)
    assert 'name="step_4_target"' in policy_html and 'action="/admin/on-call/rotas/1/overrides"' in policy_html
    source = (ROOT / "app/templates/on_call/index.html").read_text()
    assert "<dialog" not in source and "onclick=" not in source
    assert source.count('{% include "partials/csrf.html" %}') == 7


@pytest.mark.asyncio
async def test_repository_queries_bind_every_value(monkeypatch):
    calls = []

    def record(sql, params=None):
        calls.append((sql, params or ()))

    monkeypatch.setattr(db, "fetch_all", AsyncMock(side_effect=lambda sql, params=None: record(sql, params) or []))
    monkeypatch.setattr(db, "fetch_one", AsyncMock(side_effect=lambda sql, params=None: record(sql, params)))
    monkeypatch.setattr(db, "execute", AsyncMock(side_effect=lambda sql, params=None: record(sql, params)))
    monkeypatch.setattr(db, "execute_returning_lastrowid",
                        AsyncMock(side_effect=lambda sql, params=None: record(sql, params) or 1))
    now = datetime(2026, 11, 30)
    rota = {"name": "R", "timezone": "UTC", "handover_time": "09:00", "shift_days": 7, "starts_on": date(2026, 11, 2),
            "member_ids": [1]}
    policy = {"name": "P", "rota_id": 1, "company_id": None, "priorities": ["urgent"], "outside_hours_only": True,
              "steps": [], "is_enabled": True}
    await repo.list_rotas()
    await repo.get_rota(1)
    await repo.save_rota(None, rota)
    await repo.save_rota(1, rota)
    await repo.delete_rota(1)
    await repo.list_overrides([2, 1], ending_after=now)
    await repo.add_override(rota_id=1, user_id=1, starts_at=now, ends_at=now, reason=None, created_by_user_id=1)
    await repo.get_override(1)
    await repo.delete_override(1)
    await repo.list_policies()
    await repo.list_policies(enabled_only=True)
    await repo.get_policy(1)
    await repo.save_policy(None, policy)
    await repo.save_policy(1, policy)
    await repo.delete_policy(1)
    await repo.candidate_tickets(now)
    await repo.page_ticket_ids(1)
    await repo.create_page(policy_id=1, ticket_id=1, now=now, paged_user_ids=[1])
    await repo.list_open_pages()
    await repo.get_page(1)
    await repo.advance_page(1, step_index=1, now=now, paged_user_ids=[1])
    await repo.close_page(1, status="closed", now=now)
    await repo.responders_since(1, now)
    for sql, params in calls:
        assert sql.count("%s") == len(params), sql
