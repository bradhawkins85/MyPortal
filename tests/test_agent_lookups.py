"""Live figures the Agent looks up instead of guessing from indexed text."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from app.services import agent_lookups

NOW = datetime.now(timezone.utc).replace(tzinfo=None)


def _ago(days: float) -> str:
    return (NOW - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")


@pytest.fixture
def env(monkeypatch):
    from app.services import modules as modules_service

    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE companies (id INTEGER PRIMARY KEY, name TEXT);
        CREATE TABLE tickets (id INTEGER PRIMARY KEY, ticket_number TEXT, company_id INTEGER, requester_id INTEGER,
            requester_staff_id INTEGER, assigned_user_id INTEGER, subject TEXT, status TEXT, priority TEXT,
            created_at TEXT, updated_at TEXT, closed_at TEXT, merged_into_ticket_id INTEGER);
        CREATE TABLE ticket_watchers (ticket_id INTEGER, user_id INTEGER);
        CREATE TABLE assets (id INTEGER PRIMARY KEY, company_id INTEGER, name TEXT, type TEXT, os_name TEXT,
            last_sync TEXT, warranty_end_date TEXT, archived_at TEXT, customer_visible INTEGER DEFAULT 1);
        INSERT INTO companies VALUES (1, 'Acme Dental'), (2, 'Beta Legal'), (3, 'Beta Plumbing');
        INSERT INTO ticket_watchers VALUES (4, 50);
        """
    )
    tickets = [
        (1, 1, 50, 8, "Printer offline", "open", "high", _ago(9), None),
        (2, 1, 51, None, "VPN drops", "open", "normal", _ago(2), None),
        (3, 2, 52, 8, "New laptop", "closed", "normal", _ago(20), _ago(1)),
        (4, 2, 53, 9, "Mailbox full", "open", "urgent", _ago(1), None),
        (5, 1, 99, 8, "Private matter", "open", "low", _ago(1), None),
    ]
    for tid, company, requester, tech, subject, status, priority, created, closed in tickets:
        conn.execute(
            "INSERT INTO tickets VALUES (?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, NULL)",
            (tid, str(tid), company, requester, tech, subject, status, priority, created, created, closed),
        )
    for aid, company, name, os_name, seen, warranty, visible in [
        (1, 1, "ACME-PC1", "Windows 10 Pro", _ago(0), _ago(-20)[:10], 1),
        (2, 1, "ACME-PC2", "Windows 11 Pro", _ago(40), _ago(-400)[:10], 1),
        (3, 2, "BETA-SRV", "Windows Server 2016", _ago(0), None, 1),
        (4, 1, "ACME-HIDDEN", "Windows 10 Pro", _ago(0), None, 0),
    ]:
        conn.execute("INSERT INTO assets VALUES (?, ?, ?, 'Computer', ?, ?, ?, NULL, ?)",
                     (aid, company, name, os_name, seen, warranty, visible))

    async def fetch_all(sql, params=()):
        return [dict(row) for row in conn.execute(sql.replace("%s", "?"), tuple(params or ()))]

    async def fetch_one(sql, params=()):
        rows = await fetch_all(sql, params)
        return rows[0] if rows else None

    monkeypatch.setattr(agent_lookups.db, "fetch_all", fetch_all)
    monkeypatch.setattr(agent_lookups.db, "fetch_one", fetch_one)
    state = {"answer": {"lookups": []}, "prompts": [], "technician": True}

    async def trigger(slug, payload, *, background=True, on_complete=None):
        state["prompts"].append(payload)
        return {"status": "succeeded", "response": {"response": json.dumps(state["answer"])}}

    monkeypatch.setattr(modules_service, "trigger_module", trigger)
    monkeypatch.setattr(agent_lookups, "is_staff", AsyncMock(side_effect=lambda user: state["technician"]))

    async def allowed(ticket):
        return ticket.get("requester_id") != 99

    monkeypatch.setattr(agent_lookups.ai_consent, "is_ai_allowed_for_ticket", allowed)
    monkeypatch.setattr(agent_lookups.backup_jobs_service, "list_jobs_with_latest", AsyncMock(return_value=[
        {"id": 1, "company_id": 1, "name": "Nightly", "latest_status": "fail"},
        {"id": 2, "company_id": 1, "name": "Weekly", "latest_status": "pass"},
    ]))
    return state


def lookup(**values):
    return {**{name: None for name in agent_lookups.FIELDS}, **values}


TECH = {"id": 8, "is_super_admin": False}
CUSTOMER = {"id": 50, "is_super_admin": False}
MANAGER = [{"company_id": 1, "can_manage_assets": 1}]


async def _run(state, *lookups, user=TECH, memberships=(), query="how many open tickets are there?"):
    state["answer"] = {"lookups": list(lookups)}
    return await agent_lookups.run(query, user, memberships=memberships)


@pytest.mark.anyio
async def test_ordinary_questions_never_ask_the_model(env):
    assert await agent_lookups.run("why does the VPN drop after sleep?", TECH, memberships=[]) == []
    assert env["prompts"] == []


@pytest.mark.anyio
async def test_technician_counts_open_tickets_for_a_named_company(env):
    [found] = await _run(env, lookup(type="tickets", status="open", company="acme"))
    assert "3 tickets" in found["excerpt"]
    assert "Acme Dental" in found["title"]
    assert "Printer offline" in found["excerpt"] and "Mailbox full" not in found["excerpt"]
    # The requester opted out of AI: counted, never named.
    assert "Private matter" not in found["excerpt"]
    assert {record["source_id"] for record in found["records"]} == {1, 2}
    assert env["prompts"][0]["usage_feature"] == "agent_lookups"


@pytest.mark.anyio
async def test_filters_for_assignee_priority_and_age(env):
    [mine, unassigned, old] = await _run(
        env,
        lookup(type="tickets", status="open", assigned="me"),
        lookup(type="tickets", status="open", assigned="nobody"),
        lookup(type="tickets", status="open", older_than_days=5),
    )
    assert "2 tickets" in mine["excerpt"]
    assert "1 ticket" in unassigned["excerpt"] and "VPN drops" in unassigned["excerpt"]
    assert "1 ticket" in old["excerpt"] and "Printer offline" in old["excerpt"]


@pytest.mark.anyio
async def test_customers_only_see_their_own_and_watched_tickets(env):
    env["technician"] = False
    [found] = await _run(env, lookup(type="tickets", status="any"), user=CUSTOMER, memberships=MANAGER)
    assert "2 tickets" in found["excerpt"]
    assert {record["source_id"] for record in found["records"]} == {1, 4}


@pytest.mark.anyio
async def test_devices_need_the_asset_permission_and_hide_private_ones(env):
    env["technician"] = False
    windows10 = lookup(type="devices", operating_system="Windows 10")
    assert await _run(env, windows10, user=CUSTOMER, memberships=[{"company_id": 1}]) == []
    [found] = await _run(env, windows10, user=CUSTOMER, memberships=MANAGER)
    assert "1 device" in found["excerpt"]
    assert "ACME-PC1" in found["excerpt"] and "ACME-HIDDEN" not in found["excerpt"]


@pytest.mark.anyio
async def test_devices_by_last_seen_and_warranty(env):
    admin = {"id": 1, "is_super_admin": True}
    [unseen, warranty] = await _run(
        env,
        lookup(type="devices", not_seen_days=30),
        lookup(type="devices", warranty_within_days=60),
        user=admin,
    )
    assert "ACME-PC2" in unseen["excerpt"] and "ACME-PC1" not in unseen["excerpt"]
    assert "ACME-PC1" in warranty["excerpt"] and "ACME-PC2" not in warranty["excerpt"]


@pytest.mark.anyio
async def test_failed_backups(env):
    [found] = await _run(env, lookup(type="backups", failed_only=True), user={"id": 1, "is_super_admin": True})
    assert "1 backup job" in found["excerpt"] and "Nightly" in found["excerpt"] and "Weekly" not in found["excerpt"]


@pytest.mark.anyio
async def test_an_unknown_or_unclear_company_is_reported_not_guessed(env):
    [unclear] = await _run(env, lookup(type="tickets", status="open", company="beta"))
    assert "Beta Legal" in unclear["excerpt"] and "Beta Plumbing" in unclear["excerpt"]
    assert unclear["records"] == []
    env["technician"] = False
    [unknown] = await _run(env, lookup(type="tickets", company="Beta Legal"), user=CUSTOMER, memberships=MANAGER)
    # Not told whether a company they can't open exists.
    assert "Beta Legal" not in unknown["excerpt"]


@pytest.mark.anyio
async def test_a_bad_answer_or_failure_gives_no_figures(env):
    env["answer"] = {"lookups": [{"type": "drop_table"}]}
    assert await agent_lookups.run("how many open tickets?", TECH, memberships=[]) == []


def test_live_figures_can_be_cited():
    from app.services import agent, ai_citations

    label = agent._candidate_label({"source_type": "live_data", "source_id": "tickets-1"})
    assert label == "[Live:tickets-1]"
    assert ai_citations.check_citations(f"Three {label}.", {label}).cited == {label}
    assert ai_citations.check_citations("Three [Live:other].", {label}).removed == {"[Live:other]"}
