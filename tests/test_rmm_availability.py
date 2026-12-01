"""RMM availability sampling and the monthly uptime report."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.core.database import Database, db
from app.features.rmm import PACK
from app.repositories import rmm_availability as repo
from app.repositories import rmm_checks as checks_repo
from app.services import rmm_automation
from app.services import rmm_availability as availability
from tests.test_rmm_scripts import _enrol, anyio_backend, sqlite_db  # noqa: F401 - fixtures

ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "migrations" / "593_rmm_availability.sql"
NOW = datetime(2026, 11, 30, 12, 7)


def test_pack_registers_routes_and_tick():
    paths = {route.path for router in PACK.routers for route in router.routes}
    assert {"/rmm/availability", "/rmm/availability/report.pdf", "/api/rmm/availability"} <= paths
    assert availability.tick in rmm_automation._TICK_JOBS


def test_months_and_formatting():
    assert availability.parse_month("2026-10", NOW) == date(2026, 10, 1)
    assert availability.parse_month("2027-01", NOW) == date(2026, 11, 1)  # never the future
    assert availability.parse_month("bad", NOW) == date(2026, 11, 1)
    assert availability.parse_month("2026-13", NOW) == date(2026, 11, 1)
    assert availability.next_month(date(2026, 12, 1)) == date(2027, 1, 1)
    assert availability.previous_month(date(2026, 1, 1)) == date(2025, 12, 1)
    assert availability.slot_for(NOW) == datetime(2026, 11, 30, 12, 5)
    assert availability.percent(99, 100) == 99 and availability.percent(5, 0) is None
    assert availability.format_percent(99.999) == "100%"
    assert availability.format_percent(99.5) == "99.50%" and availability.format_percent(80.04) == "80.0%"
    assert availability.format_minutes(45) == "45 min"
    assert availability.format_minutes(60 * 26 + 5) == "1 d 2 h 5 min"
    assert [availability.variant(v) for v in (None, 99.5, 97, 50)] == ["neutral", "success", "warning", "danger"]
    assert availability.is_online({"last_seen_utc": NOW - timedelta(minutes=4)}, NOW)
    assert not availability.is_online({"last_seen_utc": NOW - timedelta(minutes=6)}, NOW)
    assert not availability.is_online({"last_seen_utc": None}, NOW)


@pytest.fixture
async def availability_db(sqlite_db, monkeypatch):
    sql = Database()._adapt_sql_for_sqlite(MIGRATION.read_text())
    await sqlite_db.conn.executescript(sql)
    monkeypatch.setattr(repo, "db", sqlite_db)
    yield sqlite_db


@pytest.mark.anyio
async def test_sampling_counts_each_slot_once(availability_db, monkeypatch):
    agents = [{"id": 1, "company_id": 1, "asset_id": 10, "last_seen_utc": NOW - timedelta(minutes=1)},
              {"id": 2, "company_id": 1, "asset_id": 11, "last_seen_utc": NOW - timedelta(hours=2)},
              {"id": 3, "company_id": None, "asset_id": None, "last_seen_utc": NOW}]
    monkeypatch.setattr(checks_repo, "list_active_agents", AsyncMock(return_value=agents))
    for table, sql in (("rmm_agents", "CREATE TABLE IF NOT EXISTS rmm_agents (id INTEGER PRIMARY KEY)"),):
        await availability_db.conn.execute(sql)
    assert await availability.sample(NOW) == 2
    assert await availability.sample(NOW + timedelta(minutes=2)) == 0  # same slot
    assert await availability.sample(NOW + timedelta(minutes=5)) == 2
    rows = await availability_db.fetch_all(
        "SELECT agent_id, observed_minutes, online_minutes FROM rmm_agent_availability ORDER BY agent_id")
    assert [(r["agent_id"], r["observed_minutes"], r["online_minutes"]) for r in rows] == [(1, 10, 5), (2, 10, 0)]  # last seen 6 minutes before the second slot
    # An earlier slot (clock skew between instances) is never counted again.
    assert await availability.sample(NOW - timedelta(minutes=10)) == 0


@pytest.mark.anyio
async def test_report_combines_devices_days_and_patching(monkeypatch):
    monkeypatch.setattr(repo, "device_totals", AsyncMock(return_value=[
        {"agent_id": 1, "asset_id": 10, "asset_name": "PC-01", "observed_minutes": 1000, "online_minutes": 1000,
         "agent_status": "active"},
        {"agent_id": 2, "asset_id": 11, "asset_name": "SRV-01", "observed_minutes": 1000, "online_minutes": 900,
         "agent_status": "active"},
        {"agent_id": 3, "asset_id": None, "hostname": "old", "observed_minutes": 0, "online_minutes": 0,
         "agent_status": "retired"},
    ]))
    monkeypatch.setattr(repo, "daily_totals", AsyncMock(return_value=[
        {"day": "2026-11-01", "observed_minutes": 100, "online_minutes": 100},
        {"day": date(2026, 11, 2), "observed_minutes": 100, "online_minutes": 50},
    ]))
    monkeypatch.setattr(repo, "update_scans", AsyncMock(return_value=[
        {"agent_id": 1, "missing_count": 0, "reboot_pending": 0, "received_at": NOW - timedelta(days=1)},
        {"agent_id": 2, "missing_count": 3, "reboot_pending": 1, "received_at": NOW - timedelta(days=1)},
        {"agent_id": 4, "missing_count": 0, "reboot_pending": 0, "received_at": NOW - timedelta(days=30)},
    ]))
    monkeypatch.setattr(repo, "failing_checks", AsyncMock(return_value=2))
    report = await availability.report(1, date(2026, 11, 1), NOW)
    assert [item["name"] for item in report["devices"]] == ["SRV-01", "PC-01", "old"]
    assert report["availability_label"] == "95.0%" and report["variant"] == "warning"
    assert report["below_target"] == 1 and report["offline_label"] == "1 h 40 min"
    assert report["devices"][2]["retired"] and report["devices"][2]["availability_label"] == "No data"
    assert len(report["days"]) == 30
    assert report["days"][0]["variant"] == "success" and report["days"][1]["variant"] == "danger"
    assert report["days"][2]["variant"] == "neutral" and not report["days"][29]["future"]
    assert report["patch"] == {"scanned": 3, "compliant": 1, "missing": 1, "stale": 1, "reboot_pending": 1,
                               "percent": pytest.approx(33.333, rel=1e-3), "label": "33.3%", "variant": "danger"}
    assert report["in_progress"] and report["next_month"] is None and report["previous_month"] == "2026-10"
    october = await availability.report(1, date(2026, 10, 1), NOW)
    assert october["next_month"] == "2026-11" and not october["in_progress"] and len(october["days"]) == 31


def _report():
    return {
        "month": date(2026, 11, 1), "month_label": "November 2026", "month_value": "2026-11",
        "previous_month": "2026-10", "next_month": None, "in_progress": True,
        "devices": [{"agent_id": 1, "asset_id": 10, "name": "<b>PC</b>", "retired": False, "availability": 98.0,
                     "availability_label": "98.0%", "variant": "warning", "offline_label": "20 min",
                     "observed_minutes": 1000}],
        "days": [{"day": date(2026, 11, 1), "future": False, "variant": "success", "label": "2026-11-01: 100%"},
                 {"day": date(2026, 11, 30), "future": True, "variant": "neutral", "label": "2026-11-30: No data"}],
        "availability_label": "98.0%", "variant": "warning", "target": 99.0, "below_target": 1,
        "offline_label": "20 min",
        "patch": {"scanned": 2, "compliant": 1, "missing": 1, "stale": 0, "reboot_pending": 0, "percent": 50.0,
                  "label": "50.0%", "variant": "danger"},
        "failing_checks": 0, "generated_at": NOW, "latest_month": "2026-11",
    }


def test_page_and_pdf_templates_render():
    from tests.test_rmm_scripts import _environment

    env = _environment()
    env.globals["static_url"] = lambda path: path
    page = env.get_template("rmm/availability.html").render(company={"name": "Contoso"}, report=_report())
    assert "&lt;b&gt;PC&lt;/b&gt;" in page and "av-strip__day--future" in page
    assert "[Download PDF]" in page and "Contoso" in page and "av-device-link" in page
    assert "Windows patching" not in page and "Patched (Windows)" not in page
    empty = env.get_template("rmm/availability.html").render(
        company=None, report={**_report(), "devices": [], "patch": {**_report()["patch"], "scanned": 0}})
    assert "No availability measured" in empty
    pdf_html = env.get_template("rmm/availability_pdf.html").render(company={"name": "Contoso"}, report=_report())
    assert "Availability report" in pdf_html and "&lt;b&gt;PC&lt;/b&gt;" in pdf_html
    try:
        from weasyprint import HTML  # type: ignore
    except (ImportError, OSError):  # pragma: no cover - native libraries missing
        return
    assert HTML(string=pdf_html).write_pdf()[:4] == b"%PDF"


def test_migration_is_idempotent_ddl():
    sql = MIGRATION.read_text()
    assert sql.startswith("-- phase: expand")
    assert sql.count("CREATE TABLE IF NOT EXISTS") == 2 and "CREATE INDEX IF NOT EXISTS" in sql
    assert "PRIMARY KEY (agent_id, day)" in sql


@pytest.mark.asyncio
async def test_repository_queries_bind_every_value(monkeypatch):
    calls = []

    def record(sql, params=None):
        calls.append((sql, params or ()))

    monkeypatch.setattr(db, "fetch_all", AsyncMock(side_effect=lambda sql, params=None: record(sql, params) or []))
    monkeypatch.setattr(db, "fetch_one", AsyncMock(side_effect=lambda sql, params=None: record(sql, params)))
    monkeypatch.setattr(db, "execute", AsyncMock(side_effect=lambda sql, params=None: record(sql, params)))
    monkeypatch.setattr(db, "execute_rowcount", AsyncMock(side_effect=lambda sql, params=None: record(sql, params) or 0))
    await repo.claim_slot(NOW)
    agents = [{"id": index, "company_id": 1, "asset_id": None} for index in range(1, 1203)]
    await repo.add_minutes(NOW.date(), agents, {1, 2}, 5)
    await repo.device_totals(1, date(2026, 11, 1), date(2026, 12, 1))
    await repo.daily_totals(1, date(2026, 11, 1), date(2026, 12, 1))
    await repo.update_scans(1)
    await repo.failing_checks(1)
    await repo.prune(date(2025, 1, 1))
    for sql, params in calls:
        assert sql.count("%s") == len(params), sql
