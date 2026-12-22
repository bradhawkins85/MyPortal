"""The "Ticket closed" automation trigger."""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services import tickets

pytestmark = pytest.mark.anyio

ROOT = Path(__file__).resolve().parent.parent
STATUSES = [
    SimpleNamespace(tech_status=slug, public_status=public)
    for slug, public in [("open", "Open"), ("resolved", "Resolved"), ("closed", "Closed"), ("invoiced", "Closed")]
]


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def events(monkeypatch):
    sent = []

    async def handle(name, context):
        sent.append((name, context))
        return []

    monkeypatch.setattr(tickets.automations_service, "handle_event", handle)
    monkeypatch.setattr(tickets, "list_status_definitions", AsyncMock(return_value=STATUSES))
    monkeypatch.setattr(tickets.tickets_repo, "get_ticket", AsyncMock(return_value={"id": 7, "status": "closed"}))
    monkeypatch.setattr(tickets, "_remove_assigned_user_from_watchers", AsyncMock())
    monkeypatch.setattr(tickets, "_enrich_ticket_context", AsyncMock(side_effect=lambda ticket: dict(ticket)))
    return sent


@pytest.mark.parametrize(("before", "after"), [
    ("open", "closed"), ("resolved", "closed"), ("open", "invoiced"), ("Open", "Closed"), (None, "closed"),
])
async def test_closing_a_ticket_sends_the_event(events, before, after):
    await tickets.emit_ticket_closed_event(7, before=before, after=after, actor_type="technician", actor={"id": 4})
    [(name, context)] = events
    assert name == "tickets.closed"
    assert context["ticket"]["id"] == 7
    assert context["ticket_update"]["actor_type"] == "technician"


@pytest.mark.parametrize(("before", "after"), [
    ("closed", "closed"), ("closed", "invoiced"), ("invoiced", "closed"), ("closed", "open"),
    ("open", "resolved"), ("open", "open"), ("open", None), ("open", ""),
])
async def test_no_event_unless_an_open_ticket_becomes_closed(events, before, after):
    await tickets.emit_ticket_closed_event(7, before=before, after=after)
    assert events == []


async def test_a_failing_automation_does_not_undo_the_close(events, monkeypatch):
    monkeypatch.setattr(tickets.automations_service, "handle_event", AsyncMock(side_effect=RuntimeError("mail down")))
    await tickets.emit_ticket_closed_event(7, before="open", after="closed")


async def test_the_built_in_closed_status_works_when_the_status_list_cannot_be_read(events, monkeypatch):
    monkeypatch.setattr(tickets, "list_status_definitions", AsyncMock(side_effect=RuntimeError("database away")))
    await tickets.emit_ticket_closed_event(7, before="open", after="closed")
    assert [name for name, _ in events] == ["tickets.closed"]


async def test_the_ai_writer_offers_the_trigger():
    from app.services import automation_draft

    assert "tickets.closed" not in automation_draft._UNSENT_TRIGGERS


# Functions that change a ticket's status but never close it as part of day-to-day work.
NEVER_CLOSES = {
    ("app/services/customer_booking.py", "_set_ticket_status"),  # refuses closed statuses
    ("app/features/receive_sms/routes.py", "file_inbound_sms"),  # only reopens
}


def _status_changers():
    """Functions that set a ticket's status, and whether each announces a close."""

    for path in sorted((ROOT / "app").rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        if path.name == "tickets.py" and path.parent.name == "repositories":
            continue
        if "update_ticket(" not in source and "_status(" not in source:
            continue
        for node in ast.walk(ast.parse(source)):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            calls = [call for call in ast.walk(node) if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)]
            names = {call.func.attr for call in calls}
            body = ast.get_source_segment(source, node) or ""
            sets_status = bool(names & {"set_ticket_status", "set_tickets_status"}) or any(
                call.func.attr == "update_ticket"
                and any(
                    keyword.arg == "status"
                    or (keyword.arg is None and ('["status"] =' in body or 'fields["status"]' in body))
                    for keyword in call.keywords
                )
                for call in calls
            )
            if sets_status:
                yield path.relative_to(ROOT).as_posix(), node.name, "emit_ticket_closed_event" in names


async def test_every_way_to_close_a_ticket_sends_the_event():
    """New code that changes a ticket's status must announce a close too."""

    found = list(_status_changers())
    assert len(found) >= 15
    silent = {(path, name) for path, name, announces in found if not announces}
    assert silent == NEVER_CLOSES


@pytest.fixture
def closes(monkeypatch):
    seen = []

    async def record(ticket, *, before, after, actor_type=None, actor=None):
        seen.append((ticket, before, after))

    monkeypatch.setattr(tickets, "emit_ticket_closed_event", record)
    return seen


async def test_a_voice_monitor_recovery_announces_the_close(closes, monkeypatch):
    from app.services.voice_monitor import incidents

    monkeypatch.setattr(incidents.voice_monitor_repo, "get_attempt",
                        AsyncMock(return_value={"id": 1, "endpoint_id": 2, "outcome_status": "passed"}))
    monkeypatch.setattr(incidents.voice_monitor_repo, "get_endpoint", AsyncMock(return_value={"id": 2}))
    monkeypatch.setattr(incidents.voice_monitor_repo, "recover_incident", AsyncMock(return_value={"ticket_id": 7}))
    monkeypatch.setattr(incidents.tickets_repo, "get_ticket", AsyncMock(return_value={"id": 7, "status": "open"}))
    monkeypatch.setattr(incidents.tickets_repo, "update_ticket", AsyncMock())
    assert await incidents.handle_attempt_result(3, 1) == 7
    assert closes == [(7, "open", "closed")]


async def test_a_successful_rmm_script_announces_the_close(closes, monkeypatch):
    from app.repositories import tickets as tickets_repo
    from app.services import rmm_ticket_scripts

    monkeypatch.setattr(rmm_ticket_scripts.rmm_repo, "ticket_batch_statuses", AsyncMock(return_value=["completed"]))
    monkeypatch.setattr(tickets_repo, "get_ticket", AsyncMock(return_value={"id": 7, "status": "open"}))
    monkeypatch.setattr(tickets_repo, "update_ticket", AsyncMock())
    await rmm_ticket_scripts._apply_success_status({"success_status": "closed", "batch_id": "b", "ticket_id": 7})
    assert closes == [(7, "open", "closed")]


async def test_billing_goes_on_when_the_old_status_cannot_be_read(events, monkeypatch):
    from app.services import xero

    monkeypatch.setattr(xero.tickets_repo, "get_ticket", AsyncMock(return_value={"status": "resolved"}))
    assert await xero.ticket_status_before_invoicing(7, "closed") == "resolved"
    monkeypatch.setattr(xero.tickets_repo, "get_ticket", AsyncMock(side_effect=RuntimeError("database away")))
    before = await xero.ticket_status_before_invoicing(7, "closed")
    await tickets.emit_ticket_closed_event(7, before=before, after="closed")
    assert events == []
