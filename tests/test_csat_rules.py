"""Tests for choosing which resolved tickets get a CSAT survey (rule sets and send percentage)."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core.database import db
from app.features.csat import PACK
from app.repositories import csat as csat_repo
from app.services import csat as csat_service

MIGRATION = Path("migrations/637_csat_sampling_and_rule_sets.sql")


def _settings(**overrides):
    values = {"enabled": True, "delay_minutes": 0, "low_score_threshold": 2, "expiry_days": 14, "enabled_at": None}
    values.update(overrides)
    return csat_service.CsatSettings(**values)


def _rule(rule_id, conditions, *, enabled=True, percentage=None, name=None):
    return {
        "id": rule_id,
        "name": name or f"Rule {rule_id}",
        "enabled": enabled,
        "conditions": conditions,
        "send_percentage": percentage,
    }


def _context(**ticket):
    return {"ticket": ticket}


# ---------------------------------------------------------------------------
# Migration
# ---------------------------------------------------------------------------


def test_migration_header_and_statements():
    sql = MIGRATION.read_text(encoding="utf-8")
    assert sql.startswith("-- phase: expand")
    assert "ADD COLUMN IF NOT EXISTS send_percentage" in sql
    assert "CREATE TABLE IF NOT EXISTS csat_rule_sets" in sql
    assert "ADD COLUMN IF NOT EXISTS csat_rule_set_id" in sql


def test_migration_runs_on_sqlite_after_the_csat_tables():
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE companies (id INTEGER PRIMARY KEY)")
    connection.execute("CREATE TABLE tickets (id INTEGER PRIMARY KEY)")
    connection.execute(
        "CREATE TABLE message_templates (id INTEGER PRIMARY KEY, slug TEXT UNIQUE, name TEXT, "
        "description TEXT, content_type TEXT, content TEXT)"
    )
    for path in (Path("migrations/578_ticket_csat_surveys.sql"), MIGRATION):
        adapted = db._adapt_sql_for_sqlite(path.read_text(encoding="utf-8"))
        for statement in db._split_sql_statements(adapted):
            connection.execute(statement.replace("INSERT IGNORE INTO", "INSERT OR IGNORE INTO"))
    assert connection.execute("SELECT send_percentage FROM csat_settings WHERE id = 1").fetchone() == (100,)
    connection.execute("INSERT INTO csat_rule_sets (name, conditions) VALUES ('Printers', '{}')")
    assert connection.execute("SELECT enabled, position, send_percentage FROM csat_rule_sets").fetchone() == (1, 0, None)
    connection.execute("INSERT INTO tickets (id) VALUES (1)")
    connection.execute("INSERT INTO ticket_csat_surveys (ticket_id, csat_rule_set_id) VALUES (1, 1)")


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


def test_settings_form_clamps_send_percentage():
    assert csat_service.parse_settings_form({"send_percentage": "150"}, _settings()).send_percentage == 100
    assert csat_service.parse_settings_form({"send_percentage": "-3"}, _settings()).send_percentage == 0
    assert csat_service.parse_settings_form({"send_percentage": "25"}, _settings()).send_percentage == 25
    kept = csat_service.parse_settings_form({}, _settings(send_percentage=40))
    assert kept.send_percentage == 40


@pytest.mark.asyncio
async def test_load_settings_defaults_send_percentage_to_every_ticket(monkeypatch):
    monkeypatch.setattr(csat_repo, "get_settings", AsyncMock(return_value={"enabled": 1}))
    assert (await csat_service.load_settings()).send_percentage == 100


# ---------------------------------------------------------------------------
# Conditions
# ---------------------------------------------------------------------------


def test_rows_become_an_automation_filter_with_typed_values():
    conditions = csat_service.conditions_from_rows(
        [
            {"field": "ticket.category", "operator": "equals", "value": "Printers"},
            {"field": "ticket.has_billable_time", "operator": "equals", "value": "true"},
            {"field": "ticket.billable_minutes", "operator": "greater_than", "value": "30"},
            {"field": "ticket.company_id", "operator": "in", "value": "3, 5"},
            {"field": "ticket.subject", "operator": "contains", "value": "VPN"},
            {"field": "ticket.sla_breached", "operator": "equals", "value": "false"},
        ]
    )
    assert conditions == {
        "all": [
            {"match": {"ticket.category": "Printers"}},
            {"match": {"ticket.has_billable_time": True}},
            {"greater_than": {"ticket.billable_minutes": 30}},
            {"in": {"ticket.company_id": [3, 5]}},
            {"contains": {"ticket.subject": "VPN"}},
            {"match": {"ticket.sla_breached": False}},
        ]
    }


def test_rows_round_trip_through_the_stored_filter():
    rows = [
        {"field": "ticket.category", "operator": "not_equals", "value": "Spam"},
        {"field": "ticket.company_id", "operator": "in", "value": "3, 5"},
        {"field": "ticket.sla_breached", "operator": "equals", "value": "true"},
        {"field": "ticket.custom_fields.region", "operator": "equals", "value": "North"},
    ]
    assert csat_service.rows_from_conditions(csat_service.conditions_from_rows(rows)) == rows
    assert csat_service.rows_from_conditions({}) == []
    assert csat_service.rows_from_conditions({"any": [{"match": {"ticket.status": "closed"}}]}) is None


@pytest.mark.parametrize(
    "row",
    [
        {"field": "", "operator": "equals", "value": "x"},
        {"field": "reply.body", "operator": "equals", "value": "x"},
        {"field": "ticket.subject; DROP", "operator": "equals", "value": "x"},
        {"field": "ticket.subject", "operator": "greater_than", "value": "x"},
        {"field": "ticket.billable_minutes", "operator": "equals", "value": "lots"},
        {"field": "ticket.subject", "operator": "equals", "value": "  "},
        {"field": "ticket.subject", "operator": "regex", "value": "("},
        {"field": "ticket.sla_breached", "operator": "equals", "value": "maybe"},
        {"field": "ticket.subject", "operator": "equals", "value": "x" * 501},
    ],
)
def test_invalid_rows_are_rejected_with_a_message(row):
    with pytest.raises(csat_service.RuleSetError) as error:
        csat_service.conditions_from_rows([row])
    assert str(error.value)


def test_too_many_conditions_are_rejected():
    rows = [{"field": "ticket.subject", "operator": "contains", "value": "x"}] * (csat_service.MAX_CONDITIONS + 1)
    with pytest.raises(csat_service.RuleSetError):
        csat_service.conditions_from_rows(rows)


def test_api_may_send_an_automation_filter_object():
    advanced = {"any": [{"match": {"ticket.priority": "urgent"}}, {"match": {"ticket.sla_breached": True}}]}
    assert csat_service.validate_conditions(advanced) == advanced
    simple = {"match": {"ticket.category": "Printers"}}
    assert csat_service.validate_conditions(simple) == {"all": [simple]}
    with pytest.raises(csat_service.RuleSetError):
        csat_service.validate_conditions("not a filter")


def test_parse_rule_set_form_reads_name_rows_and_percentage():
    form = {
        "name": "  Printer   tickets ",
        "description": "",
        "enabled": "1",
        "conditions_json": json.dumps([{"field": "ticket.category", "operator": "equals", "value": "Printers"}]),
        "percentage_mode": "custom",
        "send_percentage": "25",
    }
    parsed = csat_service.parse_rule_set_form(form)
    assert parsed.name == "Printer tickets"
    assert parsed.description is None and parsed.enabled
    assert parsed.send_percentage == 25
    assert parsed.conditions == {"all": [{"match": {"ticket.category": "Printers"}}]}
    default = csat_service.parse_rule_set_form({**form, "percentage_mode": "default", "enabled": None})
    assert default.send_percentage is None and not default.enabled


@pytest.mark.parametrize(
    "overrides",
    [{"name": ""}, {"conditions_json": "{nope"}, {"send_percentage": "101"}, {"send_percentage": "half"}],
)
def test_parse_rule_set_form_rejects_bad_input(overrides):
    form = {"name": "R", "conditions_json": "[]", "percentage_mode": "custom", "send_percentage": "10", **overrides}
    with pytest.raises(csat_service.RuleSetError):
        csat_service.parse_rule_set_form(form)


def test_describe_rule_set_in_plain_english():
    rule = _rule(
        1,
        csat_service.conditions_from_rows(
            [
                {"field": "ticket.company_id", "operator": "equals", "value": "3"},
                {"field": "ticket.subject", "operator": "contains", "value": "VPN"},
                {"field": "ticket.sla_breached", "operator": "equals", "value": "true"},
                {"field": "ticket.priority", "operator": "in", "value": "high, urgent"},
            ]
        ),
    )
    assert csat_service.describe_rule_set(rule, company_names={3: "Acme"}) == [
        "Company is “Acme”",
        "Subject contains “VPN”",
        "SLA breached: yes",
        "Priority is one of “High, Urgent”",
    ]
    assert csat_service.describe_rule_set(_rule(2, {})) == ["Every resolved ticket"]


# ---------------------------------------------------------------------------
# Choosing tickets
# ---------------------------------------------------------------------------


def test_without_rule_sets_every_ticket_is_eligible_at_the_default_share():
    assert csat_service.choose(_context(), [], default_percentage=100).selected
    assert not csat_service.choose(_context(), [], default_percentage=0).selected
    assert csat_service.choose(_context(), [], default_percentage=30, roll=29).selected
    assert not csat_service.choose(_context(), [], default_percentage=30, roll=30).selected


def test_disabled_rule_sets_are_ignored():
    rules = [_rule(1, {"match": {"ticket.category": "Printers"}}, enabled=False)]
    assert csat_service.choose(_context(category="Email"), rules, default_percentage=100).selected


def test_tickets_matching_no_rule_set_are_not_surveyed():
    rules = [_rule(1, {"all": [{"match": {"ticket.category": "Printers"}}]})]
    choice = csat_service.choose(_context(category="Email"), rules, default_percentage=100)
    assert not choice.selected and choice.rule_set_id is None
    assert "Did not match" in choice.reason


def test_first_matching_rule_set_decides_the_share():
    rules = [
        _rule(1, {"all": [{"match": {"ticket.sla_breached": True}}]}, percentage=100),
        _rule(2, {"all": [{"match": {"ticket.category": "Printers"}}]}, percentage=10),
    ]
    breached = csat_service.choose(
        _context(category="Printers", sla_breached=True), rules, default_percentage=50, roll=90
    )
    assert breached.selected and breached.rule_set_id == 1
    sampled_out = csat_service.choose(
        _context(category="Printers", sla_breached=False), rules, default_percentage=50, roll=10
    )
    assert not sampled_out.selected and sampled_out.rule_set_id == 2
    assert "10%" in sampled_out.reason


def test_rule_set_without_its_own_share_uses_the_default():
    rules = [_rule(1, {"all": [{"match": {"ticket.category": "Printers"}}]})]
    assert csat_service.choose(_context(category="Printers"), rules, default_percentage=40, roll=39).selected
    assert not csat_service.choose(_context(category="Printers"), rules, default_percentage=40, roll=40).selected


def test_example_rule_sets_from_the_request():
    rules = [
        _rule(1, csat_service.conditions_from_rows([{"field": "ticket.category", "operator": "equals", "value": "Printers"}])),
        _rule(2, csat_service.conditions_from_rows([{"field": "ticket.has_billable_time", "operator": "equals", "value": "true"}])),
        _rule(3, csat_service.conditions_from_rows([{"field": "ticket.sla_breached", "operator": "equals", "value": "false"}])),
        _rule(
            4,
            csat_service.conditions_from_rows(
                [
                    {"field": "ticket.company_id", "operator": "equals", "value": "7"},
                    {"field": "ticket.subject", "operator": "contains", "value": "Onboarding"},
                ]
            ),
        ),
    ]
    base = {"category": "Email", "has_billable_time": False, "sla_breached": True, "company_id": 1, "subject": "Hi"}

    def chosen(**changes):
        return csat_service.choose(_context(**{**base, **changes}), rules, default_percentage=100).rule_set_id

    assert chosen() is None
    assert chosen(category="Printers") == 1
    assert chosen(has_billable_time=True) == 2
    assert chosen(sla_breached=False) == 3
    assert chosen(company_id=7, subject="New starter Onboarding") == 4
    assert chosen(company_id=8, subject="New starter Onboarding") is None


def test_a_rule_set_with_no_conditions_matches_everything():
    assert csat_service.choose(_context(), [_rule(5, {}, percentage=20)], default_percentage=100, roll=5).rule_set_id == 5


@pytest.mark.asyncio
async def test_due_surveys_record_tickets_that_are_not_picked(monkeypatch):
    monkeypatch.setattr(csat_service, "load_settings", AsyncMock(return_value=_settings(send_percentage=0)))
    monkeypatch.setattr(csat_repo, "list_due_tickets", AsyncMock(return_value=[{"id": 4, "company_id": 2}]))
    monkeypatch.setattr(csat_repo, "list_rule_sets", AsyncMock(return_value=[]))
    claim = AsyncMock(return_value=9)
    monkeypatch.setattr(csat_repo, "claim_ticket", claim)
    mark = AsyncMock()
    monkeypatch.setattr(csat_repo, "mark_not_selected", mark)
    send = AsyncMock()
    monkeypatch.setattr(csat_service, "send_survey", send)
    context = AsyncMock()
    monkeypatch.setattr(csat_service, "ticket_rule_context", context)

    assert await csat_service.send_due_surveys(datetime(2026, 12, 1)) == {"not_selected": 1}
    send.assert_not_awaited()
    context.assert_not_awaited()  # no rule sets: the ticket context is not needed
    assert claim.await_args.kwargs["ticket_id"] == 4
    assert mark.await_args.args[0] == 9


@pytest.mark.asyncio
async def test_due_surveys_send_matching_tickets_with_their_rule_set(monkeypatch):
    monkeypatch.setattr(csat_service, "load_settings", AsyncMock(return_value=_settings()))
    monkeypatch.setattr(
        csat_repo, "list_due_tickets", AsyncMock(return_value=[{"id": 1}, {"id": 2}])
    )
    rules = [_rule(3, {"all": [{"match": {"ticket.category": "Printers"}}]})]
    monkeypatch.setattr(csat_repo, "list_rule_sets", AsyncMock(return_value=rules))
    contexts = {1: _context(category="Printers"), 2: _context(category="Email")}
    monkeypatch.setattr(
        csat_service, "ticket_rule_context", AsyncMock(side_effect=lambda ticket_id, now=None: contexts[ticket_id])
    )
    send = AsyncMock(return_value="sent")
    monkeypatch.setattr(csat_service, "send_survey", send)
    monkeypatch.setattr(csat_repo, "claim_ticket", AsyncMock(return_value=20))
    monkeypatch.setattr(csat_repo, "mark_not_selected", AsyncMock())

    assert await csat_service.send_due_surveys(datetime(2026, 12, 1)) == {"sent": 1, "not_selected": 1}
    assert send.await_args.args[0] == {"id": 1}
    assert send.await_args.kwargs["rule_set_id"] == 3


@pytest.mark.asyncio
async def test_rule_context_adds_sla_and_billable_flags(monkeypatch):
    from app.repositories import tickets as tickets_repo
    from app.services import slas as sla_service
    from app.services import tickets as tickets_service

    monkeypatch.setattr(
        tickets_repo, "get_ticket", AsyncMock(return_value={"id": 5, "category": "Printers", "created_at": datetime(2026, 11, 1)})
    )
    monkeypatch.setattr(
        tickets_service, "_enrich_ticket_context", AsyncMock(side_effect=lambda ticket: {**ticket, "billable_minutes": 15})
    )
    monkeypatch.setattr(
        sla_service,
        "statuses_for_tickets",
        AsyncMock(return_value={5: {"state": "breached", "response_breached": False, "resolution_breached": True}}),
    )
    context = await csat_service.ticket_rule_context(5, now=datetime(2026, 11, 3))
    ticket = context["ticket"]
    assert ticket["has_billable_time"] is True
    assert ticket["sla_breached"] is True and ticket["has_sla"] is True
    assert ticket["sla"]["state"] == "breached"
    assert round(ticket["age_days"]) == 2

    monkeypatch.setattr(sla_service, "statuses_for_tickets", AsyncMock(return_value={}))
    no_sla = (await csat_service.ticket_rule_context(5))["ticket"]
    assert no_sla["has_sla"] is False and no_sla["sla_breached"] is False
    assert no_sla["sla"]["state"] == "not_applicable"


# ---------------------------------------------------------------------------
# Repository and routes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rule_set_queries_bind_every_value(monkeypatch):
    calls: list[tuple[str, tuple]] = []

    async def record(sql, params=None):
        calls.append((sql, params or ()))
        return {"position": 2} if sql.startswith("SELECT COALESCE") else None

    async def record_all(sql, params=None):
        calls.append((sql, params or ()))
        return []

    monkeypatch.setattr(db, "fetch_one", record)
    monkeypatch.setattr(db, "fetch_all", record_all)
    monkeypatch.setattr(db, "execute", record)
    monkeypatch.setattr(db, "execute_returning_lastrowid", AsyncMock(side_effect=lambda sql, params: calls.append((sql, params)) or 4))
    kwargs = {"name": "R", "description": None, "enabled": True, "conditions": {"all": []}, "send_percentage": 5}
    assert await csat_repo.create_rule_set(**kwargs) == 4
    await csat_repo.update_rule_set(4, **kwargs)
    await csat_repo.delete_rule_set(4)
    await csat_repo.reorder_rule_sets([4, 2])
    await csat_repo.get_rule_set(4)
    await csat_repo.list_ticket_categories()
    await csat_repo.mark_not_selected(4, "reason")
    for sql, params in calls:
        assert sql.count("%s") == len(params)
    insert = next(params for sql, params in calls if sql.startswith("INSERT INTO csat_rule_sets"))
    assert insert[3] == 3  # appended after the last position
    assert json.loads(insert[4]) == {"all": []}


@pytest.mark.asyncio
async def test_rule_set_rows_are_normalised(monkeypatch):
    monkeypatch.setattr(
        db,
        "fetch_all",
        AsyncMock(
            return_value=[
                {"id": "2", "name": "A", "enabled": 1, "position": "1", "conditions": '{"all": []}', "send_percentage": "30"},
                {"id": 3, "name": "B", "enabled": 0, "position": 2, "conditions": "not json", "send_percentage": None},
            ]
        ),
    )
    first, second = await csat_repo.list_rule_sets()
    assert first["id"] == 2 and first["enabled"] is True and first["send_percentage"] == 30
    assert first["conditions"] == {"all": []}
    assert second["enabled"] is False and second["conditions"] == {}


@pytest.mark.asyncio
async def test_move_rule_set_swaps_neighbours(monkeypatch):
    monkeypatch.setattr(csat_repo, "list_rule_sets", AsyncMock(return_value=[{"id": 1}, {"id": 2}, {"id": 3}]))
    reorder = AsyncMock()
    monkeypatch.setattr(csat_repo, "reorder_rule_sets", reorder)
    assert await csat_service.move_rule_set(3, "up")
    assert reorder.await_args.args[0] == [1, 3, 2]
    reorder.reset_mock()
    assert await csat_service.move_rule_set(1, "up")
    reorder.assert_not_awaited()
    assert not await csat_service.move_rule_set(9, "down")


def test_pack_registers_rule_set_routes():
    paths = {route.path for router in PACK.routers for route in router.routes}
    assert {
        "/admin/csat/rule-sets",
        "/admin/csat/rule-sets/{rule_set_id:int}",
        "/admin/csat/rule-sets/{rule_set_id:int}/delete",
        "/admin/csat/rule-sets/{rule_set_id:int}/move",
        "/api/csat/rule-sets",
        "/api/csat/rule-sets/{rule_set_id}",
        "/api/csat/tickets/{ticket_id}/rule-check",
    } <= paths


@pytest.mark.asyncio
@pytest.mark.parametrize("handler", ["csat_create_rule_set", "csat_delete_rule_set", "csat_move_rule_set"])
async def test_rule_set_page_routes_require_super_admin(monkeypatch, handler):
    from fastapi.responses import RedirectResponse

    from app.features.csat import routes

    redirect = RedirectResponse("/login")
    main = SimpleNamespace(_require_super_admin_page=AsyncMock(return_value=(None, redirect)))
    monkeypatch.setattr(routes, "_main", lambda: main)
    create = AsyncMock()
    monkeypatch.setattr(csat_service, "create_rule_set", create)
    args = (SimpleNamespace(),) if handler == "csat_create_rule_set" else (1, SimpleNamespace())
    assert await getattr(routes, handler)(*args) is redirect
    create.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_rule_set_route_reports_invalid_input(monkeypatch):
    from app.features.csat import routes

    main = SimpleNamespace(_require_super_admin_page=AsyncMock(return_value=({"id": 1}, None)))
    monkeypatch.setattr(routes, "_main", lambda: main)
    create = AsyncMock()
    monkeypatch.setattr(csat_service, "create_rule_set", create)
    flashed = {}
    monkeypatch.setattr(routes, "flash_redirect", lambda url, message, kind: flashed.update(url=url, message=message, kind=kind))
    request = SimpleNamespace(form=AsyncMock(return_value={"name": "", "conditions_json": "[]"}))
    await routes.csat_create_rule_set(request)
    create.assert_not_awaited()
    assert flashed == {"url": "/admin/csat#csat-rules", "message": "Give the rule set a name.", "kind": "error"}


@pytest.mark.asyncio
async def test_create_rule_set_route_saves_and_audits(monkeypatch):
    from app.features.csat import routes

    main = SimpleNamespace(_require_super_admin_page=AsyncMock(return_value=({"id": 1}, None)))
    monkeypatch.setattr(routes, "_main", lambda: main)
    monkeypatch.setattr(csat_service, "create_rule_set", AsyncMock(return_value=6))
    audit = AsyncMock()
    monkeypatch.setattr(routes.audit_service, "log_action", audit)
    monkeypatch.setattr(routes, "flash_redirect", lambda url, message, kind: (url, kind))
    request = SimpleNamespace(
        form=AsyncMock(
            return_value={
                "name": "Printers",
                "conditions_json": json.dumps([{"field": "ticket.category", "operator": "equals", "value": "Printers"}]),
            }
        )
    )
    assert await routes.csat_create_rule_set(request) == ("/admin/csat#csat-rules", "success")
    assert audit.await_args.kwargs["action"] == "csat.rule_set.create"
    assert audit.await_args.kwargs["entity_id"] == 6


def test_api_rule_set_model_accepts_rows_or_filter_object():
    from app.features.csat import routes

    rows = routes.CsatRuleSetInputModel(
        name="R", conditions=[{"field": "ticket.category", "operator": "equals", "value": "Printers"}]
    )
    assert routes._parse_rule_set_payload(rows).conditions == {"all": [{"match": {"ticket.category": "Printers"}}]}
    raw = routes.CsatRuleSetInputModel(name="R", conditions={"any": [{"match": {"ticket.priority": "urgent"}}]})
    assert routes._parse_rule_set_payload(raw).conditions == {"any": [{"match": {"ticket.priority": "urgent"}}]}
    from fastapi import HTTPException

    bad = routes.CsatRuleSetInputModel(name="R", conditions=[{"field": "nope", "operator": "equals", "value": "x"}])
    with pytest.raises(HTTPException) as error:
        routes._parse_rule_set_payload(bad)
    assert error.value.status_code == 422


def test_admin_page_template_compiles_with_rule_sets():
    import app.main as main_module

    template = main_module.templates.env.get_template("admin/csat.html")
    source = Path("app/templates/admin/csat.html").read_text(encoding="utf-8")
    assert 'id="csat-rule-modal"' in source and 'role="dialog"' in source and "<dialog" not in source
    assert 'name="send_percentage"' in source
    assert 'id="csat-rule-builder-config"' in source
    assert template is not None
