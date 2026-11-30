"""Top-ups for prepaid blocks and the customer's Prepaid hours page."""
from __future__ import annotations

import sqlite3
from datetime import date, datetime
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from starlette.datastructures import ImmutableMultiDict

from app.core.database import db
from app.features.agreements import PACK
from app.repositories import service_agreements as repo
from app.services import service_agreements as agreements
from app.services import utilisation
from tests.test_service_agreements import _agreement, _entry

ROOT = Path(__file__).resolve().parents[1]
TODAY = date(2026, 11, 26)


def test_routes_registered():
    paths = {route.path for router in PACK.routers for route in router.routes}
    assert {"/admin/agreements/{agreement_id:int}/top-ups",
            "/admin/agreements/{agreement_id:int}/top-ups/{topup_id:int}/delete",
            "/api/agreements/{agreement_id}/top-ups", "/prepaid-hours"} <= paths


def test_topups_join_the_block_allowance_and_fee():
    block = _agreement(agreement_type="block", hours_allowance=10.0, fee_amount=1000.0, topup_hours=5.0,
                       topup_fee=450.0)
    assert agreements._allowance_minutes(block) == 900
    assert agreements.total_fee(block) == 1450
    hours = _agreement(topup_hours=5.0, topup_fee=450.0)  # only blocks take top-ups
    assert agreements._allowance_minutes(hours) == 600 and agreements.total_fee(hours) == 1000
    assert agreements.total_fee(_agreement(agreement_type="block", fee_amount=None)) is None
    usage = agreements.assign_entries([block], [_entry(1, 720, datetime(2026, 11, 2)), _entry(2, 240, datetime(2026, 11, 3))])
    item = next(iter(usage.values()))
    assert item.covered_minutes == 900 and item.overage_minutes == 60
    summary = agreements.summary(block, item, today=TODAY)
    assert summary["effective_rate"] == round(1450 / 15, 2)
    assert utilisation.monthly_fee({**block, "end_date": None, "start_date": date(2026, 11, 1)},
                                   date(2026, 11, 1)) == 1450


def test_parse_topup():
    assert agreements.parse_topup(ImmutableMultiDict([("hours", "10"), ("fee_amount", "900"), ("note", " INV-1 ")])) == {
        "hours": 10.0, "fee_amount": 900.0, "note": "INV-1"}
    assert agreements.parse_topup({"hours": "2.5"})["fee_amount"] is None
    for form, field in (({"hours": "0"}, "topup_hours"), ({"hours": "x"}, "topup_hours"),
                        ({"hours": "1", "fee_amount": "-5"}, "topup_fee"), ({"hours": "1", "fee_amount": "abc"}, "topup_fee")):
        with pytest.raises(agreements.AgreementError) as excinfo:
            agreements.parse_topup(form)
        assert field in excinfo.value.errors


@pytest.mark.asyncio
async def test_customer_blocks_hide_rates(monkeypatch):
    block = _agreement(agreement_type="block", hours_allowance=10.0, topup_hours=5.0, name="Support block")
    monkeypatch.setattr(repo, "list_agreements", AsyncMock(return_value=[block, _agreement(id=2, start_date=date(2025, 1, 1), end_date=date(2025, 12, 31))]))
    monkeypatch.setattr(repo, "list_time_entries", AsyncMock(return_value=[
        {**_entry(1, 780, datetime(2026, 11, 2)), "ticket_number": "1001", "subject": "Printer",
         "labour_type_name": "Remote"}]))
    monkeypatch.setattr(repo, "list_topups", AsyncMock(return_value=[{"hours": 5.0, "created_at": datetime(2026, 10, 1)}]))
    blocks = await agreements.customer_blocks(5, today=TODAY)
    assert len(blocks) == 1
    block_view = blocks[0]
    assert block_view["purchased_text"] == agreements.hours_text(900) and block_view["used_text"] == agreements.hours_text(780)
    assert "near_limit" in block_view["flags"] and block_view["entries"][0]["ticket_number"] == "1001"
    assert "labour_rate" not in block_view["entries"][0] and "value" not in block_view


def test_templates_render():
    from tests.test_rmm_scripts import _environment

    env = _environment()
    env.globals["static_url"] = lambda path: path
    block = {"id": 1, "name": "<b>Block</b>", "status": "expiring", "start_date": date(2026, 1, 1),
             "end_date": date(2026, 12, 1), "purchased_text": "15h", "used_text": "15h", "remaining_text": "0h",
             "overage_text": "1h", "has_overage": True, "percent": 107, "meter": 100, "flags": ["exhausted", "overage"],
             "alert_percent": 80, "topups": [{"hours": 5.0, "created_at": datetime(2026, 10, 1)}],
             "entries": [{"ticket_id": 9, "ticket_number": "1001", "subject": "Printer", "created_at": datetime(2026, 11, 2),
                          "labour_type": None, "hours_text": "1h"}]}
    html = env.get_template("agreements/prepaid_hours.html").render(company={"name": "Acme"}, blocks=[block])
    assert "&lt;b&gt;Block&lt;/b&gt;" in html and "used up" in html and "Beyond the block" in html
    assert "+5 h" in html and 'href="/tickets/9"' in html and "Ends soon" in html
    empty = env.get_template("agreements/prepaid_hours.html").render(company={"name": "Acme"}, blocks=[])
    assert "Acme has no prepaid hours" in empty
    source = (ROOT / "app/templates/admin/agreement_detail.html").read_text()
    assert 'action="/admin/agreements/{{ a.id }}/top-ups"' in source
    assert source.count('{% include "partials/csrf.html" %}') >= 2


def test_migrations_and_select_run_on_sqlite():
    connection = sqlite3.connect(":memory:")
    for table in ("companies", "users", "ticket_labour_types", "tickets"):
        connection.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, name TEXT, email TEXT)")
    for name in ("581_service_agreements.sql", "596_service_agreement_topups.sql"):
        for statement in db._split_sql_statements(db._adapt_sql_for_sqlite((ROOT / "migrations" / name).read_text())):
            connection.execute(statement)
    connection.execute("INSERT INTO service_agreements (id, company_id, name, agreement_type, hours_allowance, start_date) "
                       "VALUES (1, 5, 'B', 'block', 10, '2026-01-01')")
    connection.execute("INSERT INTO service_agreement_topups (agreement_id, hours, fee_amount) VALUES (1, 5, 450), (1, 2.5, NULL)")
    row = connection.execute(repo._SELECT.replace("%s", "?") + " WHERE a.id = 1").fetchone()
    columns = [item[0] for item in connection.execute(repo._SELECT + " WHERE a.id = 1").description]
    record = dict(zip(columns, row))
    assert record["topup_hours"] == 7.5 and record["topup_fee"] == 450


@pytest.mark.asyncio
async def test_topup_queries_bind_values(monkeypatch):
    calls = []

    def record(sql, params=None):
        calls.append((sql, params or ()))

    monkeypatch.setattr(db, "fetch_all", AsyncMock(side_effect=lambda sql, params=None: record(sql, params) or []))
    monkeypatch.setattr(db, "fetch_one", AsyncMock(side_effect=lambda sql, params=None: record(sql, params)))
    monkeypatch.setattr(db, "execute", AsyncMock(side_effect=lambda sql, params=None: record(sql, params)))
    monkeypatch.setattr(db, "execute_returning_lastrowid",
                        AsyncMock(side_effect=lambda sql, params=None: record(sql, params) or 1))
    await repo.list_topups(1)
    await repo.add_topup(1, hours=5, fee_amount=None, note=None, user_id=1)
    await repo.get_topup(1)
    await repo.delete_topup(1)
    for sql, params in calls:
        assert sql.count("%s") == len(params), sql
