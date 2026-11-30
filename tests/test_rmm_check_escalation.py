"""A check's ticket can wait for the actions before it to fix the problem."""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest

from app.repositories import rmm as rmm_repo
from app.repositories import rmm_checks as checks_repo
from app.services import rmm_action_steps
from app.services import rmm_checks as checks
from tests.test_rmm_checks import _clock, _save, stats_db, tickets  # noqa: F401 - fixtures
from tests.test_rmm_ordered_actions import DISK, FINE, LOW, _actions, _scripts
from tests.test_rmm_scripts import _enrol, anyio_backend, sqlite_db  # noqa: F401 - fixtures

MIGRATION = Path(__file__).resolve().parents[1] / "migrations" / "591_rmm_check_ticket_escalation.sql"


def test_migration_adds_escalate_at():
    sql = MIGRATION.read_text()
    assert sql.startswith("-- phase: expand")
    assert "ALTER TABLE rmm_check_states ADD COLUMN IF NOT EXISTS escalate_at DATETIME NULL" in sql


def test_escalation_minutes_are_described_and_clamped():
    assert rmm_action_steps.escalate_minutes({"escalate_after_minutes": "15"}) == 15
    assert rmm_action_steps.escalate_minutes({"escalate_after_minutes": "-3"}) == 0
    assert rmm_action_steps.escalate_minutes({"escalate_after_minutes": "99999"}) == rmm_action_steps.MAX_ESCALATE_MINUTES
    assert rmm_action_steps.escalate_minutes({}) == 0
    step = {"type": "create_ticket", "escalate_after_minutes": 60, "auto_close_when_resolved": True}
    assert rmm_action_steps.describe(step) == "Create a ticket if still failing 1 hour later and close it when resolved"
    assert rmm_action_steps.describe({"type": "create_ticket"}) == "Create a ticket"
    assert rmm_action_steps.form_steps([{"key": "t1", **step}])[0]["escalate_after_minutes"] == 60


async def _check(monkeypatch, wait: str) -> tuple[int, dict]:
    scripts = await _scripts(monkeypatch)
    check_id = await _save({**DISK, **_actions(
        ("r1", "run_script", {"script_id": str(scripts["Fix"]["id"])}),
        ("t1", "create_ticket", {"escalate_after_minutes": wait}),
    )})
    return check_id, scripts


@pytest.mark.anyio
async def test_ticket_waits_and_is_raised_if_still_failing(sqlite_db, stats_db, tickets, monkeypatch):
    check_id, _scripts_found = await _check(monkeypatch, "15")
    _result, agent = await _enrol(sqlite_db)
    start = datetime(2026, 10, 12, 9, 0)
    now = _clock(monkeypatch, start)

    await checks.ingest_report(agent, LOW)
    assert not tickets["tickets"]
    assert len(await rmm_repo.list_runs(company_id=1)) == 1  # the fix ran straight away
    state = await checks_repo.get_state(check_id, agent["id"])
    assert state["escalate_at"] == start + timedelta(minutes=15)
    assert "Will raise a ticket at 2026-10-12T09:15 UTC" in (await checks_repo.get_check(check_id))["last_summary"]

    now["value"] = start + timedelta(minutes=14)
    await checks.ingest_report(agent, LOW)
    assert not tickets["tickets"]

    now["value"] = start + timedelta(minutes=15)
    await checks.ingest_report(agent, LOW)
    assert len(tickets["tickets"]) == 1
    state = await checks_repo.get_state(check_id, agent["id"])
    assert state["escalate_at"] is None and state["ticket_id"] == 100
    summary = (await checks_repo.get_check(check_id))["last_summary"]
    assert "Still failing on" in summary and "after 15 minutes" in summary and "Raised ticket #100" in summary

    # Later reports do not raise a second ticket.
    now["value"] = start + timedelta(minutes=20)
    await checks.ingest_report(agent, LOW)
    assert len(tickets["tickets"]) == 1


@pytest.mark.anyio
async def test_no_ticket_when_the_fix_worked(sqlite_db, stats_db, tickets, monkeypatch):
    check_id, _scripts_found = await _check(monkeypatch, "30")
    _result, agent = await _enrol(sqlite_db)
    start = datetime(2026, 10, 12, 9, 0)
    now = _clock(monkeypatch, start)

    await checks.ingest_report(agent, LOW)
    now["value"] = start + timedelta(minutes=5)
    await checks.ingest_report(agent, FINE)
    state = await checks_repo.get_state(check_id, agent["id"])
    assert state["status"] == "passing" and state["escalate_at"] is None
    assert "no ticket was raised" in (await checks_repo.get_check(check_id))["last_summary"]

    now["value"] = start + timedelta(minutes=40)
    await checks.ingest_report(agent, FINE)
    assert not tickets["tickets"]


@pytest.mark.anyio
async def test_zero_minutes_raises_straight_away(sqlite_db, stats_db, tickets, monkeypatch):
    await _check(monkeypatch, "0")
    _result, agent = await _enrol(sqlite_db)
    _clock(monkeypatch, datetime(2026, 10, 12, 9, 0))
    await checks.ingest_report(agent, LOW)
    assert len(tickets["tickets"]) == 1
