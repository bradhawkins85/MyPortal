"""Archiving backup jobs, showing historical ones, and deleting a job the RMM agent finds again."""

from __future__ import annotations

import re
import sqlite3
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.core.database import Database
from app.features.backups import handlers
from app.repositories import ai_insight_sources, backup_jobs as jobs_repo
from app.repositories import tickets as tickets_repo
from app.schemas.backup_jobs import BackupJobUpdate
from app.services import backup_jobs, rmm_backups as service, tickets as tickets_service
from app.services.reporting import validate_select_query
from tests.test_rmm_backup_servers import hosts, on_server, received, snapshot  # noqa: F401 - fixtures
from tests.test_rmm_backups import ROOT, ago, flash, guest, job, jobs_api, names, nodes, pages, portal, request  # noqa: F401 - fixtures
from tests.test_rmm_scripts import anyio_backend, sqlite_db  # noqa: F401 - fixtures

pytestmark = pytest.mark.anyio


async def found_job(portal, **run):  # noqa: F811
    await portal.report(job("Nightly", "veeam", ended=ago(portal, hours=1), **run))
    [found] = [item for item in await jobs_repo.list_jobs() if item["source"]]
    return found


async def test_an_archived_job_is_hidden_and_raises_no_ticket(portal, monkeypatch):  # noqa: F811
    found = await found_job(portal, result="failed")
    await backup_jobs.update_job(found["id"], alert_fail_days=1, alert_unknown_days=1)
    await portal.db.execute("UPDATE backup_job_sources SET watched_since = '2000-01-01 00:00:00'", ())
    create = AsyncMock()
    monkeypatch.setattr(tickets_repo, "find_open_ticket_by_external_reference", AsyncMock(return_value=None))
    monkeypatch.setattr(tickets_service, "create_ticket", create)
    await backup_jobs.check_backup_alerts()
    assert create.await_count > 0

    create.reset_mock()
    archived = await backup_jobs.archive_job(found["id"])
    assert archived["archived_at"] and not archived["is_active"]
    assert await backup_jobs.check_backup_alerts() == {"checked": 0, "tickets_created": 0}
    create.assert_not_awaited()
    assert await backup_jobs.seed_unknown_events_for_date() == 0
    assert await names() == [] and (await backup_jobs.build_history_grid())["rows"] == []
    [shown] = await backup_jobs.list_jobs_with_latest(include_archived=True)
    assert shown["id"] == found["id"] and shown["latest_status"] == "fail"
    assert backup_jobs.summarise_jobs([shown])["total"] == 0
    with pytest.raises(PermissionError):
        await backup_jobs.record_status(job_token=found["token"], status="pass")


async def test_a_check_leaves_an_archived_job_archived(portal):  # noqa: F811
    found = await found_job(portal)
    await backup_jobs.archive_job(found["id"])
    before = await portal.events(found["id"])
    await portal.report(job("Nightly", "veeam", ended=ago(portal, minutes=1), result="failed"))
    [kept] = await jobs_repo.list_jobs(include_archived=True)
    assert kept["id"] == found["id"] and kept["archived_at"] and not kept["is_active"]
    assert kept["source"]["last_result"] == "fail" and await portal.events(found["id"]) == before
    section = await service.for_device(portal.agent)
    assert section["jobs"] == [] and section["archived"] == 1


async def test_a_job_that_was_off_on_the_server_stays_archived(portal):  # noqa: F811
    await portal.report(job("Nightly", "veeam", enabled=False))
    [found] = await jobs_repo.list_jobs()
    await backup_jobs.archive_job(found["id"])
    await portal.report(job("Nightly", "veeam"))
    assert await names() == [] and not (await jobs_repo.get_job(found["id"]))["is_active"]
    # Once restored, it's turned on because it now is on the server.
    await backup_jobs.restore_job(found["id"])
    await portal.report(job("Nightly", "veeam"))
    assert (await jobs_repo.get_job(found["id"]))["is_active"]


@pytest.mark.parametrize("active", [True, False])
async def test_restoring_puts_a_job_back_as_it_was(portal, active):  # noqa: F811
    found = await found_job(portal)
    await backup_jobs.update_job(found["id"], is_active=active)
    await portal.db.execute("UPDATE backup_job_sources SET watched_since = '2000-01-01 00:00:00'", ())
    await backup_jobs.restore_job(found["id"])  # Nothing to restore, so nothing changes.
    assert str((await jobs_repo.get_job(found["id"]))["source"]["watched_since"]).startswith("2000")
    await backup_jobs.archive_job(found["id"])
    await backup_jobs.archive_job(found["id"])  # A second click doesn't forget what it was.
    with pytest.raises(ValueError, match="Restore it"):
        await backup_jobs.update_job(found["id"], is_active=True)
    restored = await backup_jobs.restore_job(found["id"])
    assert restored["is_active"] is active and restored["archived_at"] is None
    assert not str(restored["source"]["watched_since"]).startswith("2000")


async def test_a_deleted_job_is_added_again_when_found(portal, pages):  # noqa: F811
    await portal.db.conn.executescript("PRAGMA foreign_keys = ON")  # as the portal's own connection has
    found = await found_job(portal)
    text = flash(await handlers.admin_delete_backup_job(request(method="POST"), found["id"]))
    assert "added again" in text and await jobs_repo.list_jobs(include_archived=True) == []
    again = await found_job(portal)
    assert (again["name"], again["is_active"], again["alert_no_success_days"]) == ("SERVER01: Nightly", True, 3)
    # Deleting an archived one also lets it be found again.
    await backup_jobs.archive_job(again["id"])
    await backup_jobs.delete_job(again["id"])
    assert (await found_job(portal))["archived_at"] is None


async def test_a_found_job_never_takes_over_an_archived_one(portal):  # noqa: F811
    old = await backup_jobs.create_job(company_id=1, name="SERVER01 Nightly")
    await backup_jobs.archive_job(old["id"])
    found = await found_job(portal)
    assert found["id"] != old["id"] and await names() == ["SERVER01: Nightly"]
    with pytest.raises(ValueError, match="archived"):
        await service.replace_existing(found["id"], old["id"])


@pytest.mark.parametrize("archived", ["server", "host"])
async def test_combining_a_vms_entries_never_hides_the_one_shown(portal, hosts, archived):  # noqa: F811
    host, server = hosts
    await on_server(portal, server, received(portal, 100, snapshot(when="2026-12-25T21:00:00Z"), hours=30))
    [entry] = await jobs_repo.list_jobs()
    await portal.report(guest(ended=ago(portal, hours=3)), on=host)
    [vm] = [item for item in await jobs_repo.list_jobs() if item["id"] != entry["id"]]
    hidden, shown = (entry, vm) if archived == "server" else (vm, entry)
    await backup_jobs.archive_job(hidden["id"])
    await portal.report(guest(ended=ago(portal, hours=2), snapshots=[snapshot()]), on=host)
    await on_server(portal, server, received(portal, 100, snapshot()))
    [kept] = await jobs_repo.list_jobs(include_archived=True)
    assert kept["id"] == shown["id"] and kept["archived_at"] is None and kept["is_active"]
    assert kept["source"]["product"] == "proxmox"


async def test_the_page_shows_historical_jobs_when_asked(portal, pages):  # noqa: F811
    found = await found_job(portal)
    plain = await backup_jobs.create_job(company_id=1, name="Script job")
    answer = await handlers.admin_archive_backup_job(request(method="POST", archived="1"), found["id"])
    assert answer.headers["location"] == "/admin/backup-jobs" and "is archived" in flash(answer)
    entry = portal.audit.await_args.kwargs
    assert entry["action"] == "backup_job.archive" and entry["before"] == {"archived": False, "is_active": True}
    html = (await handlers.admin_backup_jobs_page(request())).body.decode()
    assert "SERVER01: Nightly" not in html and "Script job" in html and 'name="historical"' in html

    html = (await handlers.admin_backup_jobs_page(request(query="historical=1"))).body.decode()
    [row] = [part for part in re.split(r"<tr>", html) if f"/admin/backup-jobs/{found['id']}/" in part]
    assert ">Archived<" in row and ">Restore<" in row and ">Delete<" in row
    assert ">Edit<" not in row and ">Disable<" not in row and "data-backup-token" not in row
    assert f"/admin/backup-jobs/{plain['id']}/active" in html

    answer = await handlers.admin_archive_backup_job(request(method="POST", archived="0", historical="1"), found["id"])
    assert answer.headers["location"] == "/admin/backup-jobs?historical=1" and "monitored again" in flash(answer)
    assert sorted(await names()) == ["SERVER01: Nightly", "Script job"]


async def test_the_summary_shows_historical_jobs_when_asked(portal, pages, monkeypatch):  # noqa: F811
    import app.main as main

    monkeypatch.setattr(main, "_require_menu_page_access",
                        AsyncMock(return_value=({"id": 9, "is_super_admin": True, "company_id": 1}, None)))
    found = await found_job(portal)
    await backup_jobs.archive_job(found["id"])
    assert "SERVER01: Nightly" not in (await handlers.admin_backup_summary_page(request())).body.decode()
    html = (await handlers.admin_backup_summary_page(request(query="historical=1&company_id=1"))).body.decode()
    assert "SERVER01: Nightly" in html and ">Archived<" in html and 'name="company_id" value="1"' in html


async def test_the_register_shows_historical_jobs_when_asked(portal, monkeypatch):  # noqa: F811
    import app.main as main
    from app.features.backups import register

    monkeypatch.setattr(register, "_context", AsyncMock(return_value=({"id": 9}, None, {"id": 1}, 1, True)))
    monkeypatch.setattr(register, "_vault_credentials", AsyncMock(return_value=None))
    monkeypatch.setattr(register.repo, "list_entries", AsyncMock(return_value=[]))
    render = AsyncMock()
    monkeypatch.setattr(main, "_render_template", render)
    found = await found_job(portal)
    await backup_jobs.archive_job(found["id"])
    for query, rows in (("", []), ("historical=1", [("SERVER01: Nightly", True)])):
        await register.backups_page(request("/backups", query=query))
        shown = render.await_args.kwargs["extra"]
        assert [(row["name"], row["archived"]) for row in shown["rows"]] == rows
        assert (shown["tracked_count"], shown["status_counts"]["pass"]) == (0, 0)


async def test_api(portal):  # noqa: F811
    user = {"id": 9}
    found = await found_job(portal)
    archived = await jobs_api.archive_backup_job(found["id"], request(method="POST"), user)
    assert archived.archived_at and "token" not in portal.audit.await_args.kwargs["after"]
    listing = {"company_id": None, "include_inactive": True, "_": user}
    assert await jobs_api.list_backup_jobs(include_archived=False, **listing) == []
    assert len(await jobs_api.list_backup_jobs(include_archived=True, **listing)) == 1
    with pytest.raises(HTTPException) as refused:
        await jobs_api.update_backup_job(found["id"], BackupJobUpdate(is_active=True), request(method="PUT"), user)
    assert refused.value.status_code == 400
    assert (await jobs_api.restore_backup_job(found["id"], request(method="POST"), user)).is_active
    for call in (jobs_api.archive_backup_job, jobs_api.restore_backup_job):
        with pytest.raises(HTTPException) as missing:
            await call(999, request(method="POST"), user)
        assert missing.value.status_code == 404


def _seeded(slug: str) -> str:
    """The query a built-in report was seeded with."""
    for path in sorted((ROOT / "migrations").glob("[0-9]*.sql")):
        if path.name[:3] in {"250", "309", "316", "381", "523", "525"}:
            match = re.search(rf"'{slug}'\s*,.*?'((?:SELECT)(?:[^']|'')*)'\s*,\s*1", path.read_text(encoding="utf-8"), re.S)
            if match:
                return match.group(1).replace("''", "'")
    raise AssertionError(slug)


async def test_reports_leave_archived_jobs_out():
    slugs = ["backup-jobs-health-last-30-days", "backup-jobs-health-last-30-days-company-scoped", "report-backup-history",
             "dashboard-backup-jobs", "stat-strip-report-backups", "backup-register", "backup-register-company-scoped"]
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE reporting_queries (slug TEXT, sql_query TEXT, is_system INTEGER)")
    conn.executemany("INSERT INTO reporting_queries VALUES (?, ?, 1)", [(slug, _seeded(slug)) for slug in slugs])
    conn.execute("INSERT INTO reporting_queries VALUES ('dashboard-backup-jobs', 'SELECT id FROM backup_jobs WHERE company_id = 1', 0)")
    sql = (ROOT / "migrations" / "703_backup_reports_hide_archived_jobs.sql").read_text(encoding="utf-8")
    for _twice in range(2):
        for statement in Database()._split_sql_statements(sql):
            conn.execute(statement)
    rows = conn.execute("SELECT slug, sql_query, is_system FROM reporting_queries").fetchall()
    for slug, query, is_system in rows:
        assert query.count("archived_at IS NULL") == is_system, slug
        validate_select_query(query)


async def test_ai_insights_leave_archived_jobs_out(portal, monkeypatch):  # noqa: F811
    monkeypatch.setattr(ai_insight_sources, "db", portal.db)
    await portal.db.conn.executescript(
        "CREATE TABLE backup_register (id INTEGER PRIMARY KEY, company_id INT, backup_job_id INT, name TEXT, frequency TEXT, "
        "source TEXT, destinations TEXT, notes TEXT)")
    found = await found_job(portal)
    await portal.db.execute("INSERT INTO backup_register (company_id, backup_job_id, name) VALUES (1, %s, 'Tracked')", (found["id"],))
    await portal.db.execute("INSERT INTO backup_register (company_id, name) VALUES (1, 'By hand')", ())
    assert [row["name"] for row in await ai_insight_sources.backup_jobs(1)] == ["By hand", "Tracked"]
    await backup_jobs.archive_job(found["id"])
    assert [row["name"] for row in await ai_insight_sources.backup_jobs(1)] == ["By hand"]
