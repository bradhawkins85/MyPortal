"""Whether AI suggestions are used, changed or ignored."""

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.core.database import Database
from app.repositories import ai_quality
from app.services import ai_outcomes, ticket_triage

pytestmark = pytest.mark.anyio
MIGRATION = Path("migrations/662_ai_outcomes.sql").read_text()


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def table(monkeypatch):
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    for _ in range(2):  # safe to run again
        connection.executescript(Database()._adapt_sql_for_sqlite(MIGRATION))
    connection.execute("""CREATE TABLE ai_outputs (id INTEGER PRIMARY KEY, feature TEXT, subject_type TEXT, subject_id TEXT,
        user_id INTEGER, output_text TEXT, created_at TEXT)""")

    async def fetch_all(query, params=()):
        return [dict(r) for r in connection.execute(query, params).fetchall()]

    async def fetch_one(query, params=()):
        return next(iter(await fetch_all(query, params)), None)

    async def execute(query, params=()):
        connection.execute(query, params)

    for name, function in {"fetch_all": fetch_all, "fetch_one": fetch_one, "execute": execute}.items():
        monkeypatch.setattr(ai_quality.db, name, function)
    return connection


def _outcomes(table):
    return [tuple(r) for r in table.execute("SELECT feature, item, outcome FROM ai_outcomes ORDER BY id")]


def _draft(table, text, *, user=1, hours=0):
    created = (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
    table.execute("INSERT INTO ai_outputs (feature, subject_type, subject_id, user_id, output_text, created_at)"
                  " VALUES ('ticket_reply_suggestions', 'ticket', '5', ?, ?, ?)", (user, text, created))


DRAFT = "Hi Sam, please restart the print spooler and then try printing again. Let us know how you go. [KB:7]"


@pytest.mark.parametrize("sent,expected", [
    ("<p>Hi Sam, please restart the print spooler and then try printing again.</p><p>Let us know how you go.</p><p>Regards, Alex</p>", "used"),
    ("<p>Hi Sam, please restart the print spooler and then call us on 1300 555 555.</p>", "edited"),
    ("<p>We have ordered a replacement printer for your office.</p>", "not_used"),
])
async def test_reply_draft_is_compared_with_what_was_sent(table, sent, expected):
    _draft(table, DRAFT)
    await ai_outcomes.record_reply(5, user_id=1, body=sent)
    assert _outcomes(table) == [("ticket_reply_suggestions", "", expected)]
    await ai_outcomes.record_reply(5, user_id=1, body=sent)
    assert len(_outcomes(table)) == 1  # a draft is counted once


async def test_replies_without_a_recent_draft_are_not_counted(table):
    _draft(table, DRAFT, user=2)
    _draft(table, DRAFT, hours=30)
    await ai_outcomes.record_reply(5, user_id=1, body="<p>Hello</p>")
    assert _outcomes(table) == []


async def test_triage_counts_each_suggestion_ticked_or_not(table, monkeypatch):
    suggestion = {"status": "pending", "category": "Printing", "priority": "high", "assignee_user_id": None}
    monkeypatch.setattr(ticket_triage.triage_repo, "get", AsyncMock(return_value=suggestion))
    monkeypatch.setattr(ticket_triage.triage_repo, "decide", AsyncMock())
    monkeypatch.setattr(ticket_triage.tickets_repo, "get_ticket", AsyncMock(return_value={"id": 5, "priority": "normal"}))
    monkeypatch.setattr(ticket_triage.tickets_repo, "update_ticket", AsyncMock())
    await ticket_triage.apply(5, ["category"], user={"id": 1})
    assert _outcomes(table) == [("ticket_triage", "category", "used"), ("ticket_triage", "priority", "not_used")]
    table.execute("DELETE FROM ai_outcomes")
    await ticket_triage.dismiss(5, user={"id": 1})
    assert {o[2] for o in _outcomes(table)} == {"not_used"}


async def test_suggestions_that_no_longer_differ_are_not_counted(table, monkeypatch):
    suggestion = {"status": "pending", "category": "Printing", "priority": "high", "assignee_user_id": 4}
    ticket = {"id": 5, "category": "Printing", "priority": "High", "assigned_user_id": 2}
    monkeypatch.setattr(ticket_triage.triage_repo, "get", AsyncMock(return_value=suggestion))
    monkeypatch.setattr(ticket_triage.triage_repo, "decide", AsyncMock())
    monkeypatch.setattr(ticket_triage.tickets_repo, "get_ticket", AsyncMock(return_value=ticket))
    await ticket_triage.dismiss(5, user={"id": 1})
    assert _outcomes(table) == []


async def test_summary_for_the_page(table):
    for outcome in ("used", "used", "edited", "not_used"):
        await ai_outcomes.record("ticket_reply_suggestions", outcome)
    await ai_outcomes.record("ticket_triage", "used", item="priority")
    table.execute("INSERT INTO ai_outcomes (feature, item, outcome, created_at) VALUES ('ticket_triage','priority','not_used','2020-01-01 00:00:00')")
    rows = {row["key"]: row for row in await ai_outcomes.summary(days=30)}
    assert rows["ticket_reply_suggestions:"]["total"] == 4
    assert rows["ticket_reply_suggestions:"]["used_pct"] == 75  # used as written or edited
    assert rows["ticket_triage:priority"]["used_pct"] == 100
    assert rows["ticket_deflection:"]["total"] == 0 and rows["ticket_deflection:"]["used_pct"] is None


async def test_a_failure_to_count_never_breaks_the_action(monkeypatch):
    monkeypatch.setattr(ai_quality.db, "execute", AsyncMock(side_effect=RuntimeError("down")))
    monkeypatch.setattr(ai_quality.db, "fetch_one", AsyncMock(side_effect=RuntimeError("down")))
    await ai_outcomes.record("ticket_triage", "used")
    await ai_outcomes.record_reply(5, user_id=1, body="x")
