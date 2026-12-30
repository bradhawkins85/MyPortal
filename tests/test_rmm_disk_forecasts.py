"""Disk space forecasts: readings, history from device stats, the page, checks and findings."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from app.core.database import Database
from app.core.stats_database import StatsDatabase
from app.features.rmm import PACK, disk_space_routes
from app.repositories import rmm_checks as checks_repo
from app.repositories import rmm_disk_forecasts as repo
from app.repositories import rmm_stats as stats_repo
from app.services import rmm_automation, rmm_checks, rmm_disk_forecasts as service, rmm_findings
from tests.test_rmm_scripts import _enrol, anyio_backend, sqlite_db  # noqa: F401 - fixtures

ROOT = Path(__file__).resolve().parents[1]
GB = 1024 ** 3
NOW = datetime(2026, 12, 30, 9)
TODAY = NOW.date()


def disk(name, free_gb, total_gb=500):
    return {"name": name, "size_bytes": total_gb * GB, "free_bytes": round(free_gb * GB)}


@pytest.fixture
async def portal(sqlite_db, monkeypatch):
    for name in ("478_rmm_checks.sql", "692_rmm_disk_forecasts.sql"):
        sql = Database()._adapt_sql_for_sqlite((ROOT / "migrations" / name).read_text())
        await sqlite_db.conn.executescript(sql)
    monkeypatch.setattr(repo, "db", sqlite_db)
    stats = StatsDatabase(sqlite_path=":memory:")
    for module in (repo, service, stats_repo):
        monkeypatch.setattr(module, "stats_db", stats)
    monkeypatch.setattr(service, "_utcnow", lambda: NOW)
    monkeypatch.setattr(rmm_checks, "_utcnow", lambda: NOW)
    monkeypatch.setattr(service, "_filled_on", None)
    _result, agent = await _enrol(sqlite_db)
    yield SimpleNamespace(db=sqlite_db, stats=stats, agent=agent, agent_id=int(agent["id"]))
    await stats.disconnect()


async def fill(portal, drives, days=10):
    """Send a snapshot a day, ending today; ``drives`` maps a name to free GB by day."""
    for day in range(days):
        await service.record_snapshot(
            portal.agent_id, [disk(name, free(day)) for name, free in drives.items()],
            NOW - timedelta(days=days - 1 - day))


async def add_stats(portal, drive, free, days, total_gb=500):
    midnight = datetime(TODAY.year, TODAY.month, TODAY.day)
    rows = []
    for back in range(days, 0, -1):
        free_bytes = free(days - back) * GB
        for metric, value in (("disk_free_bytes", free_bytes), ("disk_free_percent", 100 * free_bytes / (total_gb * GB))):
            rows += [{"company_id": 1, "asset_id": 10, "agent_id": portal.agent_id, "metric": metric, "instance": drive,
                      "value": round(value, 3), "sampled_at": midnight - timedelta(days=back) + timedelta(hours=hour)}
                     for hour in (6, 18)]
    placeholders = "(company_id, asset_id, agent_id, metric, instance, value, sampled_at) VALUES (%s, %s, %s, %s, %s, %s, %s)"
    await portal.stats.ensure_connected()
    await portal.stats.execute_many("INSERT INTO rmm_device_stats " + placeholders, [tuple(row.values()) for row in rows])


@pytest.mark.anyio
async def test_snapshots_become_forecasts(portal):
    await fill(portal, {"C:\\": lambda day: 100 - 5 * day, "D:": lambda day: 400, "/Data": lambda day: 90 - day * 5,
                        "/data": lambda day: 300})
    rows = {row["drive"]: row for row in await repo.list_for_agent(portal.agent_id)}
    assert {drive: row["status"] for drive, row in rows.items()} == {
        "C:": "filling", "D:": "steady", "/Data": "filling", "/data": "steady"}
    assert str(rows["C:"]["full_on"])[:10] == "2027-01-10" and rows["C:"]["daily_loss_bytes"] == 5 * GB

    # A second snapshot today replaces today's reading, and a drive that has gone loses its forecast.
    await service.record_snapshot(portal.agent_id, [disk("C:", 50)], NOW)
    assert [row["drive"] for row in await repo.list_for_agent(portal.agent_id)] == ["C:"]
    days = await repo.list_days(portal.agent_id, TODAY)
    assert [(row["drive"], row["free_bytes"]) for row in days if row["drive"] == "C:"] == [("C:", 50 * GB)]


@pytest.mark.anyio
async def test_a_snapshot_without_disks_keeps_the_forecasts(portal):
    await fill(portal, {"C:": lambda day: 100 - 5 * day})
    await service.record_snapshot(portal.agent_id, [], NOW)
    await service.record_snapshot(portal.agent_id, [disk("E:", 0, total_gb=0), disk("x" * 200, 5), disk("", 5)], NOW)
    assert [row["drive"] for row in await repo.list_for_agent(portal.agent_id)] == ["C:"]


@pytest.mark.anyio
async def test_history_is_filled_in_from_device_stats(portal):
    await add_stats(portal, "C:", lambda day: 100 - 4 * day, days=15)
    await add_stats(portal, "Z:", lambda day: 100 - 4 * day, days=15)  # no longer on the device
    await service.record_snapshot(portal.agent_id, [disk("C:", 40)], NOW)
    assert (await repo.list_for_agent(portal.agent_id))[0]["status"] == "learning"

    assert await service.fill_from_stats() == 15
    [row] = await repo.list_for_agent(portal.agent_id)
    assert (row["drive"], row["status"], row["readings"]) == ("C:", "filling", 16)
    assert row["daily_loss_bytes"] == 4 * GB and row["free_bytes"] == 40 * GB  # today's snapshot is kept
    totals = {day["total_bytes"] for day in await repo.list_days(portal.agent_id, TODAY - timedelta(days=30))}
    assert totals == {500 * GB}
    assert await service.fill_from_stats() == 0


def test_drive_size_from_a_rounded_percentage():
    def days(free, percent, known):
        rows = [{"instance": "C:", "metric": "disk_free_bytes", "day": "2026-12-29", "value": free},
                {"instance": "C:", "metric": "disk_free_percent", "day": "2026-12-29", "value": percent}]
        return list(service._days_from_stats(rows, known).values())

    assert days(50 * GB, 10.004, {"C:": 500 * GB}) == [(500 * GB, 50 * GB)]
    assert days(50 * GB, 20, {"C:": 500 * GB}) == [(250 * GB, 50 * GB)]  # it was a smaller drive then
    assert days(1000, 0.0, {"C:": 500 * GB}) == [(500 * GB, 1000)]
    assert days(1000, 0.0, {}) == []


@pytest.mark.anyio
async def test_daily_job_runs_once_a_day_and_prunes(portal, monkeypatch):
    calls = []

    async def acquire(name, seconds):
        calls.append(name)
        return len(calls) > 1

    monkeypatch.setattr(service.singleton_jobs, "acquire", acquire)
    await repo.add_day(portal.agent_id, "C:", TODAY - timedelta(days=61), 500 * GB, 5 * GB)
    await repo.add_day(portal.agent_id, "C:", TODAY - timedelta(days=60), 500 * GB, 5 * GB)
    for _ in range(3):
        await service.tick()
        while service._running:
            await next(iter(service._running))
    assert len(calls) == 2  # another instance held it first, then it ran, then it was done for the day
    assert len(await repo.list_days(portal.agent_id, TODAY - timedelta(days=99))) == 1
    assert service.tick in rmm_automation._TICK_JOBS


@pytest.mark.anyio
async def test_company_report_is_scoped_and_soonest_first(portal):
    await fill(portal, {"C:": lambda day: 400, "D:": lambda day: 100 - 5 * day, "E:": lambda day: 200 - 5 * day})
    report = await service.company_report(1)
    assert [(item["drive"], item["label"]) for item in report["drives"]] == [
        ("D:", "In about 11 days"), ("E:", "In about 31 days"), ("C:", "Not filling up")]
    assert (report["soon"], report["filling"], report["learning"]) == (1, 2, 0)
    first = report["drives"][0]
    assert (first["variant"], first["full_on_label"], first["daily_loss_label"]) == ("danger", "10 Jan 2027", "5 GB a day")
    assert (await service.company_report(2))["drives"] == []


@pytest.mark.anyio
async def test_unread_drives_lose_their_date(portal, monkeypatch):
    await fill(portal, {"C:": lambda day: 100 - 5 * day})
    monkeypatch.setattr(service, "_utcnow", lambda: NOW + timedelta(days=8))
    [item] = (await service.company_report(1))["drives"]
    assert (item["status"], item["label"], item["days_left"], item["daily_loss_label"]) == (
        "stale", "No recent reading", None, None)
    assert await service.filling_soon() == []


# --------------------------------------------------------------------------- #
# Checks
# --------------------------------------------------------------------------- #


FORM = {"name": "Filling up", "check_type": "disk", "disk_drive": "*", "disk_metric": "days_left",
        "disk_operator": "above", "disk_threshold": "14"}


def forecast_check(target="*", days=14):
    return {"check_type": "disk", "target": target, "duration_minutes": 0,
            "settings": {"metric": "days_left", "operator": "below", "threshold": days}}


@pytest.mark.anyio
async def test_check_compares_the_forecast(portal):
    await fill(portal, {"C:": lambda day: 100 - 5 * day, "D:": lambda day: 200 - 5 * day, "E:": lambda day: 400})
    report = {"disk_forecasts": await repo.list_for_agent(portal.agent_id)}
    assert rmm_checks.evaluate(forecast_check(), report) == (
        True, "C: fills up in about 11 days, losing 5 GB a day (55 GB free)")
    assert rmm_checks.evaluate(forecast_check(days=5), report) == (
        False, "Soonest: C: fills up in about 11 days, losing 5 GB a day (55 GB free)")
    failing, text = rmm_checks.evaluate(forecast_check(days=60), report)
    assert failing and text.index("C: ") < text.index("D: ") and "E:" not in text
    assert rmm_checks.evaluate(forecast_check("e:"), report) == (False, "E: is not filling up within 90 days")
    assert rmm_checks.evaluate(forecast_check("Q:"), report) is None
    assert rmm_checks.evaluate(forecast_check(), {"disks": [{"name": "C:", "total_bytes": 1}]}) is None


@pytest.mark.anyio
async def test_agent_report_uses_the_stored_forecast(portal, monkeypatch):
    await fill(portal, {"C:": lambda day: 100 - 5 * day})
    recorded = []

    async def checks_for_agent(agent, **_kwargs):
        return [{"id": 1, **forecast_check()}]

    async def record_result(check, agent, failing, text, **_kwargs):
        recorded.append((failing, text))
        return {"status": "failing" if failing else "ok"}

    async def no_states(agent_id):
        return {}

    monkeypatch.setattr(rmm_checks, "checks_for_agent", checks_for_agent)
    monkeypatch.setattr(rmm_checks, "record_result", record_result)
    monkeypatch.setattr(checks_repo, "list_states_for_agent", no_states)
    monkeypatch.setattr(rmm_checks, "stats_db", portal.stats)
    result = await rmm_checks.ingest_report(portal.agent, {"disks": []})
    assert result["failing"] == 1 and recorded[0][1].startswith("C: fills up in about 11 days")


def test_check_settings_words_and_replacement():
    assert rmm_checks.describe(forecast_check()) == "Any drive fills up within 14 days"
    assert rmm_checks.describe(forecast_check("C:", 1)) == "C: fills up within 1 day"
    limit = {"check_type": "disk", "target": "C:", "settings": {"metric": "free_percent"}}
    assert rmm_checks.override_key(forecast_check("C:")) != rmm_checks.override_key(limit)


def test_new_check_starts_with_the_forecast_unit():
    from app.features.rmm import check_routes

    blank = check_routes._blank_check(None, "disk", "days_left")
    assert (blank["disk_metric"], blank["disk_threshold"]) == ("days_left", "14")
    assert check_routes._blank_check(None, "disk", "nonsense")["disk_metric"] == "free_percent"
    assert check_routes._blank_check(None, "ping", "days_left")["disk_metric"] == "free_percent"


# --------------------------------------------------------------------------- #
# Findings
# --------------------------------------------------------------------------- #


@pytest.mark.anyio
async def test_findings_name_drives_filling_soon(portal):
    await fill(portal, {"C:": lambda day: 100 - 5 * day, "D:": lambda day: 200 - 5 * day})
    devices = rmm_findings.Devices([{"agent_id": portal.agent_id, "company_id": 1, "asset_id": 10, "hostname": "SRV-01",
                                     "company_name": "Example"}])
    filling = await service.filling_soon()
    [finding] = rmm_findings.health_findings({"filling_disks": filling}, [], devices)
    assert finding["title"] == "1 device will run out of disk space within 14 days"
    assert len(finding["evidence"]) == 1 and "C: fills up in about 11 days" in finding["evidence"][0]
    assert rmm_findings.health_findings({"filling_disks": [{**filling[0], "agent_id": 999}]}, [], devices) == []


# --------------------------------------------------------------------------- #
# Page and API
# --------------------------------------------------------------------------- #


@pytest.fixture
def pages(portal, monkeypatch):
    """The real page and permission rules, with the signed-in user faked."""
    import app.main as main

    state = {"can_run": True, "company": 1, "redirect": None}

    async def context(request, *, api=False, **_kwargs):
        state["api"] = api
        return {"id": 7}, {"id": state["company"], "name": "Example"}, state["company"], state["can_run"]

    async def base_context(request, user, *, extra=None):
        values = await main._build_public_context(request, extra=extra)
        values.update(current_user=user, user=user, is_super_admin=False, csrf_token="token",
                      menu_access={"menu.rmm_scripts": "read"}, current_path=request.url.path)
        return values

    monkeypatch.setattr(disk_space_routes, "_context", context)
    monkeypatch.setattr(main, "_build_base_context", base_context)
    return state


def _request(path):
    return Request({"type": "http", "method": "GET", "path": path, "headers": [], "query_string": b"",
                    "client": ("127.0.0.1", 1), "server": ("test", 80), "scheme": "http"})


@pytest.mark.anyio
async def test_page_lists_drives_and_links(portal, pages):
    await fill(portal, {"C:": lambda day: 100 - 5 * day, "/srv/<b>": lambda day: 300})
    html = (await disk_space_routes.disk_space_page(_request("/rmm/disk-space"))).body.decode()
    assert "In about 11 days" in html and "10 Jan 2027" in html and "5 GB a day" in html
    assert 'href="/assets/10#hardware"' in html and "/srv/&lt;b&gt;" in html
    assert 'href="/rmm/checks?new=1&amp;type=disk&amp;metric=days_left#rmm-check-form"' in html
    pages["can_run"] = False
    assert "+ Add an alert" not in (await disk_space_routes.disk_space_page(_request("/rmm/disk-space"))).body.decode()
    pages["company"] = 2
    assert "No drives yet." in (await disk_space_routes.disk_space_page(_request("/rmm/disk-space"))).body.decode()


@pytest.mark.anyio
async def test_api_returns_plain_values(portal, pages):
    await fill(portal, {"C:": lambda day: 100 - 5 * day})
    report = (await disk_space_routes.disk_space_api(_request("/api/rmm/disk-space"))).model_dump(mode="json")
    [drive] = report["drives"]
    assert pages["api"] is True
    assert (drive["drive"], drive["status"], drive["days_left"], drive["full_on"], drive["asset_id"]) == (
        "C:", "filling", 11, "2027-01-10", 10)


def test_pack_registers_the_page():
    paths = {route.path for router in PACK.routers for route in router.routes}
    assert {"/rmm/disk-space", "/api/rmm/disk-space"} <= paths
