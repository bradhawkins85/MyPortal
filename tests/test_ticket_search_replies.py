"""Ticket search must match each ticket with its own replies."""

import aiosqlite
import pytest
import pytest_asyncio

from app.repositories import tickets


class _SqliteTickets:
    """Run the repository's SQL against a real in-memory database."""

    def __init__(self, conn):
        self._conn = conn

    @staticmethod
    def is_sqlite() -> bool:
        return True

    async def fetch_all(self, sql, params=None):
        cursor = await self._conn.execute(sql.replace("%s", "?"), params or ())
        return [dict(row) for row in await cursor.fetchall()]

    async def fetch_one(self, sql, params=None):
        rows = await self.fetch_all(sql, params)
        return rows[0] if rows else None


@pytest_asyncio.fixture
async def ticket_db(monkeypatch):
    async with aiosqlite.connect(":memory:") as conn:
        conn.row_factory = aiosqlite.Row
        await conn.executescript(
            """
            CREATE TABLE tickets (
                id INTEGER PRIMARY KEY, subject TEXT, description TEXT, external_reference TEXT,
                ticket_number TEXT, merged_into_ticket_id INTEGER, updated_at TEXT
            );
            CREATE TABLE ticket_replies (id INTEGER PRIMARY KEY, ticket_id INTEGER, body TEXT);
            INSERT INTO tickets (id, subject, description, ticket_number, updated_at) VALUES
                (7, 'Printer jam', 'Paper is stuck', 'T-0007', '2026-01-01 00:00:00'),
                (9, 'New laptop', 'Please order one', 'T-42', '2026-01-02 00:00:00');
            INSERT INTO ticket_replies (id, ticket_id, body) VALUES
                (1, 7, 'Replaced the wombat roller'),
                (9, 9, 'Order placed, qz');
            """
        )
        monkeypatch.setattr(tickets, "db", _SqliteTickets(conn))
        yield


@pytest.mark.asyncio
async def test_search_finds_a_ticket_by_text_that_is_only_in_a_reply(ticket_db):
    found = await tickets.list_tickets(search="wombat")

    assert [ticket["id"] for ticket in found] == [7]
    assert await tickets.count_tickets(search="wombat") == 1


@pytest.mark.asyncio
async def test_very_short_search_looks_at_subject_and_number_only(ticket_db):
    assert [ticket["id"] for ticket in await tickets.list_tickets(search="42")] == [9]
    assert await tickets.list_tickets(search="qz") == []


def test_mysql_search_names_the_ticket_table(monkeypatch):
    monkeypatch.setattr(tickets, "db", type("Db", (), {"is_sqlite": staticmethod(lambda: False)}))
    where, params = [], []

    tickets._append_ticket_search_filter(where, params, search="wombat")

    assert where[0].startswith("tickets.id IN (SELECT hits.ticket_id FROM (")
    assert params == ["+wombat*", "+wombat*"]
