"""Disk space checks show each drive's own result on the asset page."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.repositories import rmm_checks as checks_repo
from app.services import rmm_checks as checks
from tests.test_rmm_checks import _clock, _save, stats_db, tickets  # noqa: F401 - fixtures
from tests.test_rmm_scripts import _enrol, _environment, anyio_backend, sqlite_db  # noqa: F401 - fixtures

ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "migrations" / "700_rmm_check_drive_results.sql"


def _disks(**free_gb):
    return {"disks": [{"name": f"{letter}:", "total_bytes": 100 * checks.GB, "free_bytes": free * checks.GB}
                      for letter, free in free_gb.items()]}


async def _rows():
    from app.features.rmm import check_routes

    return await check_routes.asset_checks_context(1, 10, can_edit=True, is_super_admin=False)


def test_migration_adds_the_drive_results_column():
    sql = MIGRATION.read_text()
    assert sql.startswith("-- phase: expand")
    assert "ALTER TABLE rmm_check_states ADD COLUMN IF NOT EXISTS drives_json" in sql


@pytest.mark.anyio
async def test_each_drive_is_listed_with_its_own_status(sqlite_db, stats_db, tickets, monkeypatch):  # noqa: F811
    _result, agent = await _enrol(sqlite_db)
    check_id = await _save({"name": "Low disk space", "scope": "company", "check_type": "disk", "disk_drive": "*",
                            "disk_threshold": "10", "duration_minutes": "10",
                            "action": "create_ticket"})
    start = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
    now = _clock(monkeypatch, start)

    context = await _rows()
    assert [(row["name"], row["drive"], row["state"]) for row in context["checks"]] == [("Low disk space", None, None)]

    await checks.ingest_report(agent, _disks(C=50, D=5, E=80))
    now["value"] = start + timedelta(minutes=10)
    await checks.ingest_report(agent, _disks(C=4, D=5, E=80))

    context = await _rows()
    assert [(row["id"], row["drive"], row["state"]["status"], row["status_label"], row["state"]["value_text"])
            for row in context["checks"]] == [
        (check_id, "D:", "failing", "Failing", "5 GB free (5%)"),
        (check_id, "C:", "warning", "Problem", "4 GB free (4%)"),
        (check_id, "E:", "passing", "Passing", "80 GB free (80%)"),
    ]
    by_drive = {row["drive"]: row for row in context["checks"]}
    assert by_drive["D:"]["description"] == "Free space on D: is below 10% for 10 minutes"
    assert by_drive["D:"]["state"]["problem_since"] == start.isoformat()
    assert by_drive["C:"]["state"]["problem_since"] == now["value"].isoformat()
    assert by_drive["E:"]["state"]["changed_at"] == start.isoformat()
    assert context["failing"] == 1
    # The check itself still has one result and one ticket for the device.
    assert (await checks_repo.get_state(check_id, agent["id"]))["status"] == "failing"
    assert len(tickets["tickets"]) == 1

    # A drive that recovers passes while another keeps failing; one that is removed is no longer listed.
    now["value"] += timedelta(minutes=10)
    await checks.ingest_report(agent, _disks(C=4, D=40))
    context = await _rows()
    assert [(row["drive"], row["state"]["status"]) for row in context["checks"]] == [("C:", "failing"), ("D:", "passing")]


@pytest.mark.anyio
async def test_an_existing_failure_keeps_its_start_when_drives_are_first_recorded(sqlite_db, stats_db, monkeypatch):  # noqa: F811
    _result, agent = await _enrol(sqlite_db)
    check_id = await _save({"name": "Disk", "scope": "company", "check_type": "disk", "disk_threshold": "10",
                            "duration_minutes": "30"})
    now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
    since = now - timedelta(hours=2)
    await checks_repo.save_state(check_id, agent["id"], {
        "status": "failing", "value_text": "C: 4 GB free (4%)", "problem_since": since, "changed_at": since,
        "checked_at": now - timedelta(hours=1)})
    # Until the device reports again the check keeps its single entry.
    assert [(row["drive"], row["state"]["value_text"]) for row in (await _rows())["checks"]] == [(None, "C: 4 GB free (4%)")]

    _clock(monkeypatch, now)
    await checks.ingest_report(agent, _disks(C=4, D=50))
    rows = {row["drive"]: row["state"] for row in (await _rows())["checks"]}
    assert rows["C:"]["status"] == "failing" and rows["C:"]["problem_since"] == since.isoformat()
    assert rows["D:"]["status"] == "passing"


@pytest.mark.anyio
async def test_a_changed_or_missing_drive_drops_the_old_results(sqlite_db, stats_db, monkeypatch):  # noqa: F811
    _result, agent = await _enrol(sqlite_db)
    form = {"name": "Disk", "scope": "company", "check_type": "disk", "disk_threshold": "10"}
    check_id = await _save(form)
    await checks.ingest_report(agent, _disks(C=50, D=50))
    assert len((await _rows())["checks"]) == 2

    await _save({**form, "disk_drive": "D:"}, check_id=check_id)
    assert [(row["drive"], row["state"]["status"]) for row in (await _rows())["checks"]] == [(None, "pending")]
    await checks.ingest_report(agent, _disks(C=50, D=50))
    assert [(row["drive"], row["state"]["status"]) for row in (await _rows())["checks"]] == [("D:", "passing")]
    await checks.ingest_report(agent, _disks(C=50))
    assert [(row["drive"], row["state"]["value_text"]) for row in (await _rows())["checks"]] == [
        (None, "D: was not found on the device")]


def test_forecast_checks_give_a_result_for_each_drive():
    today = checks._utcnow().date()
    report = {"disk_forecasts": [
        {"drive": "C:", "status": "filling", "full_on": today + timedelta(days=3), "read_on": today,
         "daily_loss_bytes": checks.GB, "free_bytes": 3 * checks.GB},
        {"drive": "D:", "status": "steady", "read_on": today, "free_bytes": 50 * checks.GB}]}
    check = {"check_type": "disk", "target": "*", "settings": {"metric": "days_left", "threshold": 14}}
    results = checks.drive_results(check, report)
    assert [(item["drive"], item["problem"]) for item in results] == [("C:", True), ("D:", False)]
    assert results[0]["text"].startswith("fills up in about 3 days") and results[1]["text"].startswith("is not filling up")
    assert checks.drive_results({**check, "check_type": "cpu"}, report) is None


def test_asset_page_shows_the_drive_and_offers_each_check_once_to_snooze():
    env = _environment()
    menu = env.get_template("rmm/_macros.html").module.check_menu
    row = {"id": 3, "name": "Low disk space", "is_enabled": True, "can_edit": True, "asset_id": None, "target": "*",
           "drive": "C:"}
    assert 'data-confirm="Delete Low disk space? It is removed for every drive."' in menu(row, None, 10)
    assert 'data-confirm="Delete Low disk space?"' in menu({**row, "target": "C:"}, None, 10)
    assert 'aria-label="Actions for Low disk space on C:"' in menu(row, None, 10)
    detail = (ROOT / "app/templates/assets/detail.html").read_text()
    assert "check.drive" in detail and 'unique(attribute="id")' in detail
