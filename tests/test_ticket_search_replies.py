"""Searching tickets by the words in their replies."""

from __future__ import annotations

import pytest

from app.repositories import tickets as repo
from tests.migration_schema import FakeDatabase

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def database(monkeypatch):
    database = FakeDatabase()
    database.is_sqlite = lambda: True
    monkeypatch.setattr(repo, "db", database)
    for number, subject in ((1, "Printer"), (2, "Email"), (3, "Phone")):
        database.add("tickets", id=number, ticket_number=str(1000 + number), subject=subject, description="", status="open",
                     requester_id=7, updated_at=f"2026-01-0{number}")
    # Reply numbers match ticket numbers, as on a new installation.
    database.add("ticket_replies", id=1, ticket_id=1, body="Thanks", is_internal=0)
    database.add("ticket_replies", id=2, ticket_id=2, body="It was the router", is_internal=0)
    database.add("ticket_replies", id=9, ticket_id=1, body="Replaced the toner", is_internal=0)
    database.add("ticket_replies", id=10, ticket_id=3, body="Customer is difficult", is_internal=1)
    return database


@pytest.mark.parametrize(("words", "expected"), [("router", [2]), ("toner", [1]), ("difficult", [3]), ("nothing", [])])
async def test_staff_find_only_the_tickets_whose_replies_match(database, words, expected):
    assert [ticket["id"] for ticket in await repo.list_tickets(search=words)] == expected
    assert await repo.count_tickets(search=words) == len(expected)


async def test_customers_do_not_find_tickets_by_internal_notes(database):
    found = {words: [ticket["id"] for ticket in await repo.list_tickets_for_user(7, search=words)] for words in ("toner", "difficult")}
    assert found == {"toner": [1], "difficult": []}


async def test_company_wide_access_is_for_staff_only_without_a_company(database):
    database.connection.execute("UPDATE tickets SET company_id = 5")
    assert [ticket["id"] for ticket in await repo.list_tickets_in_companies(company_ids=None, search="difficult")] == [3]
    assert await repo.count_tickets_in_companies(company_ids=None, search="difficult") == 1
    assert await repo.list_tickets_in_companies(company_ids=[5], search="difficult") == []
    assert await repo.count_tickets_in_companies(company_ids=[5], search="difficult") == 0
    assert await repo.count_tickets_for_user(7, search="difficult") == 0


async def test_very_short_search_looks_at_subject_and_number_only(database):
    # "It" is in a reply on ticket 2, "03" only in the number of ticket 3.
    assert await repo.list_tickets(search="It") == []
    assert [ticket["id"] for ticket in await repo.list_tickets(search="03")] == [3]


@pytest.mark.parametrize("public_replies_only", [False, True])
def test_mysql_search_names_the_ticket_table_and_scopes_replies(monkeypatch, public_replies_only):
    monkeypatch.setattr(repo, "db", type("Db", (), {"is_sqlite": staticmethod(lambda: False)}))
    where, params = [], []

    repo._append_ticket_search_filter(where, params, search="wombat", public_replies_only=public_replies_only)

    assert where[0].startswith("tickets.id IN (SELECT hits.ticket_id FROM (")
    assert ("tr_search.is_internal = 0" in where[0]) is public_replies_only
    assert params == ["+wombat*", "+wombat*"]
