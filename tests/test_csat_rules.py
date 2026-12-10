"""Tests for choosing which resolved tickets get a CSAT survey (rule sets and send percentage)."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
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
    values = {"enabled": True, "low_score_threshold": 2, "expiry_days": 14, "enabled_at": None}
    values.update(overrides)
    return csat_service.CsatSettings(**values)


def _rule(rule_id, conditions, *, enabled=True, percentage=100, delay=60, name=None):
    return {
        "id": rule_id,
        "name": name or f"Rule {rule_id}",
        "enabled": enabled,
        "conditions": conditions,
        "send_percentage": percentage,
        "delay_minutes": delay,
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


def test_settings_no_longer_hold_a_share_or_wait():
    fields = set(csat_service.CsatSettings.__dataclass_fields__)
    assert "send_percentage" not in fields and "delay_minutes" not in fields
    source = Path("app/templates/admin/csat.html").read_text(encoding="utf-8")
    settings_form = source[source.index('action="/admin/csat/settings"'):]
    assert 'name="send_percentage"' not in settings_form
    assert 'name="delay_minutes"' not in settings_form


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


PRINTER_AND_BILLABLE_OR_VIP = {
    "match": "all",
    "items": [
        {"field": "ticket.category", "operator": "equals", "value": "Printer"},
        {
            "match": "any",
            "items": [
                {"field": "ticket.billable_minutes", "operator": "greater_than", "value": "0"},
                {"field": "ticket.company.is_vip", "operator": "equals", "value": "true"},
            ],
        },
    ],
}


def _ticket(category, billable_minutes, is_vip):
    company = csat_service.company_rule_values({"id": 3, "name": "Acme", "is_vip": is_vip})
    return {"ticket": {"category": category, "billable_minutes": billable_minutes, "company": company}}


def test_a_tree_of_groups_becomes_a_nested_automation_filter():
    conditions = csat_service.conditions_from_tree(PRINTER_AND_BILLABLE_OR_VIP)
    assert conditions == {
        "all": [
            {"match": {"ticket.category": "Printer"}},
            {"any": [{"greater_than": {"ticket.billable_minutes": 0}}, {"match": {"ticket.company.is_vip": True}}]},
        ]
    }
    assert csat_service.tree_from_conditions(conditions) == PRINTER_AND_BILLABLE_OR_VIP
    # Groups cannot be shown as flat rows.
    assert csat_service.rows_from_conditions(conditions) is None


@pytest.mark.parametrize(
    ("ticket", "surveyed"),
    [
        (("Printer", 15, 0), True),
        (("Printer", 0, 1), True),
        (("Printer", 0, 0), False),
        (("Email", 15, 1), False),
    ],
)
def test_category_and_billable_time_or_vip_selects_the_right_tickets(ticket, surveyed):
    rule = _rule(1, csat_service.conditions_from_tree(PRINTER_AND_BILLABLE_OR_VIP))
    assert csat_service.choose(_ticket(*ticket), [rule], roll=0).selected is surveyed


def test_any_at_the_top_level_matches_either_condition():
    tree = {
        "match": "any",
        "items": [
            {"field": "ticket.company.is_vip", "operator": "equals", "value": "true"},
            {"field": "ticket.billable_minutes", "operator": "greater_than_or_equal", "value": "60"},
        ],
    }
    rule = _rule(1, csat_service.conditions_from_tree(tree))
    assert csat_service.choose(_ticket("Email", 0, 1), [rule], roll=0).selected
    assert csat_service.choose(_ticket("Email", 60, 0), [rule], roll=0).selected
    assert not csat_service.choose(_ticket("Email", 59, 0), [rule], roll=0).selected


def test_groups_can_hold_groups_two_levels_deep_but_no_further():
    condition = {"field": "ticket.subject", "operator": "contains", "value": "x"}
    two_deep = {"match": "all", "items": [{"match": "any", "items": [{"match": "all", "items": [condition]}]}]}
    stored = csat_service.conditions_from_tree(two_deep)
    assert stored == {"all": [{"any": [{"all": [{"contains": {"ticket.subject": "x"}}]}]}]}
    assert csat_service.tree_from_conditions(stored) == two_deep
    three_deep = {"match": "all", "items": [{"match": "any", "items": [two_deep]}]}
    with pytest.raises(csat_service.RuleSetError):
        csat_service.conditions_from_tree(three_deep)
    # A stored filter deeper than the builder allows is kept as advanced.
    assert csat_service.tree_from_conditions({"all": [{"any": [{"all": [{"any": [{"match": {"ticket.subject": "x"}}]}]}]}]}) is None


@pytest.mark.parametrize(
    "tree",
    [
        {"match": "all", "items": [{"match": "any", "items": []}]},
        {"match": "either", "items": [{"field": "ticket.subject", "operator": "contains", "value": "x"}]},
        {"match": "all", "items": ["ticket.subject"]},
        {"match": "all", "items": [{"match": "any", "items": [{"field": "ticket.subject", "operator": "equals", "value": ""}]}]},
    ],
)
def test_bad_trees_are_rejected_with_a_message(tree):
    with pytest.raises(csat_service.RuleSetError) as error:
        csat_service.conditions_from_tree(tree)
    assert str(error.value)


def test_the_condition_limit_counts_conditions_inside_groups():
    condition = {"field": "ticket.subject", "operator": "contains", "value": "x"}
    half = csat_service.MAX_CONDITIONS // 2 + 1
    tree = {"match": "all", "items": [{"match": "any", "items": [condition] * half}, {"match": "any", "items": [condition] * half}]}
    with pytest.raises(csat_service.RuleSetError):
        csat_service.conditions_from_tree(tree)


def test_other_automation_fields_can_be_compared_as_numbers():
    rows = [{"field": "ticket.custom_fields.seats", "operator": "less_than", "value": "10"}]
    assert csat_service.conditions_from_rows(rows) == {"all": [{"less_than": {"ticket.custom_fields.seats": 10}}]}
    with pytest.raises(csat_service.RuleSetError):
        csat_service.conditions_from_rows([{**rows[0], "value": "lots"}])
    assert csat_service.OPERATOR_SYMBOLS["greater_than"] == ">"


def test_describe_rule_set_brackets_groups():
    rule = _rule(1, csat_service.conditions_from_tree(PRINTER_AND_BILLABLE_OR_VIP))
    assert csat_service.describe_rule_set(rule) == [
        "Category is “Printer”",
        "(Billable time (minutes) is more than “0” or VIP company: yes)",
    ]
    either = {"any": [{"match": {"ticket.priority": "urgent"}}, {"match": {"ticket.company.is_vip": True}}]}
    assert csat_service.describe_rule_set(_rule(2, either)) == ["Priority is “Urgent” or VIP company: yes"]
    assert csat_service.describe_rule_set(_rule(3, {"not": {"match": {"ticket.status": "closed"}}})) == [
        "Advanced conditions set through the API"
    ]


def test_parse_rule_set_form_reads_a_tree():
    form = {"name": "Printers", "conditions_json": json.dumps(PRINTER_AND_BILLABLE_OR_VIP), "send_percentage": "100",
            "delay_minutes": "60"}
    parsed = csat_service.parse_rule_set_form(form)
    assert parsed.conditions == csat_service.conditions_from_tree(PRINTER_AND_BILLABLE_OR_VIP)


def test_company_rule_values_give_flags_as_booleans_and_leave_out_secrets():
    values = csat_service.company_rule_values(
        {"id": 3, "name": "Acme", "is_vip": 1, "require_po": "0", "is_demo": None, "invoice_due_days": 14,
         "payment_method": "card", "email_domains": ["acme.test"], "trello_token": "secret", "trello_api_key": "k"}
    )
    assert values["is_vip"] is True and values["require_po"] is False and values["is_demo"] is False
    assert values["invoice_due_days"] == 14 and values["email_domains"] == ["acme.test"]
    assert "trello_token" not in values and "trello_api_key" not in values
    assert csat_service.company_rule_values(None) is None


def test_company_fields_are_offered_in_the_builder():
    company_paths = {field["path"] for field in csat_service.CONDITION_FIELDS if field["group"] == "Company"}
    assert {"ticket.company_id", "ticket.company.is_vip", "ticket.company.require_po"} <= company_paths


def test_parse_rule_set_form_reads_name_rows_share_and_wait():
    form = {
        "name": "  Printer   tickets ",
        "description": "",
        "enabled": "1",
        "conditions_json": json.dumps([{"field": "ticket.category", "operator": "equals", "value": "Printers"}]),
        "send_percentage": "25",
        "delay_minutes": "1440",
    }
    parsed = csat_service.parse_rule_set_form(form)
    assert parsed.name == "Printer tickets"
    assert parsed.description is None and parsed.enabled
    assert parsed.send_percentage == 25
    assert parsed.delay_minutes == 1440
    assert parsed.conditions == {"all": [{"match": {"ticket.category": "Printers"}}]}
    defaults = csat_service.parse_rule_set_form({**form, "send_percentage": "", "delay_minutes": "", "enabled": None})
    assert defaults.send_percentage == 100 and defaults.delay_minutes == 60 and not defaults.enabled


@pytest.mark.parametrize(
    "overrides",
    [
        {"name": ""},
        {"conditions_json": "{nope"},
        {"send_percentage": "101"},
        {"send_percentage": "half"},
        {"delay_minutes": "-1"},
        {"delay_minutes": str(7 * 24 * 60 + 1)},
        {"delay_minutes": "soon"},
    ],
)
def test_parse_rule_set_form_rejects_bad_input(overrides):
    form = {"name": "R", "conditions_json": "[]", "send_percentage": "10", "delay_minutes": "30", **overrides}
    with pytest.raises(csat_service.RuleSetError):
        csat_service.parse_rule_set_form(form)


@pytest.mark.parametrize(
    ("minutes", "text"),
    [(0, "straight away"), (1, "1 minute"), (45, "45 minutes"), (60, "1 hour"), (90, "1 hour 30 minutes"),
     (1440, "1 day"), (1440 * 2 + 360, "2 days 6 hours")],
)
def test_describe_delay(minutes, text):
    assert csat_service.describe_delay(minutes) == text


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


def test_without_rule_sets_no_ticket_is_surveyed():
    choice = csat_service.choose(_context(category="Printers"), [])
    assert not choice.selected and choice.rule_set_id is None
    assert "Did not match" in choice.reason


def test_disabled_rule_sets_are_ignored():
    rules = [_rule(1, {}, enabled=False)]
    assert not csat_service.choose(_context(category="Email"), rules).selected


def test_tickets_matching_no_rule_set_are_not_surveyed():
    rules = [_rule(1, {"all": [{"match": {"ticket.category": "Printers"}}]})]
    choice = csat_service.choose(_context(category="Email"), rules)
    assert not choice.selected and choice.rule_set_id is None


def test_excluded_companies_are_never_surveyed_even_when_a_rule_matches():
    rules = [_rule(1, {})]
    choice = csat_service.choose(_context(company_id=3), rules, company_excluded=True, roll=0)
    assert not choice.selected and choice.rule_set_id is None
    assert "company" in choice.reason


def test_first_matching_rule_set_decides_the_share_and_wait():
    rules = [
        _rule(1, {"all": [{"match": {"ticket.sla_breached": True}}]}, percentage=100, delay=0),
        _rule(2, {"all": [{"match": {"ticket.category": "Printers"}}]}, percentage=10, delay=2880),
    ]
    breached = csat_service.choose(_context(category="Printers", sla_breached=True), rules, roll=90)
    assert breached.selected and breached.rule_set_id == 1 and breached.delay_minutes == 0
    picked = csat_service.choose(_context(category="Printers", sla_breached=False), rules, roll=5)
    assert picked.selected and picked.rule_set_id == 2 and picked.delay_minutes == 2880
    sampled_out = csat_service.choose(_context(category="Printers", sla_breached=False), rules, roll=10)
    assert not sampled_out.selected and sampled_out.rule_set_id == 2
    assert "10%" in sampled_out.reason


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
        return csat_service.choose(_context(**{**base, **changes}), rules).rule_set_id

    assert chosen() is None
    assert chosen(category="Printers") == 1
    assert chosen(has_billable_time=True) == 2
    assert chosen(sla_breached=False) == 3
    assert chosen(company_id=7, subject="New starter Onboarding") == 4
    assert chosen(company_id=8, subject="New starter Onboarding") is None


def test_a_rule_set_with_no_conditions_matches_everything():
    assert csat_service.choose(_context(), [_rule(5, {}, percentage=20)], roll=5).rule_set_id == 5


@pytest.mark.asyncio
async def test_unmatched_tickets_are_recorded_and_never_sent(monkeypatch):
    monkeypatch.setattr(csat_service, "load_settings", AsyncMock(return_value=_settings()))
    monkeypatch.setattr(
        csat_repo, "list_undecided_tickets", AsyncMock(return_value=[{"id": 4, "company_id": 2}])
    )
    monkeypatch.setattr(csat_repo, "list_rule_sets", AsyncMock(return_value=[]))
    claim = AsyncMock(return_value=9)
    monkeypatch.setattr(csat_repo, "claim_ticket", claim)
    mark = AsyncMock()
    monkeypatch.setattr(csat_repo, "mark_not_selected", mark)
    monkeypatch.setattr(csat_repo, "list_scheduled_due", AsyncMock(return_value=[]))
    context = AsyncMock()
    monkeypatch.setattr(csat_service, "ticket_rule_context", context)

    assert await csat_service.send_due_surveys(datetime(2026, 12, 1)) == {"not_selected": 1}
    context.assert_not_awaited()  # no rule sets: nothing to match against
    assert claim.await_args.kwargs["status"] == "pending"
    assert mark.await_args.args[0] == 9


@pytest.mark.asyncio
async def test_matching_tickets_are_scheduled_after_their_rule_sets_wait(monkeypatch):
    now = datetime(2026, 12, 1, 12, 0)
    resolved = datetime(2026, 12, 1, 11, 0)
    monkeypatch.setattr(csat_service, "load_settings", AsyncMock(return_value=_settings()))
    monkeypatch.setattr(
        csat_repo,
        "list_undecided_tickets",
        AsyncMock(return_value=[{"id": 1, "status_changed_at": resolved}, {"id": 2, "status_changed_at": resolved}]),
    )
    rules = [
        _rule(3, {"all": [{"match": {"ticket.category": "Printers"}}]}, delay=1440),
        _rule(4, {"all": [{"match": {"ticket.category": "Email"}}]}, delay=0),
    ]
    monkeypatch.setattr(csat_repo, "list_rule_sets", AsyncMock(return_value=rules))
    contexts = {1: _context(category="Printers"), 2: _context(category="Email")}
    monkeypatch.setattr(
        csat_service, "ticket_rule_context", AsyncMock(side_effect=lambda ticket_id, now=None: contexts[ticket_id])
    )
    claim = AsyncMock(side_effect=[20, 21])
    monkeypatch.setattr(csat_repo, "claim_ticket", claim)
    monkeypatch.setattr(csat_repo, "list_scheduled_due", AsyncMock(return_value=[]))

    assert await csat_service.send_due_surveys(now) == {"scheduled": 2}
    first, second = (call.kwargs for call in claim.await_args_list)
    assert first["status"] == "scheduled" and first["rule_set_id"] == 3
    assert first["send_after"] == resolved + timedelta(days=1) and first["resolved_at"] == resolved
    assert second["rule_set_id"] == 4 and second["send_after"] == resolved


def _scheduled(**overrides):
    row = {
        "survey_id": 30,
        "id": 8,
        "status": "resolved",
        "resolved_at": datetime(2026, 12, 1, 9, 0),
        "status_changed_at": datetime(2026, 12, 1, 9, 0),
        "send_after": datetime(2026, 12, 1, 10, 0),
        "merged_into_ticket_id": None,
        "company_excluded": 0,
    }
    row.update(overrides)
    return row


@pytest.mark.asyncio
async def test_scheduled_survey_is_sent_once_its_wait_is_over(monkeypatch):
    deliver = AsyncMock(return_value="sent")
    monkeypatch.setattr(csat_service, "deliver_survey", deliver)
    row = _scheduled()
    assert await csat_service._send_scheduled(row, _settings(), now=datetime(2026, 12, 1, 10, 5)) == "sent"
    assert deliver.await_args.args[0] == 30


@pytest.mark.asyncio
async def test_scheduled_survey_is_not_sent_once_its_company_is_excluded(monkeypatch):
    deliver = AsyncMock()
    monkeypatch.setattr(csat_service, "deliver_survey", deliver)
    mark = AsyncMock()
    monkeypatch.setattr(csat_repo, "mark_not_selected", mark)
    outcome = await csat_service._send_scheduled(
        _scheduled(company_excluded=1), _settings(), now=datetime(2026, 12, 1, 10, 5)
    )
    assert outcome == "not_selected"
    deliver.assert_not_awaited()
    assert mark.await_args.args == (30, "Its company is not surveyed.")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [{"status": "open"}, {"status_changed_at": datetime(2026, 12, 1, 9, 30)}, {"merged_into_ticket_id": 99}],
)
async def test_scheduled_survey_is_released_when_the_ticket_was_reopened(monkeypatch, changes):
    deliver = AsyncMock()
    monkeypatch.setattr(csat_service, "deliver_survey", deliver)
    release = AsyncMock()
    monkeypatch.setattr(csat_repo, "release_scheduled", release)
    outcome = await csat_service._send_scheduled(_scheduled(**changes), _settings(), now=datetime(2026, 12, 1, 10, 5))
    assert outcome == "released"
    release.assert_awaited_once_with(30)
    deliver.assert_not_awaited()


@pytest.mark.asyncio
async def test_scheduled_survey_that_is_long_overdue_is_dropped(monkeypatch):
    monkeypatch.setattr(csat_service, "deliver_survey", AsyncMock())
    mark = AsyncMock()
    monkeypatch.setattr(csat_repo, "mark_not_selected", mark)
    now = datetime(2026, 12, 1, 10, 0) + csat_service.SEND_WINDOW + timedelta(minutes=1)
    assert await csat_service._send_scheduled(_scheduled(), _settings(), now=now) == "not_selected"


@pytest.mark.asyncio
async def test_undecided_and_scheduled_queries_check_company_exclusions(monkeypatch):
    calls: list[str] = []

    async def record_all(sql, params=None):
        calls.append(sql)
        return []

    monkeypatch.setattr(db, "fetch_all", record_all)
    await csat_repo.list_undecided_tickets(resolved_after=datetime(2026, 1, 1), limit=5)
    await csat_repo.list_scheduled_due(now=datetime(2026, 1, 1), limit=5)
    undecided, scheduled = calls
    assert "csat_company_exclusions" in undecided and "x.company_id IS NULL" in undecided
    assert "csat_company_exclusions" in scheduled and "company_excluded" in scheduled
    assert "s.status = 'scheduled'" in scheduled


@pytest.mark.asyncio
async def test_rule_context_adds_sla_and_billable_flags(monkeypatch):
    from app.repositories import tickets as tickets_repo
    from app.services import slas as sla_service
    from app.services import tickets as tickets_service

    monkeypatch.setattr(
        tickets_repo, "get_ticket", AsyncMock(return_value={"id": 5, "category": "Printers", "created_at": datetime(2026, 11, 1)})
    )
    monkeypatch.setattr(
        tickets_service,
        "_enrich_ticket_context",
        AsyncMock(side_effect=lambda ticket: {
            **ticket, "billable_minutes": 15, "company": {"id": 3, "is_vip": 1, "trello_token": "secret"},
        }),
    )
    monkeypatch.setattr(
        sla_service,
        "statuses_for_tickets",
        AsyncMock(return_value={5: {"state": "breached", "response_breached": False, "resolution_breached": True}}),
    )
    context = await csat_service.ticket_rule_context(5, now=datetime(2026, 11, 3))
    ticket = context["ticket"]
    assert ticket["has_billable_time"] is True
    assert ticket["company"]["is_vip"] is True and "trello_token" not in ticket["company"]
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
    kwargs = {
        "name": "R", "description": None, "enabled": True, "conditions": {"all": []}, "send_percentage": 5,
        "delay_minutes": 30,
    }
    assert await csat_repo.create_rule_set(**kwargs) == 4
    await csat_repo.update_rule_set(4, **kwargs)
    await csat_repo.delete_rule_set(4)
    await csat_repo.reorder_rule_sets([4, 2])
    await csat_repo.get_rule_set(4)
    await csat_repo.list_ticket_categories()
    await csat_repo.mark_not_selected(4, "reason")
    await csat_repo.release_scheduled(4)
    await csat_repo.claim_ticket(ticket_id=1, company_id=2, technician_user_id=3, status="scheduled")
    for sql, params in calls:
        assert sql.count("%s") == len(params)
    insert = next(params for sql, params in calls if sql.startswith("INSERT INTO csat_rule_sets"))
    assert insert[3] == 3  # appended after the last position
    assert json.loads(insert[4]) == {"all": []}
    assert insert[6] == 30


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


# ---------------------------------------------------------------------------
# Migration 638: rule sets own the share and the wait
# ---------------------------------------------------------------------------

DELAY_MIGRATION = Path("migrations/638_csat_rule_set_delay.sql")


def _csat_db(*, enabled: int, rules: list[tuple[str, int | None]]) -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE companies (id INTEGER PRIMARY KEY)")
    connection.execute("CREATE TABLE tickets (id INTEGER PRIMARY KEY)")
    connection.execute(
        "CREATE TABLE message_templates (id INTEGER PRIMARY KEY, slug TEXT UNIQUE, name TEXT, "
        "description TEXT, content_type TEXT, content TEXT)"
    )

    def run(path: Path) -> None:
        adapted = db._adapt_sql_for_sqlite(path.read_text(encoding="utf-8"))
        for statement in db._split_sql_statements(adapted):
            connection.execute(statement.replace("INSERT IGNORE INTO", "INSERT OR IGNORE INTO"))

    run(Path("migrations/578_ticket_csat_surveys.sql"))
    run(MIGRATION)
    connection.execute("UPDATE csat_settings SET enabled = ?, delay_minutes = 120, send_percentage = 40", (enabled,))
    for name, percentage in rules:
        connection.execute(
            "INSERT INTO csat_rule_sets (name, conditions, send_percentage) VALUES (?, '{}', ?)", (name, percentage)
        )
    run(DELAY_MIGRATION)
    return connection


def test_delay_migration_header():
    sql = DELAY_MIGRATION.read_text(encoding="utf-8")
    assert sql.startswith("-- phase: expand")
    assert "ADD COLUMN IF NOT EXISTS delay_minutes" in sql
    assert "ADD COLUMN IF NOT EXISTS send_after" in sql


def test_delay_migration_moves_the_global_share_and_wait_onto_rule_sets():
    connection = _csat_db(enabled=1, rules=[("Printers", None), ("SLA", 100)])
    rows = connection.execute("SELECT name, send_percentage, delay_minutes FROM csat_rule_sets ORDER BY id").fetchall()
    assert rows == [("Printers", 40, 120), ("SLA", 100, 120)]


def test_delay_migration_keeps_surveying_every_ticket_where_there_were_no_rules():
    connection = _csat_db(enabled=1, rules=[])
    assert connection.execute(
        "SELECT name, enabled, conditions, send_percentage, delay_minutes FROM csat_rule_sets"
    ).fetchall() == [("All resolved tickets", 1, "{}", 40, 120)]
    connection.execute("INSERT INTO tickets (id) VALUES (1)")
    connection.execute(
        "INSERT INTO ticket_csat_surveys (ticket_id, status, send_after, resolved_at) "
        "VALUES (1, 'scheduled', '2026-12-01 10:00:00', '2026-12-01 09:00:00')"
    )


def test_delay_migration_adds_no_rule_set_while_surveys_are_off():
    connection = _csat_db(enabled=0, rules=[])
    assert connection.execute("SELECT COUNT(*) FROM csat_rule_sets").fetchone() == (0,)
