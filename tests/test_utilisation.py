"""Technician utilisation and profitability report."""
from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.core.database import db
from app.features.utilisation import PACK
from app.repositories import utilisation as repo
from app.services import utilisation

ROOT = Path(__file__).resolve().parents[1]
MONTH = date(2026, 11, 1)  # 21 weekdays
TECHS = [{"id": 1, "first_name": "Ann", "last_name": "Lee"}, {"id": 2, "email": "bob@example.com"}]


def test_routes_registered():
    paths = {route.path for router in PACK.routers for route in router.routes}
    assert {"/admin/utilisation", "/admin/utilisation.csv", "/api/utilisation"} <= paths


def test_helpers():
    assert utilisation.weekdays(MONTH, date(2026, 12, 1)) == 21
    assert utilisation.parse_month("2026-10", date(2026, 11, 30)) == date(2026, 10, 1)
    assert utilisation.parse_month("2030-01", date(2026, 11, 30)) == MONTH
    assert utilisation.parse_month("junk", date(2026, 11, 30)) == MONTH
    assert utilisation.parse_number("7.5", 8, 1, 24) == 7.5
    assert utilisation.parse_number("nan", 8, 1, 24) == 8 and utilisation.parse_number("99", 8, 1, 24) == 24


def test_monthly_fee_share():
    base = {"fee_amount": 1200, "start_date": date(2026, 1, 1), "end_date": None, "agreement_type": "hours"}
    assert utilisation.monthly_fee({**base, "period": "monthly"}, MONTH) == 1200
    assert utilisation.monthly_fee({**base, "period": "quarterly"}, MONTH) == 400
    assert utilisation.monthly_fee({**base, "period": "annual"}, MONTH) == 100
    assert utilisation.monthly_fee({**base, "is_cancelled": True}, MONTH) == 0
    assert utilisation.monthly_fee({**base, "start_date": date(2026, 12, 5)}, MONTH) == 0
    assert utilisation.monthly_fee({**base, "end_date": date(2026, 10, 31)}, MONTH) == 0
    block = {**base, "agreement_type": "block", "start_date": date(2026, 9, 1), "end_date": date(2027, 2, 28)}
    assert utilisation.monthly_fee(block, MONTH) == 200  # six months
    assert utilisation.monthly_fee({**block, "end_date": None}, MONTH) == 0
    assert utilisation.monthly_fee({**block, "end_date": None, "start_date": date(2026, 11, 20)}, MONTH) == 1200


def _entries():
    return [
        {"author_id": 1, "minutes_spent": 60 * 100, "is_billable": 1, "company_id": 5, "company_name": "Contoso",
         "labour_rate": 150},
        {"author_id": 1, "minutes_spent": 60 * 20, "is_billable": 0, "company_id": 5, "company_name": "Contoso"},
        {"author_id": 2, "minutes_spent": 60 * 30, "is_billable": 0, "company_id": 6, "company_name": "Fabrikam"},
        {"author_id": 99, "minutes_spent": 30, "is_billable": 1, "company_id": None},
    ]


def test_report_per_technician_and_company():
    agreements = [{"company_id": 6, "company_name": "Fabrikam", "name": "Managed", "fee_amount": 3000,
                   "start_date": date(2026, 1, 1), "end_date": None, "agreement_type": "unlimited",
                   "period": "monthly"},
                  {"company_id": 7, "company_name": "Idle Co", "name": "Retainer", "fee_amount": 500,
                   "start_date": date(2026, 1, 1), "end_date": None, "agreement_type": "hours", "period": "monthly"}]
    data = utilisation.report(MONTH, _entries(), agreements, TECHS, hours_per_day=8, cost_per_hour=60,
                              today=date(2026, 12, 15))
    assert data["capacity_hours"] == 168 and not data["in_progress"]
    ann, bob, other = data["technicians"]
    assert ann["name"] == "Ann Lee" and ann["logged_hours"] == 120 and ann["billable_hours"] == 100
    assert ann["billable_utilisation"] == 59.5 and ann["variant"] == "warning"
    assert bob["name"] == "bob@example.com" and bob["billable_utilisation"] == 0.0 and bob["variant"] == "danger"
    assert other["name"] == "User 99" and not other["is_technician"]
    by_name = {row["name"]: row for row in data["companies"]}
    contoso, fabrikam, idle = by_name["Contoso"], by_name["Fabrikam"], by_name["Idle Co"]
    assert contoso["revenue"] == 15000 and contoso["hours"] == 120 and contoso["margin"] == 15000 - 7200
    assert fabrikam["fees"] == 3000 and fabrikam["effective_rate"] == 100 and fabrikam["margin"] == 1200
    assert idle["hours"] == 0 and idle["effective_rate"] is None and idle["margin"] == 500
    assert data["companies"][0]["name"] == "Idle Co"  # least margin first
    assert data["totals"]["unprofitable"] == 0 and data["totals"]["revenue"] == 18500
    no_cost = utilisation.report(MONTH, _entries(), agreements, TECHS, today=date(2026, 12, 15))
    assert no_cost["companies"][0]["margin"] is None and no_cost["companies"][0]["name"] == "Fabrikam"
    running = utilisation.report(MONTH, [], [], TECHS, today=date(2026, 11, 4))
    assert running["in_progress"] and running["capacity_hours"] == 24  # Mon 2 to Wed 4 November


def test_csv_neutralises_formulas():
    data = utilisation.report(MONTH, _entries(), [], [{"id": 1, "first_name": "=HYPERLINK(\"x\")"}],
                              today=date(2026, 12, 15))
    text = utilisation.csv_text(data)
    assert text.splitlines()[0].startswith("Section,Name")
    assert "'=HYPERLINK" in text


def test_template_renders():
    from tests.test_rmm_scripts import _environment

    env = _environment()
    env.globals["static_url"] = lambda path: path
    data = utilisation.report(MONTH, _entries(), [], TECHS, cost_per_hour=60, today=date(2026, 12, 15))
    data["companies"][0]["name"] = "<b>Evil</b>"
    html = env.get_template("utilisation/index.html").render(report=data)
    assert "Ann Lee" in html and "&lt;b&gt;Evil&lt;/b&gt;" in html and "Companies losing money" in html
    assert "[Download CSV]" in html and "15,000.00" in html
    empty = env.get_template("utilisation/index.html").render(
        report=utilisation.report(MONTH, [], [], [], today=date(2026, 12, 15)))
    assert "No technicians or time logged" in empty and "No time or agreement fees" in empty


@pytest.mark.asyncio
async def test_query_binds_values(monkeypatch):
    fetch = AsyncMock(return_value=[])
    monkeypatch.setattr(db, "fetch_all", fetch)
    await repo.time_entries(datetime(2026, 11, 1), datetime(2026, 12, 1))
    sql, params = fetch.await_args.args
    assert sql.count("%s") == len(params) == 2
