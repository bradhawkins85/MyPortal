"""The "Ticket assigned" automation trigger."""

from __future__ import annotations

import re
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.services import tickets

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def events(monkeypatch):
    sent = []

    async def handle(name, context):
        sent.append((name, context))
        return []

    stored = {"id": 7, "subject": "Printer", "assigned_user_id": 9, "requester_id": 3}
    monkeypatch.setattr(tickets.automations_service, "handle_event", handle)
    monkeypatch.setattr(tickets.tickets_repo, "get_ticket", AsyncMock(return_value=stored))
    monkeypatch.setattr(tickets, "_remove_assigned_user_from_watchers", AsyncMock())
    monkeypatch.setattr(tickets, "_enrich_ticket_context", AsyncMock(side_effect=lambda ticket: dict(ticket)))
    return sent


async def test_giving_a_ticket_to_someone_sends_the_event(events):
    actor = {"id": 4, "email": "sam@example.test", "first_name": "Sam", "last_name": "Lee"}
    await tickets.emit_ticket_assigned_event(7, before=None, after=9, actor_type="technician", actor=actor)
    [(name, context)] = events
    assert name == "tickets.assigned"
    assert context["ticket"]["assigned_user_id"] == 9
    assert context["ticket_update"]["actor_type"] == "technician"
    assert context["ticket_update"]["actor_user_id"] == 4


async def test_passing_a_ticket_on_sends_the_event(events):
    await tickets.emit_ticket_assigned_event(7, before=4, after=9, actor_type="automation")
    assert [name for name, _ in events] == ["tickets.assigned"]


@pytest.mark.parametrize(("before", "after"), [(9, 9), ("9", 9), (9, None), (None, None), (None, "")])
async def test_no_event_when_nobody_new_has_the_ticket(events, before, after):
    await tickets.emit_ticket_assigned_event(7, before=before, after=after)
    assert events == []


@pytest.mark.parametrize(("assignee", "expected"), [
    (9, ["tickets.created", "tickets.assigned"]), (None, ["tickets.created"]),
])
async def test_a_ticket_created_for_someone_is_assigned_too(events, assignee, expected):
    await tickets._run_ticket_created_automations({"id": 7, "assigned_user_id": assignee, "requester_id": 3})
    assert [name for name, _ in events] == expected


async def test_every_way_to_assign_a_ticket_sends_the_event():
    """New code that gives a ticket to someone must announce it too."""

    root = Path(__file__).resolve().parent.parent / "app"
    assigning = re.compile(
        r"tickets_repo(?:\(\))?\.update_ticket\([^)]*assigned_user_id"
        r"|(?:update|updates|update_fields|after)\[\"assigned_user_id\"\] ="
        r"|\"assigned_user_id\": assigned_user_id,\n\s+\"company_id\": company_id,\n\s+\"category\""
    )
    files = {path for path in root.rglob("*.py") if assigning.search(path.read_text(encoding="utf-8"))}
    files.add(root / "api/routes/tickets.py")
    assert len(files) >= 7
    assert [str(path) for path in files if "emit_ticket_assigned_event(" not in path.read_text(encoding="utf-8")] == []
