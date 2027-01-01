"""An automation can add any number of updates to the ticket it raised."""
from __future__ import annotations

import sqlite3

import pytest

from app.repositories import tickets as tickets_repo
from app.services import health_check_detections as detections
from app.services import rmm_actions


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def replies(monkeypatch):
    """Replies under the real table's unique key (migration 078)."""

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE ticket_replies (ticket_id INT, external_reference VARCHAR(128), body TEXT, "
                 "is_internal INT, UNIQUE (ticket_id, external_reference))")

    async def create_reply(*, ticket_id, author_id, body, is_internal, external_reference):
        conn.execute("INSERT INTO ticket_replies VALUES (?, ?, ?, ?)", (ticket_id, external_reference, body, is_internal))

    monkeypatch.setattr(tickets_repo, "create_reply", create_reply)
    return conn


@pytest.mark.anyio
async def test_every_update_to_an_open_ticket_is_kept(replies):
    for body in ("second", "third", "fourth"):
        await rmm_actions.add_ticket_update({"id": 5}, body=body, reference="rmm-event-log-rule:1:77")
    rows = replies.execute("SELECT body, external_reference, is_internal FROM ticket_replies ORDER BY rowid").fetchall()
    assert [row[0] for row in rows] == ["second", "third", "fourth"] and all(row[2] for row in rows)
    assert all(row[1].startswith("rmm-event-log-rule:1:77:") for row in rows)


@pytest.mark.anyio
async def test_the_longest_reference_fits_the_column(replies):
    key = max(detections.DETECTIONS, key=len)
    await rmm_actions.add_ticket_update({"id": 5}, body="x", reference=f"health-check-detection:{key}:{2**31 - 1}")
    [(reference,)] = replies.execute("SELECT external_reference FROM ticket_replies").fetchall()
    assert len(reference) <= 128
