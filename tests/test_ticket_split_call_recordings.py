"""Splitting a ticket can move call recordings with their AI summary notes."""
from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.repositories import call_recordings as call_recordings_repo
from app.repositories import tickets as tickets_repo
from app.schemas.tickets import TicketSplitRequest
from app.services import tickets as tickets_service


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def split_calls(monkeypatch):
    calls: dict = {}

    async def fake_split(**kwargs):
        calls["split"] = kwargs
        return {"id": 1}, {"id": 2}, len(kwargs["reply_ids"])

    async def fake_validate(reply_ids, ticket_id):
        calls["validated"] = list(reply_ids)
        return True, None

    async def fake_summaries(ticket_id, refs):
        calls["summary_lookup"] = (ticket_id, list(refs))
        return [55] if "call-recording:7" in refs else []

    async def fake_recording(recording_id):
        return {"id": recording_id, "linked_ticket_id": 1 if recording_id == 7 else 99}

    async def noop(*args, **kwargs):
        return None

    monkeypatch.setattr(tickets_repo, "split_ticket", fake_split)
    monkeypatch.setattr(tickets_repo, "validate_replies_belong_to_ticket", fake_validate)
    monkeypatch.setattr(tickets_repo, "list_reply_ids_by_external_references", fake_summaries)
    monkeypatch.setattr(call_recordings_repo, "get_call_recording_by_id", fake_recording)
    monkeypatch.setattr(tickets_service, "emit_ticket_updated_event", noop)
    monkeypatch.setattr(tickets_service, "broadcast_ticket_event", noop)
    return calls


@pytest.mark.anyio
async def test_split_moves_recording_with_ai_summary_note(split_calls):
    await tickets_service.split_ticket(1, [], "Split", call_recording_ids=[7])

    assert split_calls["summary_lookup"] == (1, ["call-recording:7"])
    assert split_calls["split"]["reply_ids"] == [55]
    assert split_calls["split"]["call_recording_ids"] == [7]


@pytest.mark.anyio
async def test_split_does_not_duplicate_summary_already_selected(split_calls):
    await tickets_service.split_ticket(1, [55, 10], "Split", call_recording_ids=[7])

    assert split_calls["split"]["reply_ids"] == [55, 10]


@pytest.mark.anyio
async def test_split_rejects_recording_from_other_ticket(split_calls):
    with pytest.raises(ValueError):
        await tickets_service.split_ticket(1, [], "Split", call_recording_ids=[8])
    assert "split" not in split_calls


@pytest.mark.anyio
async def test_split_requires_a_selection(split_calls):
    with pytest.raises(ValueError):
        await tickets_service.split_ticket(1, [], "Split")


def test_split_request_accepts_recordings_only():
    payload = TicketSplitRequest(call_recording_ids=[7], new_subject="Split")
    assert payload.reply_ids == []


def test_split_request_requires_some_selection():
    with pytest.raises(ValidationError):
        TicketSplitRequest(new_subject="Split")


@pytest.mark.anyio
async def test_move_call_recordings_binds_values(monkeypatch):
    calls = []

    async def fake_rowcount(sql, params):
        calls.append((sql, params))
        return 1

    monkeypatch.setattr(tickets_repo.db, "execute_rowcount", fake_rowcount)
    moved = await tickets_repo.move_call_recordings_to_ticket([3, 4, 3], 1, 2)

    assert moved == 2
    assert [params for _, params in calls] == [(2, 3, 1), (2, 4, 1)]
    assert all(sql.count("%s") == 3 for sql, _ in calls)


@pytest.mark.anyio
async def test_summary_lookup_filters_by_reference(monkeypatch):
    async def fake_fetch_all(sql, params):
        assert params == (1,)
        return [
            {"id": 5, "external_reference": "call-recording:7"},
            {"id": 6, "external_reference": "call-recording:70"},
            {"id": 9, "external_reference": "split:3"},
        ]

    monkeypatch.setattr(tickets_repo.db, "fetch_all", fake_fetch_all)
    ids = await tickets_repo.list_reply_ids_by_external_references(1, ["call-recording:7"])

    assert ids == [5]
