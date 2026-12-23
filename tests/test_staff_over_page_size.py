"""Lists that need every staff member, in companies with more than one page of them."""

import sqlite3

import pytest

from app.features.companies import handlers as company_handlers
from app.repositories import staff as staff_repo
from app.services import agent as agent_service
from app.services import m365_org_chart, m365_signatures

SCHEMA = """
CREATE TABLE staff (id INTEGER PRIMARY KEY, company_id INT, first_name TEXT, last_name TEXT, email TEXT,
    job_title TEXT, department TEXT, enabled INT, is_ex_staff INT, onboarding_status TEXT, updated_at TEXT);
CREATE TABLE staff_verification_codes (staff_id INT, code TEXT, admin_name TEXT);
CREATE TABLE staff_onboarding_workflow_executions (id INT, staff_id INT, state TEXT, scheduled_for_utc TEXT);
"""
TOTAL = 620


@pytest.fixture(autouse=True)
def large_company(monkeypatch):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    conn.executemany(
        "INSERT INTO staff VALUES (?, 1, ?, 'Smith', ?, ?, 'Office', 1, 0, NULL, ?)",
        # The names run opposite to the order people were last changed in.
        [
            (n, f"P{TOTAL - n:03}", f"p{n}@acme.test", "Pilot" if n == TOTAL else "Clerk", f"2026-01-01 00:{n // 60:02}:{n % 60:02}")
            for n in range(1, TOTAL + 1)
        ],
    )

    async def fetch_all(sql, params=()):
        return [dict(row) for row in conn.execute(sql.replace("%s", "?"), params)]

    async def no_values(*_args, **_kwargs):
        return {}

    async def nothing(*_args, **_kwargs):
        return []

    monkeypatch.setattr(staff_repo.db, "fetch_all", fetch_all)
    monkeypatch.setattr(staff_repo.staff_custom_fields_repo, "get_all_staff_field_values", no_values)
    monkeypatch.setattr(m365_signatures.staff_custom_fields_repo, "list_field_definitions", nothing)
    monkeypatch.setattr(m365_signatures.companies_repo, "get_email_domains_for_company", nothing)
    yield
    conn.close()


@pytest.mark.asyncio
async def test_list_staff_returns_everyone_unless_a_page_is_asked_for():
    assert len(await staff_repo.list_staff(1)) == TOTAL
    assert len(await staff_repo.list_staff(1, page_size=25)) == 25


@pytest.mark.asyncio
async def test_largest_api_page_can_tell_there_are_more():
    # The API asks for one row more than the page to know whether to offer another.
    assert len(await staff_repo.list_staff(1, page_size=501)) == 501


@pytest.mark.asyncio
async def test_org_chart_includes_everyone():
    assert len(await m365_org_chart.list_active_staff(1)) == TOTAL


@pytest.mark.asyncio
async def test_signature_preview_offers_everyone_by_name():
    labels = [option["label"] for option in await m365_signatures.list_preview_staff(1)]
    assert len(labels) == TOTAL
    assert labels == sorted(labels)


@pytest.mark.asyncio
async def test_signature_targeting_suggests_values_from_everyone():
    fields = {field["key"]: field["suggestions"] for field in await m365_signatures.list_targeting_fields(1)}
    assert fields["job_title"] == ["Clerk", "Pilot"]


@pytest.mark.asyncio
async def test_agent_finds_someone_beyond_the_first_page(monkeypatch):
    monkeypatch.setattr(agent_service, "_can_access_staff", lambda *_args, **_kwargs: True)
    found = await agent_service._search_staff_sources("Pilot", memberships=[{"company_id": 1}], is_super_admin=False)
    assert len(found) == 1


def test_billing_contact_choices_are_listed_by_email():
    people = [{"id": 1, "email": "zoe@acme.test"}, {"id": 2, "email": None}, {"id": 3, "email": "Adam@acme.test"}]
    assert [person["id"] for person in company_handlers._sorted_by_email(people)] == [3, 1, 2]
