"""Backup jobs found by the RMM agent: storing a check, taking over jobs, alerts and hourly checks."""

from __future__ import annotations

import base64
import contextlib
import gzip
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlencode

import pytest
from fastapi import HTTPException
from fastapi.responses import RedirectResponse
from jinja2 import Environment, FileSystemLoader
from starlette.requests import Request

from app.api.routes import backup_jobs as jobs_api
from app.core.database import Database
from app.features.backups import handlers
from app.features.rmm import backup_routes
from app.repositories import backup_jobs as jobs_repo, rmm as rmm_repo, rmm_backups as repo
from app.repositories import companies as companies_repo, tickets as tickets_repo
from app.schemas.backup_jobs import BackupDiscoverySettings, BackupJobReplace, BackupStatusReport
from app.services import backup_jobs, rmm_automation, rmm_backups as service, rmm_scripts
from app.services import tickets as tickets_service
from app.services.rmm_scripts import RunRequestError
from tests.test_rmm_scripts import _enrol, anyio_backend, sqlite_db  # noqa: F401 - fixtures

ROOT = Path(__file__).resolve().parents[1]
# Mirrors migrations 228, 229, 231 and 234, whose MySQL-only syntax SQLite cannot read.
BACKUP_TABLES = """
CREATE TABLE backup_jobs (
  id INTEGER PRIMARY KEY AUTOINCREMENT, company_id INT NOT NULL, name TEXT NOT NULL, description TEXT, token TEXT NOT NULL UNIQUE,
  is_active INT NOT NULL DEFAULT 1, created_by INT, created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
  updated_at DATETIME DEFAULT CURRENT_TIMESTAMP, alert_no_success_days INT, alert_fail_days INT, alert_unknown_days INT,
  pass_protection INT NOT NULL DEFAULT 0);
CREATE TABLE backup_job_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, backup_job_id INT NOT NULL, event_date DATE NOT NULL, status TEXT NOT NULL,
  status_message TEXT, reported_at DATETIME, source TEXT, created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
  updated_at DATETIME DEFAULT CURRENT_TIMESTAMP, UNIQUE (backup_job_id, event_date));
"""


def job(name="System Image", product="shadowprotect", *, ended=None, result="success", detail="", id=None, **extra):
    run = {"ended": ended, "result": result, "detail": detail} if ended else None
    return {"product": product, "id": id or name.lower(), "name": name, "type": "Image backup", "enabled": True,
            "running": False, "problem": None, "run": run, **extra}


def output(*jobs, products=None):
    keys = products if products is not None else {item["product"]: True for item in jobs}
    payload = json.dumps({"version": 1, "jobs": list(jobs), "errors": [], "products": [
        {"key": key, "lists_all": value is True, "problem": value if isinstance(value, str) else None} for key, value in keys.items()]})
    return "Checking\n" + service.MARKER + base64.b64encode(gzip.compress(payload.encode())).decode() + "\nDone\n"


@pytest.fixture
async def portal(sqlite_db, monkeypatch):
    await sqlite_db.conn.executescript(BACKUP_TABLES)
    sql = (ROOT / "migrations" / "697_backup_discovery.sql").read_text()
    for _twice in range(2):  # a migration can be run again
        await sqlite_db.conn.executescript(Database()._adapt_sql_for_sqlite(sql))
    sql = (ROOT / "migrations" / "699_backup_servers.sql").read_text()
    # SQLite can't add a column only if it's missing.
    await sqlite_db.conn.executescript(Database()._adapt_sql_for_sqlite(sql).replace("ADD COLUMN IF NOT EXISTS", "ADD COLUMN"))
    sql = (ROOT / "migrations" / "702_backup_job_archive.sql").read_text()
    await sqlite_db.conn.executescript(Database()._adapt_sql_for_sqlite(sql).replace("ADD COLUMN IF NOT EXISTS", "ADD COLUMN"))
    for module in (repo, jobs_repo, service):
        monkeypatch.setattr(module, "db", sqlite_db)

    @contextlib.asynccontextmanager
    async def acquire_lock(name, timeout=10):
        yield True

    sqlite_db.acquire_lock = acquire_lock
    now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
    clock = SimpleNamespace(now=now)
    monkeypatch.setattr(service, "utcnow", lambda: clock.now)
    audit = AsyncMock()
    monkeypatch.setattr(service.audit_service, "record", audit)
    _result, agent = await _enrol(sqlite_db)
    await sqlite_db.execute("UPDATE rmm_agents SET hostname = 'SERVER01', os_version = 'Windows Server 2022'", ())
    agent = await rmm_repo.get_agent(int(agent["id"]))

    async def report(*jobs, products=None, on=None, run_id=1):
        return await service.capture(on or agent, {"id": run_id, "run_source": service.RUN_SOURCE}, output(*jobs, products=products))

    async def second(**options):
        _result, other = await _enrol(sqlite_db, **{"tray_id": 6, "asset_id": 11, "uid": "agent-uid-0002", **options})
        await sqlite_db.execute("UPDATE rmm_agents SET hostname = 'SERVER02', os_version = 'Windows Server 2022' WHERE id = %s",
                                (other["id"],))
        return await rmm_repo.get_agent(int(other["id"]))

    async def events(job_id):
        rows = await jobs_repo.list_events_in_range(job_ids=[job_id], start_date=date(2000, 1, 1), end_date=date(2100, 1, 1))
        return {str(row["event_date"])[:10]: row["status"] for row in rows}

    yield SimpleNamespace(db=sqlite_db, agent=agent, clock=clock, report=report, second=second, events=events, audit=audit)


def ago(portal, **delta):
    return (portal.clock.now - timedelta(**delta)).isoformat() + "Z"


def day(value):
    return value[:10]


async def names():
    return [item["name"] for item in await jobs_repo.list_jobs()]


# --------------------------------------------------------------------------- #
# Finding jobs
# --------------------------------------------------------------------------- #


@pytest.mark.anyio
async def test_a_job_is_added_with_its_last_run(portal):
    ended = ago(portal, days=2)
    text = await portal.report(job(ended=ended, result="failed", detail="Disk full"))
    assert service.MARKER not in text and "MyPortal updated 1 backup job (1 new)." in text
    [found] = await jobs_repo.list_jobs()
    assert (found["name"], found["company_id"], found["is_active"], found["alert_no_success_days"]) == (
        "SERVER01: System Image", 1, True, 3)
    # The result belongs to the day it ran, so an old failure doesn't show as today's.
    assert await portal.events(found["id"]) == {day(ended): "fail"}
    shown = service.describe(found)
    assert (shown["device"], shown["product"], shown["label"], shown["message"]) == ("PC-01", "ShadowProtect", "Fail", "Disk full")
    assert portal.audit.await_args.kwargs["action"] == "backup_job.discover"

    await portal.report(job(ended=ended, result="failed", detail="Disk full"))
    await portal.report(job(ended=ago(portal, hours=0)))
    assert len(await jobs_repo.list_jobs()) == 1
    assert list((await portal.events(found["id"])).values()) == ["fail", "pass"]


@pytest.mark.anyio
async def test_same_job_name_on_two_servers(portal):
    other = await portal.second()
    old = await backup_jobs.create_job(company_id=1, name="System Image")
    await portal.report(job(ended=ago(portal, hours=1)))
    await portal.report(job(ended=ago(portal, hours=1), result="failed"), on=other)
    # The old job could be either server's, so neither takes it over.
    assert sorted(await names()) == ["SERVER01: System Image", "SERVER02: System Image", "System Image"]
    assert await portal.events(old["id"]) == {}


@pytest.mark.anyio
@pytest.mark.parametrize("existing,found,taken", [
    (["SERVER01 - System Image"], [job()], True),
    (["System Image (SERVER01)"], [job()], True),
    (["Daily ShadowProtect SERVER01 System Image backup"], [job()], True),
    (["System Image"], [job()], True),  # the company's only checked device
    (["BJP-DC-01"], [job("BJP-DC-01", "veeam")], True),
    (["SERVER02 System Image"], [job()], False),
    (["SERVER01"], [job()], False),
    (["SERVER01 ShadowProtect"], [job("SERVER01", "veeam")], False),
    (["SERVER01 Imaging"], [job("Image")], False),
    (["SERVER01 System Image", "System Image"], [job()], True),
    (["SERVER01 System Image A", "SERVER01 System Image B", "System Image"], [job()], False),
    (["SERVER01 Backup Data offsite"], [job("Backup"), job("Backup Data")], False),
])
async def test_taking_over_an_existing_job(portal, existing, found, taken):
    made = [await backup_jobs.create_job(company_id=1, name=name) for name in existing]
    await portal.report(*found)
    linked = [item for item in await jobs_repo.list_jobs() if item["source"]]
    if taken:
        assert [item["id"] for item in linked] == [made[0]["id"]]
        # It keeps its own name and alerts.
        assert (linked[0]["name"], linked[0]["alert_no_success_days"]) == (existing[0], None)
        assert portal.audit.await_args.kwargs["action"] == "backup_job.link"
    else:
        assert not {item["id"] for item in linked} & {item["id"] for item in made} and len(linked) == len(found)


@pytest.mark.anyio
async def test_another_companys_job_is_never_taken_over(portal):
    await backup_jobs.create_job(company_id=2, name="SERVER01 System Image")
    await portal.report(job())
    assert [(item["company_id"], bool(item["source"])) for item in await jobs_repo.list_jobs()] == [(1, True), (2, False)]


@pytest.mark.anyio
async def test_a_disabled_job_stays_disabled(portal):
    await portal.report(job())
    [found] = await jobs_repo.list_jobs()
    await backup_jobs.update_job(found["id"], is_active=False)
    ended = ago(portal, hours=2)
    await portal.report(job(ended=ended))
    [found] = await jobs_repo.list_jobs()
    assert not found["is_active"] and await portal.events(found["id"]) == {}
    # Turned back on, the run it missed is filled in.
    await backup_jobs.update_job(found["id"], is_active=True)
    await portal.report(job(ended=ended))
    assert await portal.events(found["id"]) == {day(ended): "pass"}


@pytest.mark.anyio
async def test_a_job_turned_off_on_the_server_waits_to_be_turned_on(portal):
    await portal.report(job(enabled=False))
    [found] = await jobs_repo.list_jobs()
    assert not found["is_active"] and service.describe(found)["note"] == "Turned off on the server"
    await portal.report(job())
    assert (await jobs_repo.list_jobs())[0]["is_active"]
    # Once an admin has decided, the server no longer does.
    await backup_jobs.update_job(found["id"], is_active=False)
    await portal.report(job(enabled=False))
    await portal.report(job())
    assert not (await jobs_repo.list_jobs())[0]["is_active"]


@pytest.mark.anyio
async def test_renamed_on_the_server(portal):
    await portal.report(job("Nightly", "veeam", id="a1"))
    await portal.report(job("Nightly 2", "veeam", id="a1"))
    assert await names() == ["SERVER01: Nightly 2"]
    [found] = await jobs_repo.list_jobs()
    await backup_jobs.update_job(found["id"], name="Main backup")
    await portal.report(job("Nightly 3", "veeam", id="a1"))
    assert await names() == ["Main backup"]


# --------------------------------------------------------------------------- #
# Runs
# --------------------------------------------------------------------------- #


@pytest.mark.anyio
async def test_a_running_job_keeps_its_last_result(portal):
    ended = ago(portal, days=1)
    await portal.report(job(ended=ended))
    await portal.report(job(ended=ended, running=True))
    [found] = await jobs_repo.list_jobs()
    assert await portal.events(found["id"]) == {day(ended): "pass"} and service.describe(found)["note"] == "Running now"


@pytest.mark.anyio
async def test_a_server_clock_ahead_of_time(portal):
    ahead = ago(portal, days=-400)
    await portal.report(job(ended=ahead))
    [found] = await jobs_repo.list_jobs()
    today = day(portal.clock.now.isoformat())
    assert await portal.events(found["id"]) == {today: "pass"}
    # The same run isn't a new success tomorrow.
    portal.clock.now += timedelta(days=1)
    await portal.report(job(ended=ahead))
    assert await portal.events(found["id"]) == {today: "pass"}


@pytest.mark.anyio
async def test_pass_protection_and_unclear_results(portal):
    await portal.report(job(ended=ago(portal, minutes=2)))
    [found] = await jobs_repo.list_jobs()
    await backup_jobs.update_job(found["id"], pass_protection=True)
    await portal.report(job(ended=ago(portal, minutes=1), result="failed"))
    assert "fail" not in (await portal.events(found["id"])).values()
    await portal.report(job("Odd", ended=ago(portal, minutes=1), result="something else"))
    assert "warn" in [service.describe(item)["status"] for item in await jobs_repo.list_jobs()]


# --------------------------------------------------------------------------- #
# Checks that can't answer, and jobs that are gone
# --------------------------------------------------------------------------- #


@pytest.mark.anyio
async def test_one_product_that_fails_doesnt_affect_the_others(portal):
    await portal.report(job("Nightly", "veeam"), job(), products={"veeam": True, "shadowprotect": True})
    await portal.report(job(ended=ago(portal, hours=1)), products={"veeam": "No access", "shadowprotect": True})
    jobs = {item["name"]: item for item in await jobs_repo.list_jobs()}
    assert not jobs["SERVER01: Nightly"]["source"]["missing_since"] and jobs["SERVER01: System Image"]["source"]["last_run_at"]
    section = await service.for_device(portal.agent)
    assert section["problems"] == ["Veeam Backup & Replication: No access"] and len(section["jobs"]) == 2


@pytest.mark.anyio
@pytest.mark.parametrize("products,gone", [({"veeam": True}, True), ({}, True), ({"veeam": False}, False)])
async def test_a_job_no_longer_on_the_server(portal, products, gone):
    await portal.report(job("Nightly", "veeam", ended=ago(portal, hours=1)))
    await portal.report(products=products)
    [found] = await jobs_repo.list_jobs()
    assert found["is_active"] and (service.describe(found)["note"] == "No longer on this server") is gone
    await portal.report(job("Nightly", "veeam", ended=ago(portal, hours=1)))
    assert not (await jobs_repo.list_jobs())[0]["source"]["missing_since"]


@pytest.mark.anyio
@pytest.mark.parametrize("text,problem", [
    ("Access denied\n", "without an answer"), (service.MARKER + "nonsense", "couldn't read"),
    (service.MARKER + base64.b64encode(gzip.compress(b"[]")).decode(), "couldn't read")],
    ids=["no answer", "not a report", "empty report"])
async def test_a_check_that_fails_isnt_a_failed_backup(portal, text, problem):
    await portal.report(job(ended=ago(portal, hours=1)))
    [found] = await jobs_repo.list_jobs()
    before = await portal.events(found["id"])
    result = await service.capture(portal.agent, {"id": 2, "run_source": service.RUN_SOURCE}, text)
    assert problem in result and service.MARKER not in result
    assert await portal.events(found["id"]) == before
    assert problem in (await service.for_device(portal.agent))["problems"][0]
    await portal.report(job())
    assert (await service.for_device(portal.agent))["problems"] == []


@pytest.mark.anyio
async def test_other_runs_cant_report_jobs(portal):
    text = output(job())
    assert await service.capture(portal.agent, {"id": 1, "run_source": "command"}, text) == text
    assert await jobs_repo.list_jobs() == []


@pytest.mark.anyio
async def test_junk_and_limits(portal, monkeypatch):
    monkeypatch.setattr(service, "MAX_JOBS", 2)
    await portal.report(job("A"), job("B"), job("C"), job("", id="x"), job("D", "unheard of"), job("E", enabled="?", run="x"),
                        products={"shadowprotect": True, "other": True})
    assert await names() == ["SERVER01: A", "SERVER01: B"]
    assert "2 more were found" in (await service.for_device(portal.agent))["problems"][0]
    await portal.report(job("A"), job("B"))
    assert len(await names()) == 2 and (await service.for_device(portal.agent))["problems"] == []


@pytest.mark.anyio
async def test_a_reinstalled_agent_keeps_its_jobs(portal):
    await portal.report(job())
    new = await portal.second(asset_id=10)
    await portal.db.execute("UPDATE rmm_agents SET hostname = 'SERVER01' WHERE id = %s", (new["id"],))
    await portal.report(job(ended=ago(portal, hours=1)), on=await rmm_repo.get_agent(int(new["id"])))
    [found] = await jobs_repo.list_jobs()
    assert found["source"]["agent_id"] == new["id"] and found["source"]["last_run_at"]


@pytest.mark.anyio
async def test_moving_to_another_company(portal):
    await portal.report(job())
    [found] = await jobs_repo.list_jobs()
    moved = {**portal.agent, "company_id": 2, "asset_id": 20}
    await portal.db.execute("UPDATE rmm_agents SET company_id = 2, asset_id = 20", ())
    await portal.report(job(), on=moved)
    old, new = await jobs_repo.list_jobs()
    assert (old["id"], old["source"]["agent_id"], new["company_id"]) == (found["id"], None, 2) and old["source"]["missing_since"]
    # A job an admin moved is found again where the server is.
    await backup_jobs.update_job(new["id"], company_id=1)
    await portal.report(job(), on=moved)
    assert [item["company_id"] for item in await jobs_repo.list_jobs()] == [1, 1, 2]


# --------------------------------------------------------------------------- #
# Replacing an existing job by hand
# --------------------------------------------------------------------------- #


@pytest.mark.anyio
async def test_replace_existing(portal):
    old = await backup_jobs.create_job(company_id=1, name="Veeam nightly", alert_fail_days=2)
    first, second = portal.clock.now.date() - timedelta(days=1), portal.clock.now.date()
    await jobs_repo.upsert_event(old["id"], first, status="warn")
    await jobs_repo.upsert_event(old["id"], second, status="unknown")
    await portal.report(job("Backup Job 1", "veeam", ended=first.isoformat() + "T10:00:00Z"))
    await portal.report(job("Backup Job 1", "veeam", ended=second.isoformat() + "T00:00:00Z"))
    [found] = [item for item in await jobs_repo.list_jobs() if item["source"]]
    result = await service.replace_existing(found["id"], old["id"])
    assert (result["id"], result["name"], result["alert_fail_days"]) == (old["id"], "Veeam nightly", 2) and result["source"]
    assert await portal.events(old["id"]) == {first.isoformat(): "warn", second.isoformat(): "pass"}
    await portal.report(job("Backup Job 1", "veeam", ended=second.isoformat() + "T00:00:00Z"))
    assert await names() == ["Veeam nightly"]


@pytest.mark.anyio
async def test_replace_existing_refusals(portal):
    await portal.report(job("A"), job("B"))
    a, b = await jobs_repo.list_jobs()
    plain = await backup_jobs.create_job(company_id=1, name="Plain")
    elsewhere = await backup_jobs.create_job(company_id=2, name="Elsewhere")
    for args in ((a["id"], b["id"]), (plain["id"], a["id"]), (a["id"], elsewhere["id"]), (a["id"], a["id"])):
        with pytest.raises(ValueError):
            await service.replace_existing(*args)
    with pytest.raises(LookupError):
        await service.replace_existing(a["id"], 999)
    assert len(await jobs_repo.list_jobs()) == 4


# --------------------------------------------------------------------------- #
# Old scripts and alerts
# --------------------------------------------------------------------------- #


@pytest.mark.anyio
async def test_old_scripts_are_ignored_while_the_agent_reports(portal):
    await portal.report(job(ended=ago(portal, minutes=1), result="failed"))
    [found] = await jobs_repo.list_jobs()
    await backup_jobs.record_status(job_token=found["token"], status="pass")
    assert set((await portal.events(found["id"])).values()) == {"fail"}
    # The script counts again once the agent has been silent for a day, or can't read the job's runs.
    for change in ("last_seen_at = '2020-01-01 00:00:00'", "problem = 'No access'", "last_run_at = NULL"):
        await portal.report(job(ended=ago(portal, seconds=1), result="failed"))
        await portal.db.execute(f"UPDATE backup_job_sources SET {change}", ())
        await backup_jobs.record_status(job_token=found["token"], status="pass")
        assert (await portal.events(found["id"]))[day(datetime.now(timezone.utc).isoformat())] == "pass", change


@pytest.mark.anyio
@pytest.mark.parametrize("success_days,watched_days,alerts", [
    (2.2, 30, 0),  # Friday night's backup, on Monday morning
    (3.1, 30, 1), (None, 2.9, 0), (None, 3.1, 1), (40, 1, 0)])
async def test_ticket_after_three_days_without_a_success(portal, monkeypatch, success_days, watched_days, alerts):
    tickets = AsyncMock(return_value={"id": 5})
    monkeypatch.setattr(tickets_service, "create_ticket", tickets)
    monkeypatch.setattr(tickets_repo, "find_open_ticket_by_external_reference", AsyncMock(return_value=None))
    await portal.report(job(ended=ago(portal, hours=1), result="failed", detail="Disk full"))
    success = portal.clock.now - timedelta(days=success_days) if success_days else None
    await portal.db.execute("UPDATE backup_job_sources SET last_success_at = %s, watched_since = %s",
                            (success, portal.clock.now - timedelta(days=watched_days)))
    assert (await backup_jobs.check_backup_alerts())["tickets_created"] == alerts
    if alerts:
        description = tickets.await_args.kwargs["description"]
        assert "Server: PC-01" in description and "Last run: Fail" in description and "Disk full" in description


@pytest.mark.anyio
async def test_turning_a_job_back_on_restarts_the_count(portal):
    await portal.report(job())
    [found] = await jobs_repo.list_jobs()
    old = portal.clock.now - timedelta(days=30)
    await portal.db.execute("UPDATE backup_job_sources SET watched_since = %s", (old,))
    await backup_jobs.update_job(found["id"], is_active=True)  # already on
    assert service._time((await jobs_repo.get_job(found["id"]))["source"]["watched_since"]) == old
    await backup_jobs.update_job(found["id"], is_active=False)
    await backup_jobs.update_job(found["id"], is_active=True)
    assert service._time((await jobs_repo.get_job(found["id"]))["source"]["watched_since"]) > old


@pytest.mark.anyio
async def test_settings(portal):
    assert await service.get_settings() == {"enabled": True, "alert_no_success_days": 3}
    for days in (0, 366):
        with pytest.raises(ValueError):
            await service.save_settings(enabled=True, alert_no_success_days=days, user_id=9)
    await service.save_settings(enabled=True, alert_no_success_days=7, user_id=9)
    await portal.report(job())
    assert (await jobs_repo.list_jobs())[0]["alert_no_success_days"] == 7
    await service.save_settings(enabled=False, alert_no_success_days=None, user_id=9)
    assert await service.get_settings() == {"enabled": False, "alert_no_success_days": None}


# --------------------------------------------------------------------------- #
# Hourly checks
# --------------------------------------------------------------------------- #


async def queued(portal):
    rows = await portal.db.fetch_all("SELECT agent_id FROM rmm_script_runs WHERE run_source = 'backup_scan' ORDER BY id")
    return [row["agent_id"] for row in rows]


@pytest.mark.anyio
async def test_servers_are_checked_every_hour(portal):
    await portal.db.execute("UPDATE rmm_agents SET last_seen_utc = %s", (portal.clock.now,))
    await service.tick()
    await service.tick()
    assert await queued(portal) == [portal.agent["id"]]
    await portal.db.execute("UPDATE rmm_script_runs SET status = 'completed'", ())
    portal.clock.now += timedelta(minutes=59)
    await portal.db.execute("UPDATE rmm_agents SET last_seen_utc = %s", (portal.clock.now,))
    await service.tick()
    assert len(await queued(portal)) == 1
    portal.clock.now += timedelta(minutes=1)
    await service.tick()
    assert len(await queued(portal)) == 2
    await portal.db.execute("UPDATE rmm_script_runs SET status = 'completed'", ())
    portal.clock.now += timedelta(hours=1)
    await portal.db.execute("UPDATE rmm_agents SET last_seen_utc = %s", (portal.clock.now,))
    await service.save_settings(enabled=False, alert_no_success_days=3, user_id=None)
    await service.tick()
    assert len(await queued(portal)) == 2


@pytest.mark.anyio
@pytest.mark.parametrize("change,software,due", [
    ("os_version = 'Windows 11'", None, False), ("os_version = 'Windows 11'", "ShadowProtect SPX", True),
    ("os_version = 'Windows 11'", "StorageCraft ImageManager", True),
    ("os_version = 'Windows 11'", "Veeam Agent for Microsoft Windows", True), ("os_version = 'Windows 11'", "Microsoft Edge", False),
    ("os = 'linux'", "Veeam Agent for Linux", False), ("status = 'revoked'", None, False), ("last_seen_utc = '2020-01-01'", None, False)])
async def test_which_devices_are_checked(portal, change, software, due):
    await portal.db.execute("UPDATE rmm_agents SET last_seen_utc = %s", (portal.clock.now,))
    await portal.db.execute(f"UPDATE rmm_agents SET {change}", ())
    if software:
        await portal.db.execute("INSERT INTO rmm_device_software (agent_id, name) VALUES (%s, %s)", (portal.agent["id"], software))
    await service.tick()
    assert bool(await queued(portal)) is due


@pytest.mark.anyio
async def test_check_now(portal):
    run_id = await service.queue_scan(portal.agent, user_id=9)
    assert run_id and await service.queue_scan(portal.agent) is None
    assert (await service.for_device(portal.agent))["pending"]
    for changes in ({"os": "darwin"}, {"status": "revoked"}):
        with pytest.raises(RunRequestError):
            await service.queue_scan({**portal.agent, **changes})
    with pytest.raises(RunRequestError):
        await service.queue_scan(None)


@pytest.mark.anyio
async def test_script_history_isnt_filled_by_checks(portal):
    old, new = (portal.clock.now - timedelta(days=2)), portal.clock.now
    for number, (source, status, completed) in enumerate([
            ("backup_scan", "completed", new), ("backup_scan", "failed", old), ("backup_scan", "failed", new),
            ("backup_scan", "queued", None), ("command", "completed", old), ("backup_scan", "running", None)], 1):
        await portal.db.execute(
            "INSERT INTO rmm_script_runs (id, agent_id, company_id, script_name, script_path, language, script_content, run_source, status, "
            "completed_at, queued_at, expires_at, timeout_seconds, content_sha256) "
            "VALUES (%s, %s, 1, 'x', 'x', 'powershell', 'x', %s, %s, %s, %s, %s, 60, 'x')",
            (number, portal.agent["id"], source, status, completed, old, new))
    await portal.report(job(), run_id=6)
    assert [row["id"] for row in await portal.db.fetch_all("SELECT id FROM rmm_script_runs ORDER BY id")] == [3, 4, 5, 6]


@pytest.mark.anyio
async def test_a_check_from_the_device_and_back(portal):
    """As the agent does it: collect the run, then send its output."""
    await portal.db.execute("UPDATE rmm_agents SET last_seen_utc = %s, shells = 'powershell'", (portal.clock.now,))
    runs = []
    for _hour in range(3):
        run_id = await service.queue_scan(portal.agent)
        [sent] = await rmm_scripts.claim_jobs(await rmm_repo.get_agent(int(portal.agent["id"])))
        assert sent["id"] == run_id and service.MARKER in sent["script"]
        text = output(job(ended=ago(portal, hours=1)))
        assert (await rmm_scripts.record_result(portal.agent, run_id, {"exit_code": 0, "stdout": text}))["status"] == "completed"
        runs.append(run_id)
    [run] = await rmm_repo.list_runs(company_id=1)
    assert run["id"] == runs[-1] and service.MARKER not in (await rmm_repo.get_run(run["id"]))["stdout"]
    assert await names() == ["SERVER01: System Image"]


# --------------------------------------------------------------------------- #
# Proxmox VE
# --------------------------------------------------------------------------- #


def guest(vmid=100, name="DC01", **extra):
    return job(name, "proxmox", id=f"cluster/{vmid}", type=f"Virtual machine {vmid}", **extra)


@pytest.fixture
async def nodes(portal):
    """Two nodes of a Proxmox VE cluster."""
    other = await portal.second()
    for agent, name in ((portal.agent, "PVE01"), (other, "PVE02")):
        await portal.db.execute("UPDATE rmm_agents SET hostname = %s, os = 'linux', os_version = '12' WHERE id = %s", (name, agent["id"]))
        await portal.db.execute("INSERT INTO rmm_device_inventory (agent_id, os_name, collected_at, details_json) VALUES (%s, 'Debian GNU/Linux', %s, %s)",
                                (agent["id"], portal.clock.now, json.dumps({"disks": [], "proxmox": {"version": "8.4"}})))
    return [await rmm_repo.get_agent(int(agent["id"])) for agent in (portal.agent, other)]


@pytest.mark.anyio
async def test_proxmox_hosts_are_checked_with_their_own_script(portal, nodes):
    await portal.db.execute("UPDATE rmm_agents SET last_seen_utc = %s, shells = 'bash'", (portal.clock.now,))
    await portal.db.execute("UPDATE rmm_device_inventory SET details_json = %s WHERE agent_id = %s",
                            (json.dumps({"disks": [{"model": "proxmox"}]}), nodes[1]["id"]))
    await service.tick()
    assert await queued(portal) == [nodes[0]["id"]]  # the other is an ordinary Linux device
    [sent] = await rmm_scripts.claim_jobs(await rmm_repo.get_agent(int(nodes[0]["id"])))
    assert sent["language"] == "bash" and "pvesh" in sent["script"] and service.MARKER in sent["script"]
    assert await service.for_device(nodes[0]) and await service.for_device(nodes[1]) is None


@pytest.mark.anyio
async def test_a_guest_keeps_its_history_when_it_moves_to_another_node(portal, nodes):
    first, second = nodes
    yesterday, last_night, tonight = ago(portal, days=1), ago(portal, hours=3), ago(portal, hours=1)
    await portal.report(guest(ended=yesterday), guest(101, "SQL01", ended=yesterday), on=first)
    [found, _sql] = await jobs_repo.list_jobs()
    assert found["name"] == "PVE01: DC01"

    # Backed up on the first node, then moved before its next check.
    await portal.report(guest(ended=ago(portal, days=20), result="failed"), on=second)
    await portal.report(guest(ended=last_night, moved=True), guest(101, "SQL01", ended=last_night), on=first)
    jobs = await jobs_repo.list_jobs()
    assert [item["name"] for item in jobs] == ["PVE01: SQL01", "PVE02: DC01"]
    moved = jobs[1]
    assert moved["id"] == found["id"] and moved["source"]["agent_id"] == second["id"] and not moved["source"]["missing_since"]
    assert await portal.events(found["id"]) == {day(yesterday): "pass", day(last_night): "pass"}

    await portal.report(guest(ended=tonight, result="failed", detail="Timeout"), on=second)
    await portal.report(guest(ended=last_night, moved=True), guest(101, "SQL01", ended=last_night), on=first)
    assert (await jobs_repo.get_job(found["id"]))["source"]["last_result"] == "fail"


@pytest.mark.anyio
async def test_a_disabled_guest_stays_disabled_when_it_moves(portal, nodes):
    first, second = nodes
    await portal.report(guest(ended=ago(portal, hours=3)), on=first)
    [found] = await jobs_repo.list_jobs()
    await backup_jobs.update_job(found["id"], is_active=False)
    await portal.report(products={"proxmox": True}, on=first)  # asked before the new node
    assert service.describe(await jobs_repo.get_job(found["id"]))["note"] == "No longer on this server"
    await portal.report(guest(ended=ago(portal, hours=1)), on=second)
    [found] = await jobs_repo.list_jobs()
    assert (found["name"], found["is_active"], found["source"]["missing_since"]) == ("PVE02: DC01", False, None)


@pytest.mark.anyio
async def test_guests_that_arent_the_same_one(portal, nodes):
    first, second = nodes
    await portal.report(guest(ended=ago(portal, hours=3)), on=first)
    # Another cluster with the same VMID and name, and a moved guest MyPortal has never listed.
    await portal.report({**guest(), "id": "branch/100"}, guest(300, "NEW", ended=ago(portal, hours=1), moved=True), on=second)
    assert await names() == ["PVE01: DC01", "PVE02: DC01"]
    # Only Proxmox guests move: the same Windows job on two servers is two jobs.
    await portal.report(guest(ended=ago(portal, hours=3)), job(), on=first)
    await portal.report({**guest(), "id": "branch/100"}, job(moved=True), on=second)
    assert await names() == ["PVE01: DC01", "PVE01: System Image", "PVE02: DC01", "PVE02: System Image"]


@pytest.mark.anyio
async def test_a_guest_never_moves_between_companies(portal, nodes):
    await portal.report(guest(ended=ago(portal, hours=3)), on=nodes[0])
    await portal.db.execute("UPDATE rmm_agents SET company_id = 2 WHERE id = %s", (nodes[1]["id"],))
    other = await rmm_repo.get_agent(int(nodes[1]["id"]))
    await portal.report(guest(ended=ago(portal, hours=1), result="failed"), on=other)
    await portal.report(guest(ended=ago(portal, hours=1), result="failed", moved=True), on=other)
    jobs = {item["company_id"]: item["source"]["last_result"] for item in await jobs_repo.list_jobs()}
    assert jobs == {1: "pass", 2: "fail"}


@pytest.mark.anyio
async def test_devices_without_backups_show_no_section(portal):
    assert (await service.for_device(portal.agent))["jobs"] == []  # a server shows that nothing was found
    await portal.db.execute("UPDATE rmm_agents SET os_version = 'Windows 11'", ())
    assert await service.for_device(await rmm_repo.get_agent(int(portal.agent["id"]))) is None
    assert await service.for_device(None) is None


# --------------------------------------------------------------------------- #
# Pages and API
# --------------------------------------------------------------------------- #


def request(path="/admin/backup-jobs", method="GET", query="", **form):
    body = urlencode(form).encode()

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    return Request({"type": "http", "method": method, "path": path, "query_string": query.encode(), "state": {}, "scheme": "http",
                    "headers": [(b"content-type", b"application/x-www-form-urlencoded"), (b"host", b"test")],
                    "client": ("127.0.0.1", 1), "server": ("test", 80)}, receive)


@pytest.fixture
def pages(portal, monkeypatch):
    import app.main as main

    state = SimpleNamespace(admin=True, can_run=True, company=1)
    user = {"id": 9, "email": "tech@example.com", "is_super_admin": True, "company_id": 1}

    async def super_admin(_request):
        return (user, None) if state.admin else (None, RedirectResponse("/", 303))

    async def base_context(req, _user, *, extra=None):
        values = await main._build_public_context(req, extra=extra)
        values.update(current_user=user, user=user, is_super_admin=True, csrf_token="token", menu_access={}, active_company_id=1,
                      current_path=req.url.path)
        return values

    async def context(_request, *, write=False, api=False, asset_id=None):
        if write and not state.can_run:
            raise HTTPException(403)
        return user, {"id": state.company}, state.company, state.can_run

    monkeypatch.setattr(main, "_require_super_admin_page", super_admin)
    monkeypatch.setattr(main, "_build_base_context", base_context)
    monkeypatch.setattr(companies_repo, "list_companies", AsyncMock(
        return_value=[{"id": 1, "name": "Contoso"}, {"id": 2, "name": "Other"}]))
    monkeypatch.setattr(backup_routes, "_context", context)
    return state


def flash(response):
    cookie = response.headers["set-cookie"].split("_flash=", 1)[1].split(";", 1)[0].strip('"')
    return base64.urlsafe_b64decode(cookie + "=" * (-len(cookie) % 4)).decode()


@pytest.mark.anyio
async def test_backup_history_page(portal, pages):
    plain = await backup_jobs.create_job(company_id=1, name="Old <script>")
    await portal.report(job("Nightly", "veeam", ended=ago(portal, minutes=1)))
    html = (await handlers.admin_backup_jobs_page(request())).body.decode()
    [found] = [item for item in await jobs_repo.list_jobs() if item["source"]]
    assert "Veeam Backup &amp; Replication" in html and '<a href="/assets/10#backups">PC-01</a>' in html
    # Deleting a job still on its server says that it comes back. It can also replace the old one.
    assert f"/admin/backup-jobs/{found['id']}/delete" in html and f"/admin/backup-jobs/{plain['id']}/delete" in html
    assert html.count("the next check adds it again") == 1
    assert f"/admin/backup-jobs/{found['id']}/active" in html and html.count("data-backup-replace=") == 1
    assert "Old <script>" not in html
    await portal.report(products={"veeam": True})
    html = (await handlers.admin_backup_jobs_page(request())).body.decode()
    assert "No longer on this server" in html and "the next check adds it again" not in html


@pytest.mark.anyio
async def test_disable_replace_and_delete_from_the_page(portal, pages):
    old = await backup_jobs.create_job(company_id=1, name="Veeam nightly")
    await portal.report(job("Backup Job 1", "veeam", ended=ago(portal, minutes=1)))
    [found] = [item for item in await jobs_repo.list_jobs() if item["source"]]
    await handlers.admin_set_backup_job_active(request(method="POST", active="0"), found["id"])
    assert not (await jobs_repo.get_job(found["id"]))["is_active"]
    await handlers.admin_set_backup_job_active(request(method="POST", active="1"), found["id"])
    assert (await jobs_repo.get_job(found["id"]))["is_active"]
    for value in ("", "x", str(found["id"]), "999"):
        await handlers.admin_replace_backup_job(request(method="POST", existing_id=value), found["id"])
    assert len(await jobs_repo.list_jobs()) == 2
    await handlers.admin_replace_backup_job(request(method="POST", existing_id=old["id"]), found["id"])
    [left] = await jobs_repo.list_jobs()
    assert left["id"] == old["id"] and left["source"]
    actions = [call.kwargs["action"] for call in portal.audit.await_args_list]
    assert actions[-3:] == ["backup_job.disable", "backup_job.enable", "backup_job.replace"]
    await portal.report(products={"veeam": True})
    await backup_jobs.delete_job(left["id"])
    assert await jobs_repo.list_jobs() == []


@pytest.mark.anyio
async def test_backup_history_shows_only_the_current_company(portal, pages):
    await backup_jobs.create_job(company_id=1, name="Contoso nightly")
    other = await backup_jobs.create_job(company_id=2, name="Other nightly")
    for query in ("", "company_id=2", "company_id=", f"jobId={other['id']}"):
        html = (await handlers.admin_backup_jobs_page(request(query=query))).body.decode()
        assert "Contoso nightly" in html
        assert "Other nightly" not in html and other["token"] not in html
        assert 'data-backup-editing-job-id=""' in html
        assert 'name="company_id"' not in html and "All companies" not in html


@pytest.mark.anyio
async def test_backup_history_uses_the_switched_company(portal, pages):
    await backup_jobs.create_job(company_id=1, name="Contoso nightly")
    await backup_jobs.create_job(company_id=2, name="Other nightly")
    switched = request()
    switched.state.active_company_id = 2
    html = (await handlers.admin_backup_jobs_page(switched)).body.decode()
    assert "Other nightly" in html and "Contoso nightly" not in html


@pytest.mark.anyio
async def test_backup_history_cannot_change_another_companys_job(portal, pages):
    other = await backup_jobs.create_job(company_id=2, name="Other nightly")
    job_id = other["id"]
    for response in (
        await handlers.admin_update_backup_job(request(method="POST", name="Taken", company_id="1"), job_id),
        await handlers.admin_set_backup_job_active(request(method="POST", active="0"), job_id),
        await handlers.admin_regenerate_backup_job_token(request(method="POST"), job_id),
        await handlers.admin_archive_backup_job(request(method="POST", archived="1"), job_id),
        await handlers.admin_replace_backup_job(request(method="POST", existing_id="1"), job_id),
        await handlers.admin_delete_backup_job(request(method="POST"), job_id),
    ):
        assert "Backup job not found." in flash(response)
    assert await jobs_repo.get_job(job_id) == other
    portal.audit.assert_not_awaited()


@pytest.mark.anyio
async def test_backup_history_saves_jobs_in_the_current_company(portal, pages):
    await handlers.admin_create_backup_job(request(method="POST", name="Nightly", company_id="2", is_active="on"))
    [created] = await jobs_repo.list_jobs()
    assert created["company_id"] == 1
    await handlers.admin_update_backup_job(request(method="POST", name="Renamed", company_id="2"), created["id"])
    [updated] = await jobs_repo.list_jobs()
    assert (updated["company_id"], updated["name"]) == (1, "Renamed")


@pytest.mark.anyio
@pytest.mark.parametrize("form,expected", [
    ({"enabled": "1", "alert_no_success_days": "5"}, (True, 5)), ({"alert_no_success_days": ""}, (False, None)),
    ({"enabled": "1", "alert_no_success_days": "-2"}, (True, 3)), ({"alert_no_success_days": "9999"}, (True, 3))])
async def test_discovery_settings_form(portal, pages, form, expected):
    await handlers.admin_save_backup_discovery(request(method="POST", **form))
    assert tuple((await service.get_settings()).values()) == expected


@pytest.mark.anyio
async def test_only_super_admins_change_jobs(portal, pages):
    await portal.report(job())
    [found] = await jobs_repo.list_jobs()
    pages.admin = False
    for call in (handlers.admin_set_backup_job_active(request(method="POST", active="0"), found["id"]),
                 handlers.admin_archive_backup_job(request(method="POST", archived="1"), found["id"]),
                 handlers.admin_delete_backup_job(request(method="POST"), found["id"]),
                 handlers.admin_replace_backup_job(request(method="POST", existing_id="1"), found["id"]),
                 handlers.admin_save_backup_discovery(request(method="POST"))):
        assert (await call).headers["location"] == "/"
    assert (await jobs_repo.get_job(found["id"]))["is_active"] and (await service.get_settings())["enabled"]


@pytest.mark.anyio
async def test_asset_section_and_check_now(portal, pages):
    await portal.report(job(ended=ago(portal, hours=1), result="failed", detail="Disk <full>"), products={"shadowprotect": True, "veeam": "No access"})
    section = await backup_routes.asset_backups_context(1, 10, can_run=True)
    environment = Environment(loader=FileSystemLoader(ROOT / "app" / "templates"), autoescape=True)
    html = environment.get_template("rmm/_asset_backups.html").render(rmm={"backups": section}, asset={"id": 10}, csrf_token="t")
    assert "System Image" in html and "Disk &lt;full&gt;" in html and "No access" in html and "/rmm/assets/10/backups/check" in html
    assert await backup_routes.asset_backups_context(2, 10, can_run=True) is None
    body = await backup_routes.device_backups(10, request())
    assert (body.jobs[0].status, body.jobs[0].product) == ("fail", "ShadowProtect")

    assert "Backup check queued" in flash(await backup_routes.check_backups(10, request(method="POST")))
    assert portal.audit.await_args.kwargs["action"] == "rmm.backups.check"
    assert "already waiting" in flash(await backup_routes.check_backups(10, request(method="POST")))
    assert (await backup_routes.check_backups_api(10, request(method="POST"))).run_id is None
    pages.company = 2
    with pytest.raises(HTTPException) as refused:
        await backup_routes.check_backups_api(10, request(method="POST"))
    assert refused.value.status_code == 404
    pages.can_run = False
    with pytest.raises(HTTPException):
        await backup_routes.check_backups(10, request(method="POST"))


@pytest.mark.anyio
async def test_jobs_api(portal):
    user = {"id": 9}
    old = await backup_jobs.create_job(company_id=1, name="Veeam nightly")
    await portal.report(job("Backup Job 1", "veeam", ended=ago(portal, minutes=1)))
    listed = {item.name: item for item in await jobs_api.list_backup_jobs(company_id=None, include_inactive=True, _=user)}
    assert listed["Veeam nightly"].source is None and listed["SERVER01: Backup Job 1"].source.job_name == "Backup Job 1"
    found_id = listed["SERVER01: Backup Job 1"].id
    replaced = await jobs_api.replace_backup_job(found_id, BackupJobReplace(existing_id=old["id"]), request(method="POST"), user)
    assert replaced.id == old["id"] and replaced.source
    settings = BackupDiscoverySettings(enabled=False, alert_no_success_days=4)
    assert await jobs_api.update_backup_discovery(settings, request(method="PUT"), user) == settings
    assert await jobs_api.get_backup_discovery(user) == settings


@pytest.mark.anyio
async def test_a_script_gets_an_answer_even_when_ignored(portal):
    await portal.report(job(ended=ago(portal, days=2)))
    [found] = await jobs_repo.list_jobs()
    answer = await jobs_api.report_backup_status(request(method="POST"), BackupStatusReport(job_id=found["token"], status="pass"))
    assert answer.status == "unknown" and "pass" in (await portal.events(found["id"])).values()
    assert len(await portal.events(found["id"])) == 1


def test_registered():
    from app.features.rmm import PACK

    assert PACK and len(service.RUN_SOURCE) <= 16  # rmm_script_runs.run_source is VARCHAR(16)
    assert service.tick in rmm_automation._TICK_JOBS
    assert rmm_scripts._RESULT_HOOKS["backups"] is service.capture
