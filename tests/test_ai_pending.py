"""AI work that was waiting when MyPortal stopped is picked up again."""

import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.core.database import Database
from app.services import ai_pending, ticket_triage
from app.services import tickets as tickets_service

pytestmark = pytest.mark.anyio
MIGRATION = Path("migrations/663_ai_pending_work.sql").read_text()


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def table(monkeypatch):
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    for _ in range(2):  # safe to run again
        connection.executescript(Database()._adapt_sql_for_sqlite(MIGRATION))
    connection.execute("""CREATE TABLE tickets (id INTEGER PRIMARY KEY, ai_summary_status TEXT, ai_summary_updated_at TEXT,
        ai_tags_status TEXT, ai_tags_updated_at TEXT, resolution_steps_status TEXT, resolution_steps_updated_at TEXT)""")

    async def fetch_all(query, params=()):
        return [dict(r) for r in connection.execute(query, params).fetchall()]

    async def execute(query, params=()):
        connection.execute(query, params)

    async def execute_rowcount(query, params=()):
        return connection.execute(query, params).rowcount

    monkeypatch.setattr(ai_pending.repo.db, "fetch_all", fetch_all)
    monkeypatch.setattr(ai_pending.repo.db, "execute", execute)
    monkeypatch.setattr(ai_pending.repo.db, "execute_rowcount", execute_rowcount)
    return connection


@pytest.fixture
def started(monkeypatch):
    calls = []
    monkeypatch.setattr(tickets_service, "schedule_ticket_ai_refresh",
                        lambda ticket_id, delay=None: calls.append(("insights", ticket_id, delay)))
    monkeypatch.setattr(ticket_triage, "schedule_triage",
                        lambda ticket_id, delay=None: calls.append(("triage", ticket_id, delay)))

    async def steps(ticket_id, *, force=False):
        calls.append(("steps", ticket_id, None))

    monkeypatch.setattr(tickets_service, "refresh_ticket_resolution_steps", steps)
    return calls


def _ago(minutes):
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S")


def _waiting(table):
    return [tuple(row) for row in table.execute("SELECT kind, ticket_id FROM ai_pending_work ORDER BY kind, ticket_id")]


async def test_a_ticket_is_listed_once_per_kind_with_its_latest_time(table):
    await ai_pending.remember("insights", 5, delay=45)
    first = table.execute("SELECT due_at FROM ai_pending_work").fetchone()[0]
    await ai_pending.remember("insights", 5, delay=600)
    await ai_pending.remember("triage", 5, delay=45)
    assert _waiting(table) == [("insights", 5), ("triage", 5)]
    assert table.execute("SELECT due_at FROM ai_pending_work WHERE kind = 'insights'").fetchone()[0] > first
    await ai_pending.forget("insights", 5)
    assert _waiting(table) == [("triage", 5)]


async def test_overdue_work_runs_once(table, started):
    table.execute("INSERT INTO ai_pending_work (kind, ticket_id, due_at) VALUES ('insights', 1, ?), ('triage', 2, ?), ('triage', 3, ?)",
                  (_ago(20), _ago(20), _ago(0)))
    assert (await ai_pending.resume())["restarted"] == 2
    assert started == [("insights", 1, 0), ("triage", 2, 0)]
    # Another worker finds nothing left to do.
    assert (await ai_pending.resume())["restarted"] == 0


async def test_work_that_was_interrupted_while_running_is_repeated(table, started):
    table.executemany("INSERT INTO tickets VALUES (?, ?, ?, ?, ?, ?, ?)", [
        (1, "queued", _ago(60), "queued", _ago(60), None, None),
        (2, "queued", _ago(5), "queued", _ago(5), "queued", _ago(5)),  # may still be running
        (3, "succeeded", _ago(60), "succeeded", _ago(60), "queued", _ago(60)),
        (4, "succeeded", _ago(60), "queued", _ago(60), "succeeded", _ago(60)),
    ])
    result = await ai_pending.resume()
    assert sorted(started) == [("insights", 1, 0), ("insights", 4, 0), ("steps", 3, None)]
    assert result == {"restarted": 0, "repeated": 3}


async def test_a_waiting_refresh_survives_a_restart(table, monkeypatch):
    ran = []

    async def refresh(ticket_id, **_kwargs):
        ran.append(ticket_id)

    monkeypatch.setattr(tickets_service, "refresh_ticket_ai_insights", refresh)
    tickets_service.schedule_ticket_ai_refresh(7, delay=30)
    await asyncio.sleep(0.01)
    assert _waiting(table) == [("insights", 7)]
    # Stopping the process cancels the timer but keeps the record.
    tickets_service.cancel_pending_ticket_ai_refresh(7)
    await asyncio.sleep(0.01)
    assert _waiting(table) == [("insights", 7)] and ran == []

    tickets_service.schedule_ticket_ai_refresh(7, delay=0)
    await asyncio.sleep(0.05)
    assert ran == [7] and _waiting(table) == []


async def test_a_waiting_triage_survives_a_restart(table, monkeypatch):
    monkeypatch.setattr(ticket_triage, "enabled", lambda: True)
    ran = []

    async def triage(ticket_id):
        ran.append(ticket_id)

    async def module(_slug):
        return {"enabled": True}

    from app.repositories import integration_modules

    monkeypatch.setattr(integration_modules, "get_module", module)
    monkeypatch.setattr(ticket_triage, "triage_ticket", triage)
    ticket_triage.schedule_triage(8, delay=30)
    await asyncio.sleep(0.01)
    assert _waiting(table) == [("triage", 8)]
    ticket_triage._pending[8].cancel()
    await asyncio.sleep(0.01)
    assert _waiting(table) == [("triage", 8)] and 8 not in ticket_triage._pending

    ticket_triage.schedule_triage(8, delay=0)
    await asyncio.sleep(0.05)
    assert ran == [8] and _waiting(table) == []


async def test_the_scheduler_looks_for_interrupted_work(monkeypatch):
    source = Path("app/services/scheduler.py").read_text()
    assert 'id="ai-pending-work"' in source
