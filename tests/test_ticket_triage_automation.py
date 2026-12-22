"""Triage results for automations, applying them automatically, and who gets the ticket."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.core.database import Database
from app.repositories import ai_options as options_repo
from app.services import ai_options, automations, ticket_triage

pytestmark = pytest.mark.anyio
NOW = datetime(2026, 12, 21, 3, 0)
TICKET = {"id": 7, "company_id": 3, "subject": "Outlook", "category": None, "priority": "normal",
          "assigned_user_id": None, "status": "open"}
SUGGESTION = {"ticket_id": 7, "status": "pending", "category": "Email", "priority": "high", "confidence": "high",
              "assignee_user_id": 9, "missing_info": []}


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def options(monkeypatch):
    connection = sqlite3.connect(":memory:", check_same_thread=False)
    connection.row_factory = sqlite3.Row
    script = Path("migrations/665_ai_options.sql").read_text()
    connection.execute("CREATE TABLE ticket_triage_suggestions (ticket_id INT PRIMARY KEY)")
    adapted = Database()._adapt_sql_for_sqlite(script)
    connection.executescript(adapted.replace("ADD COLUMN IF NOT EXISTS", "ADD COLUMN"))

    async def fetch_all(query, params=()):
        return [dict(r) for r in connection.execute(query, params).fetchall()]

    async def fetch_one(query, params=()):
        return next(iter(await fetch_all(query, params)), None)

    async def execute(query, params=()):
        connection.execute(query, params)

    for name, function in (("fetch_all", fetch_all), ("fetch_one", fetch_one), ("execute", execute)):
        monkeypatch.setattr(options_repo.db, name, function)
    ai_options.forget_cached()
    yield connection
    ai_options.forget_cached()


async def test_options_start_off_and_keep_only_known_values(options):
    assert await ai_options.get("triage_auto_apply") == []
    await ai_options.save({"triage_auto_apply": ["priority", "status"], "made_up": True}, user_id=1)
    assert await ai_options.get("triage_auto_apply") == ["priority"]
    assert await ai_options.get("triage_auto_apply") == ["priority"]
    await ai_options.save({"triage_auto_apply": []}, user_id=1)
    assert await ai_options.get("triage_auto_apply") == []


async def test_an_unreadable_option_is_its_default(options):
    options.execute("INSERT INTO ai_options VALUES ('triage_auto_apply', '{broken', NULL, '2026-01-01')")
    assert await ai_options.get("triage_auto_apply") == []


@pytest.fixture
def auto(monkeypatch):
    chosen = {"fields": ["category", "priority", "assignee"]}
    ticket, suggestion = dict(TICKET), dict(SUGGESTION)
    updates, recorded, events = [], [], []

    async def update(ticket_id, **values):
        updates.append(values)
        ticket.update(values)

    async def event(name, context):
        events.append((name, context))
        return []

    monkeypatch.setattr(ticket_triage.ai_options, "get", AsyncMock(side_effect=lambda key: chosen["fields"]))
    monkeypatch.setattr(ticket_triage.tickets_repo, "get_ticket", AsyncMock(side_effect=lambda tid: dict(ticket)))
    monkeypatch.setattr(ticket_triage.tickets_repo, "update_ticket", update)
    monkeypatch.setattr(ticket_triage.triage_repo, "get", AsyncMock(side_effect=lambda tid: dict(suggestion)))
    monkeypatch.setattr(ticket_triage.triage_repo, "set_auto_applied", AsyncMock(side_effect=lambda tid, f: recorded.append(f)))
    monkeypatch.setattr(ticket_triage.membership_repo, "user_has_role_permission", AsyncMock(return_value=True))
    monkeypatch.setattr(ticket_triage.audit_service, "log_action", AsyncMock())
    monkeypatch.setattr(ticket_triage, "triage_ticket", AsyncMock(side_effect=lambda tid: dict(suggestion)))
    service = ticket_triage._tickets_service()
    monkeypatch.setattr(service, "emit_ticket_details_updated_event", AsyncMock())
    monkeypatch.setattr(service, "broadcast_ticket_event", AsyncMock())
    monkeypatch.setattr(service, "_remove_assigned_user_from_watchers", AsyncMock())
    monkeypatch.setattr(service, "_enrich_ticket_context", AsyncMock(side_effect=lambda t: dict(t)))
    monkeypatch.setattr(service.automations_service, "handle_event", event)
    return {"chosen": chosen, "ticket": ticket, "suggestion": suggestion, "updates": updates,
            "recorded": recorded, "events": events}


async def test_a_confident_triage_is_applied_and_announced(auto):
    await ticket_triage.triage_new_ticket(7)
    assert auto["updates"] == [{"category": "Email", "priority": "high", "assigned_user_id": 9}]
    assert auto["recorded"] == [["assignee", "category", "priority"]]
    ticket_triage.audit_service.log_action.assert_awaited_once()
    assert [name for name, _ in auto["events"]] == ["tickets.assigned", "tickets.triaged"]
    context = auto["events"][-1][1]
    triage = context["ticket"]["triage"]
    assert triage["category"] == "Email" and triage["confidence"] == "high"
    assert triage["applied"] == ["assignee", "category", "priority"]
    assert context["ticket"]["category"] == "Email"


async def test_nothing_is_applied_unless_switched_on(auto):
    auto["chosen"]["fields"] = []
    await ticket_triage.triage_new_ticket(7)
    assert auto["updates"] == []
    assert auto["events"][-1][0] == "tickets.triaged"


@pytest.mark.parametrize("confidence", ["medium", "low", None])
async def test_an_unsure_model_leaves_category_and_priority_for_a_person(auto, confidence):
    auto["suggestion"]["confidence"] = confidence
    await ticket_triage.triage_new_ticket(7)
    # The assignee comes from MyPortal's own figures, not the model.
    assert auto["updates"] == [{"assigned_user_id": 9}]


async def test_values_a_person_chose_are_never_replaced(auto):
    auto["ticket"].update(category="Printing", priority="urgent", assigned_user_id=4)
    await ticket_triage.triage_new_ticket(7)
    assert auto["updates"] == []


async def test_a_failed_triage_is_not_announced(auto):
    auto["suggestion"]["status"] = "failed"
    await ticket_triage.triage_new_ticket(7)
    assert auto["events"] == [] and auto["updates"] == []


def test_the_event_can_start_an_automation():
    assert {"value": "tickets.triaged", "label": "Ticket triaged by AI"} in automations.list_trigger_events()


@pytest.fixture
def people(monkeypatch):
    state = {"category": [], "company": [], "open": {}, "away": set(), "on_call": None, "all": [1, 2, 3]}
    names = {1: "Ann", 2: "Bo", 3: "Cy"}
    repo = ticket_triage.triage_repo
    monkeypatch.setattr(repo, "resolvers_for_category", AsyncMock(side_effect=lambda *a, **k: state["category"]))
    monkeypatch.setattr(repo, "resolvers_for_company", AsyncMock(side_effect=lambda *a, **k: state["company"]))
    monkeypatch.setattr(repo, "open_ticket_count", AsyncMock(side_effect=lambda uid: state["open"].get(uid, 0)))
    monkeypatch.setattr(ticket_triage.membership_repo, "user_has_role_permission", AsyncMock(return_value=True))
    monkeypatch.setattr(ticket_triage.users_repo, "get_user_by_id", AsyncMock(side_effect=lambda uid: {"id": uid, "first_name": names[uid]}))
    monkeypatch.setattr(ticket_triage.technician_availability, "away", AsyncMock(side_effect=lambda ids: state["away"] & set(ids)))
    monkeypatch.setattr(ticket_triage.technician_availability, "on_call_out_of_hours", AsyncMock(side_effect=lambda cid: state["on_call"]))
    monkeypatch.setattr(ticket_triage.technician_availability, "everyone", AsyncMock(side_effect=lambda: list(state["all"])))
    return state


def _did(user_id, resolved):
    return {"user_id": user_id, "resolved": resolved}


async def test_someone_away_is_not_given_the_ticket(people):
    people["category"] = [_did(1, 9), _did(2, 4)]
    people["away"] = {1}
    assert (await ticket_triage.suggest_assignee(TICKET, "Email"))["user_id"] == 2


async def test_a_heavy_load_passes_the_ticket_to_the_next_person(people):
    people["category"] = [_did(1, 9), _did(2, 8)]
    people["open"] = {1: 30, 2: 3}
    assert (await ticket_triage.suggest_assignee(TICKET, "Email"))["user_id"] == 2


async def test_knowing_the_customer_counts_too(people):
    people["category"] = [_did(1, 5), _did(2, 5)]
    people["company"] = [_did(2, 10)]
    best = await ticket_triage.suggest_assignee(TICKET, "Email")
    assert best["user_id"] == 2 and "this company" in best["reason"]


async def test_out_of_hours_goes_to_whoever_is_on_call(people):
    people["category"] = [_did(1, 9)]
    people["on_call"] = 3
    best = await ticket_triage.suggest_assignee(TICKET, "Email")
    assert best["user_id"] == 3 and "On call" in best["reason"]


async def test_without_history_the_lightest_load_is_suggested(people):
    people["open"] = {1: 5, 2: 2, 3: 7}
    best = await ticket_triage.suggest_assignee(TICKET, None)
    assert best["user_id"] == 2 and "Fewest open tickets" in best["reason"]


async def test_who_counts_as_away(monkeypatch):
    from app.services import technician_availability as availability

    def block(user_id, start, end, show_as="busy"):
        return {"technician_user_id": user_id, "starts_at": NOW + timedelta(hours=start),
                "ends_at": NOW + timedelta(hours=end), "show_as": show_as}

    monkeypatch.setattr(availability.appointments_repo, "list_busy_between", AsyncMock(return_value=[
        block(1, -1, 8), block(2, 0, 1), block(3, -1, 1, "oof"), block(4, -1, 2), ]))
    monkeypatch.setattr(availability.appointments_repo, "list_between", AsyncMock(return_value=[
        {**block(4, 2, 5), "status": "scheduled"}, {**block(5, -1, 9), "status": "cancelled"}]))
    assert await availability.away([1, 2, 3, 4, 5], now=NOW.replace(tzinfo=timezone.utc)) == {1, 3, 4}


async def test_unreadable_calendars_leave_everyone_available(monkeypatch):
    from app.services import technician_availability as availability

    monkeypatch.setattr(availability.appointments_repo, "list_busy_between", AsyncMock(side_effect=RuntimeError("db")))
    assert await availability.away([1]) == set()
