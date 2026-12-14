"""Moving conversation entries and call recordings to an existing ticket."""
from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.repositories import call_recordings as call_recordings_repo
from app.repositories import tickets as tickets_repo
from app.schemas.tickets import TicketMoveEntriesRequest
from app.services import tickets as tickets_service


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def move_calls(monkeypatch):
    calls: dict = {}
    tickets = {
        1: {"id": 1, "ticket_number": "1"},
        2: {"id": 2, "ticket_number": "2"},
        3: {"id": 3, "merged_into_ticket_id": 2},
    }

    async def fake_get_ticket(ticket_id):
        return tickets.get(int(ticket_id))

    async def fake_move(**kwargs):
        calls["move"] = kwargs
        return {"id": 1}, {"id": 2}, len(kwargs["reply_ids"]), len(kwargs["call_recording_ids"])

    async def fake_validate(reply_ids, ticket_id):
        calls["validated"] = (list(reply_ids), ticket_id)
        return True, None

    async def fake_summaries(ticket_id, refs):
        return [55] if "call-recording:7" in refs else []

    async def fake_recording(recording_id):
        return {"id": recording_id, "linked_ticket_id": 1 if recording_id == 7 else 99}

    async def record_event(*args, **kwargs):
        calls.setdefault("events", []).append(kwargs.get("ticket_id", args[0] if args else None))

    monkeypatch.setattr(tickets_repo, "get_ticket", fake_get_ticket)
    monkeypatch.setattr(tickets_repo, "move_entries_to_existing_ticket", fake_move)
    monkeypatch.setattr(tickets_repo, "validate_replies_belong_to_ticket", fake_validate)
    monkeypatch.setattr(tickets_repo, "list_reply_ids_by_external_references", fake_summaries)
    monkeypatch.setattr(call_recordings_repo, "get_call_recording_by_id", fake_recording)
    monkeypatch.setattr(tickets_service, "emit_ticket_updated_event", record_event)
    monkeypatch.setattr(tickets_service, "broadcast_ticket_event", record_event)
    return calls


@pytest.mark.anyio
async def test_move_sends_replies_and_recording_summary_to_target(move_calls):
    await tickets_service.move_entries_to_ticket(1, 2, [10], call_recording_ids=[7])

    assert move_calls["validated"] == ([10], 1)
    assert move_calls["move"] == {
        "source_ticket_id": 1,
        "target_ticket_id": 2,
        "reply_ids": [10, 55],
        "call_recording_ids": [7],
    }
    assert set(move_calls["events"]) == {1, 2}


@pytest.mark.anyio
async def test_move_rejects_same_ticket(move_calls):
    with pytest.raises(ValueError):
        await tickets_service.move_entries_to_ticket(1, 1, [10])
    assert "move" not in move_calls


@pytest.mark.anyio
async def test_move_rejects_missing_target(move_calls):
    with pytest.raises(ValueError):
        await tickets_service.move_entries_to_ticket(1, 404, [10])
    assert "move" not in move_calls


@pytest.mark.anyio
async def test_move_rejects_merged_target(move_calls):
    with pytest.raises(ValueError, match="merged"):
        await tickets_service.move_entries_to_ticket(1, 3, [10])
    assert "move" not in move_calls


@pytest.mark.anyio
async def test_move_rejects_recording_from_other_ticket(move_calls):
    with pytest.raises(ValueError):
        await tickets_service.move_entries_to_ticket(1, 2, [], call_recording_ids=[8])
    assert "move" not in move_calls


@pytest.mark.anyio
async def test_move_requires_a_selection(move_calls):
    with pytest.raises(ValueError):
        await tickets_service.move_entries_to_ticket(1, 2, [])


def test_move_request_requires_some_selection():
    with pytest.raises(ValidationError):
        TicketMoveEntriesRequest(target_ticket_id=2)
    payload = TicketMoveEntriesRequest(target_ticket_id=2, call_recording_ids=[7])
    assert payload.reply_ids == []


@pytest.mark.anyio
async def test_repository_move_adds_notes_to_both_tickets(monkeypatch):
    notes: list[dict] = []
    moved: dict = {}

    async def fake_get_ticket(ticket_id):
        return {"id": ticket_id, "ticket_number": f"T{ticket_id}"}

    async def fake_move_replies(reply_ids, target_ticket_id):
        moved["replies"] = (list(reply_ids), target_ticket_id)
        return 2

    async def fake_move_recordings(recording_ids, source_ticket_id, target_ticket_id):
        moved["recordings"] = (list(recording_ids), source_ticket_id, target_ticket_id)
        return 1

    async def fake_create_reply(**kwargs):
        notes.append(kwargs)
        return kwargs

    monkeypatch.setattr(tickets_repo, "get_ticket", fake_get_ticket)
    monkeypatch.setattr(tickets_repo, "move_replies_to_ticket", fake_move_replies)
    monkeypatch.setattr(tickets_repo, "move_call_recordings_to_ticket", fake_move_recordings)
    monkeypatch.setattr(tickets_repo, "create_reply", fake_create_reply)

    source, target, reply_count, recording_count = await tickets_repo.move_entries_to_existing_ticket(
        source_ticket_id=1, target_ticket_id=2, reply_ids=[10, 55], call_recording_ids=[7]
    )

    assert (reply_count, recording_count) == (2, 1)
    assert moved == {"replies": ([10, 55], 2), "recordings": ([7], 1, 2)}
    assert [(n["ticket_id"], n["body"], n["is_internal"]) for n in notes] == [
        (1, "Moved 2 conversation entries and 1 call recording to ticket #T2.", True),
        (2, "Moved 2 conversation entries and 1 call recording from ticket #T1.", True),
    ]
    assert source["id"] == 1 and target["id"] == 2


@pytest.mark.anyio
async def test_move_route_audits_both_tickets(monkeypatch):
    from app.api.routes import tickets as tickets_routes

    audits: list[dict] = []

    async def fake_get_ticket(ticket_id):
        return {
            "id": ticket_id,
            "subject": f"Ticket {ticket_id}",
            "status": "open",
            "requester_id": None,
            "closed_at": None,
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
        }

    async def fake_move(**kwargs):
        return (
            await fake_get_ticket(kwargs["source_ticket_id"]),
            await fake_get_ticket(kwargs["target_ticket_id"]),
            1,
            0,
        )

    async def fake_record(**kwargs):
        audits.append(kwargs)

    monkeypatch.setattr(tickets_routes.tickets_repo, "get_ticket", fake_get_ticket)
    monkeypatch.setattr(tickets_routes.tickets_service, "move_entries_to_ticket", fake_move)
    monkeypatch.setattr(tickets_routes.audit_service, "record", fake_record)

    response = await tickets_routes.move_ticket_entries(
        1,
        TicketMoveEntriesRequest(target_ticket_id=2, reply_ids=[10]),
        request=None,
        current_user={"id": 5},
    )

    assert response.source_ticket.id == 1
    assert response.target_ticket.id == 2
    assert response.moved_reply_count == 1
    assert [(a["action"], a["entity_id"]) for a in audits] == [
        ("ticket.entries_moved_out", 1),
        ("ticket.entries_moved_in", 2),
    ]


@pytest.mark.anyio
async def test_move_route_returns_404_for_missing_target(monkeypatch):
    from fastapi import HTTPException

    from app.api.routes import tickets as tickets_routes

    async def fake_get_ticket(ticket_id):
        return {"id": 1, "subject": "One", "status": "open"} if ticket_id == 1 else None

    monkeypatch.setattr(tickets_routes.tickets_repo, "get_ticket", fake_get_ticket)

    with pytest.raises(HTTPException) as excinfo:
        await tickets_routes.move_ticket_entries(
            1,
            TicketMoveEntriesRequest(target_ticket_id=99, reply_ids=[10]),
            request=None,
            current_user={"id": 5},
        )
    assert excinfo.value.status_code == 404
