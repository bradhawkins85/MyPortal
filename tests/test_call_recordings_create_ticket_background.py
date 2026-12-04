"""Creating a ticket from a call recording must not wait on the AI summary."""

import asyncio
from datetime import datetime

import pytest

from app.repositories import tickets as tickets_repo
from app.services import call_recordings as service
from app.services import tickets as tickets_service

RECORDING = {
    "id": 5,
    "transcription": "Caller: The printer is jammed again.",
    "caller_first_name": "Ann",
    "caller_last_name": "Lee",
    "phone_number": "0400000000",
    "call_date": datetime(2026, 1, 2, 3, 4, 5),
    "duration_seconds": 65,
}


@pytest.fixture
def env(monkeypatch):
    state: dict = {"tickets": {}, "updates": [], "replies": [], "links": []}
    gate = asyncio.Event()
    state["gate"] = gate

    async def get_recording(_rid):
        return dict(RECORDING)

    async def create_ticket(**kwargs):
        ticket = {"id": 77, "ticket_number": "T77", **kwargs}
        state["tickets"][77] = ticket
        return dict(ticket)

    async def resolve_status(value):
        return value or "new"

    async def get_ticket(tid):
        return dict(state["tickets"][tid]) if tid in state["tickets"] else None

    async def update_ticket(tid, **fields):
        state["updates"].append(fields)
        state["tickets"][tid].update(fields)
        return state["tickets"][tid]

    async def create_reply(**kwargs):
        state["replies"].append(kwargs)

    async def link(rid, tid):
        state["links"].append((rid, tid))

    async def summary(_text):
        await gate.wait()
        return "Printer jammed\nCaller wants it fixed today."

    async def allowed(_recording):
        return state.get("allowed", True)

    monkeypatch.setattr(service.call_recordings_repo, "get_call_recording_by_id", get_recording)
    monkeypatch.setattr(service.call_recordings_repo, "link_recording_to_ticket", link)
    monkeypatch.setattr(tickets_repo, "create_ticket", create_ticket)
    monkeypatch.setattr(tickets_service, "resolve_status_or_default", resolve_status)
    monkeypatch.setattr(tickets_repo, "get_ticket", get_ticket)
    monkeypatch.setattr(tickets_repo, "update_ticket", update_ticket)
    monkeypatch.setattr(tickets_repo, "create_reply", create_reply)
    monkeypatch.setattr(service, "summarize_transcription", summary)
    monkeypatch.setattr(service.ai_consent, "is_ai_allowed_for_call", allowed)

    async def call_contact(_recording):
        return state.get(
            "contact", {"requester_id": None, "requester_staff_id": None, "company_id": None}
        )

    monkeypatch.setattr(service, "_call_contact", call_contact)
    return state


async def _drain():
    await asyncio.gather(*list(service._BACKGROUND_TICKET_TASKS))


@pytest.mark.asyncio
async def test_ticket_is_created_before_ai_summary_finishes(env):
    ticket = await asyncio.wait_for(
        service.create_ticket_from_recording(5, company_id=3, user_id=1), timeout=1
    )

    assert ticket["id"] == 77
    assert ticket["ai_summary_pending"] is True
    assert env["links"] == [(5, 77)]
    assert len(env["replies"]) == 1
    assert service._TICKET_SUMMARY_PENDING in env["tickets"][77]["description"]
    assert env["updates"] == []

    env["gate"].set()
    await _drain()

    stored = env["tickets"][77]
    assert stored["subject"] == "Printer jammed"
    assert "Caller wants it fixed today." in stored["description"]
    assert service._TICKET_SUMMARY_PENDING not in stored["description"]


@pytest.mark.asyncio
async def test_background_summary_keeps_an_edited_subject(env):
    await service.create_ticket_from_recording(5, company_id=3, user_id=1)
    env["tickets"][77]["subject"] = "Edited by technician"

    env["gate"].set()
    await _drain()

    assert env["tickets"][77]["subject"] == "Edited by technician"
    assert "Printer jammed" in env["tickets"][77]["description"]


@pytest.mark.asyncio
async def test_opted_out_call_needs_no_background_summary(env):
    env["allowed"] = False

    ticket = await service.create_ticket_from_recording(5, company_id=3, user_id=1)

    assert ticket["ai_summary_pending"] is False
    assert not service._BACKGROUND_TICKET_TASKS
    assert service._SUMMARY_FALLBACK_LABEL in env["tickets"][77]["description"]


@pytest.mark.asyncio
async def test_background_summary_failure_leaves_ticket_intact(env, monkeypatch):
    async def boom(_text):
        raise RuntimeError("AI down")

    monkeypatch.setattr(service, "summarize_transcription", boom)

    await service.create_ticket_from_recording(5, company_id=3, user_id=1)
    await _drain()

    assert env["updates"] == []
    assert env["tickets"][77]["id"] == 77


@pytest.mark.asyncio
async def test_recording_ticket_uses_configured_default_status(env):
    env["allowed"] = False
    await service.create_ticket_from_recording(5, company_id=3, user_id=1)
    assert env["tickets"][77]["status"] == "new"


@pytest.mark.asyncio
async def test_requester_is_the_caller_matched_by_phone_not_the_technician(env):
    env["contact"] = {"requester_id": 42, "requester_staff_id": 9, "company_id": 3}

    await service.create_ticket_from_recording(5, company_id=3, user_id=1)
    await _drain_after_release(env)

    ticket = env["tickets"][77]
    assert ticket["requester_id"] == 42
    assert ticket["requester_staff_id"] == 9
    assert ticket["company_id"] == 3
    assert env["replies"][0]["author_id"] == 1


@pytest.mark.asyncio
async def test_unmatched_caller_leaves_requester_empty(env):
    await service.create_ticket_from_recording(5, company_id=3, user_id=1)
    await _drain_after_release(env)

    ticket = env["tickets"][77]
    assert ticket["requester_id"] is None
    assert ticket["requester_staff_id"] is None


@pytest.mark.asyncio
async def test_caller_from_another_company_is_not_used_as_requester(env):
    env["contact"] = {"requester_id": 42, "requester_staff_id": 9, "company_id": 8}

    await service.create_ticket_from_recording(5, company_id=3, user_id=1)
    await _drain_after_release(env)

    ticket = env["tickets"][77]
    assert ticket["company_id"] == 3
    assert ticket["requester_id"] is None
    assert ticket["requester_staff_id"] is None


async def _drain_after_release(env):
    env["gate"].set()
    await _drain()
