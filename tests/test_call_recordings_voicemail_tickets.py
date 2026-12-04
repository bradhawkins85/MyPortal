"""Voicemails from the Unifi Talk share become tickets when nothing matches."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.repositories import call_recordings as repo
from app.services import call_recordings as service

VOICEMAIL_PATH = "/rec/Unifi Talk/Office/2026-12/Voicemails/20261202_143409_61407638672_61756195185_f484a5.mp3"
CALL_PATH = "/rec/Unifi Talk/Office/2026-12/Calls/20261202_143202_61407638672_0004_51a7a4.mp3"


def _recording(**overrides):
    base = {
        "id": 7,
        "file_path": VOICEMAIL_PATH,
        "phone_number": "61407638672",
        "call_date": datetime(2026, 12, 2, 4, 34, 9, tzinfo=timezone.utc),
        "duration_seconds": 42,
        "transcription": "Hi, it's Sam. The printer is down again, please call me back.",
        "linked_ticket_id": None,
        "caller_staff_id": None,
    }
    base.update(overrides)
    return base


def test_is_voicemail_recording_uses_talk_folder():
    assert service.is_voicemail_recording({"file_path": VOICEMAIL_PATH})
    assert not service.is_voicemail_recording({"file_path": CALL_PATH})
    assert not service.is_voicemail_recording({"file_path": "/rec/Voicemails/a.mp3"})
    assert not service.is_voicemail_recording({})


@pytest.fixture
def voicemail_env(monkeypatch):
    state = {"recording": _recording(), "created": [], "match_results": [], "links": []}

    async def get_recording(_rid):
        return dict(state["recording"])

    async def lookup_staff(phone):
        state["looked_up"] = phone
        return state.get("staff_id")

    async def force_update(_rid, **updates):
        state["recording"].update(updates)
        if "caller_staff_id" in updates:
            state["recording"].update(caller_first_name="Sam", caller_last_name="Lee")

    async def link(rid, ticket_id):
        state["links"].append((rid, ticket_id))
        state["recording"]["linked_ticket_id"] = ticket_id

    async def set_result(rid, **kwargs):
        state["match_results"].append(kwargs)

    async def staff_company(_staff_id):
        return 3

    async def no_user(_phone):
        return None

    async def create_ticket(**kwargs):
        state["created"].append(kwargs)
        return {"id": 99, **kwargs}

    async def default_status(_value):
        return "open"

    async def summary(_text):
        return "Printer is down\nCaller wants a call back."

    async def allowed(_recording):
        return True

    from app.repositories import phone_contacts
    from app.services import tickets as tickets_service

    monkeypatch.setattr(service.call_recordings_repo, "get_call_recording_by_id", get_recording)
    monkeypatch.setattr(service.call_recordings_repo, "lookup_staff_contact_by_phone", lookup_staff)
    monkeypatch.setattr(service.call_recordings_repo, "force_update_call_recording", force_update)
    monkeypatch.setattr(service.call_recordings_repo, "link_recording_to_ticket", link)
    monkeypatch.setattr(service.call_recordings_repo, "set_ai_match_result", set_result)
    monkeypatch.setattr(service.call_recordings_repo, "get_staff_company_id", staff_company)
    monkeypatch.setattr(phone_contacts, "find_user_by_phone", no_user)
    monkeypatch.setattr(tickets_service, "create_ticket", create_ticket)
    monkeypatch.setattr(tickets_service, "resolve_status_or_default", default_status)
    monkeypatch.setattr(service, "summarize_transcription", summary)
    monkeypatch.setattr(service.ai_consent, "is_ai_allowed_for_call", allowed)
    return state


@pytest.mark.asyncio
async def test_voicemail_without_matching_ticket_creates_ticket_for_contact(monkeypatch, voicemail_env):
    voicemail_env["staff_id"] = 12

    async def no_match(rid, **_kwargs):
        return {"status": "no_candidates", "recording_id": rid}

    monkeypatch.setattr(service, "file_recording_to_open_ticket", no_match)
    monkeypatch.setenv("CALL_RECORDINGS_AI_TICKET_MATCHING", "true")

    result = await service.auto_file_recording(7)

    assert result["status"] == "ticket_created"
    assert result["ticket_id"] == 99
    assert voicemail_env["looked_up"] == "61407638672"
    assert voicemail_env["recording"]["caller_staff_id"] == 12
    created = voicemail_env["created"][0]
    assert created["requester_staff_id"] == 12
    assert created["company_id"] == 3
    assert created["subject"] == "Voicemail from Sam Lee: Printer is down"
    assert created["external_reference"] == "call-recording:7"
    assert "printer is down again" in created["description"]
    assert voicemail_env["links"] == [(7, 99)]
    assert voicemail_env["match_results"][-1]["status"] == "ticket_created"
    assert voicemail_env["match_results"][-1]["ticket_id"] == 99


@pytest.mark.asyncio
async def test_voicemail_from_unknown_caller_still_creates_ticket(monkeypatch, voicemail_env):
    monkeypatch.setenv("CALL_RECORDINGS_AI_TICKET_MATCHING", "false")

    result = await service.auto_file_recording(7)

    assert result["status"] == "ticket_created"
    created = voicemail_env["created"][0]
    assert created["requester_staff_id"] is None
    assert created["company_id"] is None
    assert created["subject"].startswith("Voicemail from +61407638672")
    assert "caller not found" in result["reason"]


@pytest.mark.asyncio
async def test_voicemail_filed_into_existing_ticket_creates_nothing(monkeypatch, voicemail_env):
    async def matched(rid, **_kwargs):
        voicemail_env["recording"]["linked_ticket_id"] = 50
        return {"status": "matched", "ticket_id": 50, "recording_id": rid}

    monkeypatch.setattr(service, "file_recording_to_open_ticket", matched)
    monkeypatch.setenv("CALL_RECORDINGS_AI_TICKET_MATCHING", "true")

    result = await service.auto_file_recording(7)

    assert result["status"] == "matched"
    assert voicemail_env["created"] == []


@pytest.mark.asyncio
async def test_regular_call_without_match_does_not_create_ticket(monkeypatch, voicemail_env):
    voicemail_env["recording"]["file_path"] = CALL_PATH

    async def no_match(rid, **_kwargs):
        return {"status": "no_match", "recording_id": rid}

    monkeypatch.setattr(service, "file_recording_to_open_ticket", no_match)
    monkeypatch.setenv("CALL_RECORDINGS_AI_TICKET_MATCHING", "true")

    result = await service.auto_file_recording(7)

    assert result["status"] == "no_match"
    assert voicemail_env["created"] == []


@pytest.mark.asyncio
async def test_already_linked_voicemail_is_not_ticketed_twice(voicemail_env):
    voicemail_env["recording"]["linked_ticket_id"] = 99
    result = await service.create_ticket_from_voicemail(7)
    assert result == {"status": "already_linked", "ticket_id": 99, "recording_id": 7}
    assert voicemail_env["created"] == []


@pytest.mark.asyncio
async def test_staff_contact_lookup_matches_landline_by_national_number(monkeypatch):
    from app.repositories import phone_contacts

    queries = []

    async def no_mobile(_phone):
        return None

    async def fetch_one(sql, params):
        queries.append((sql, params))
        return None

    async def fetch_all(sql, params):
        queries.append((sql, params))
        return [{"id": 21, "company_id": 3, "mobile_phone": None, "landline_phone": "(07)\u00a03763 8672"}]

    monkeypatch.setattr(repo, "lookup_staff_by_phone", no_mobile)
    monkeypatch.setattr(repo.db, "fetch_one", fetch_one)
    monkeypatch.setattr(phone_contacts.db, "fetch_all", fetch_all)

    assert await repo.lookup_staff_contact_by_phone("61737638672") == 21
    for sql, params in queries:
        assert "%s" in sql and "61737638672" not in sql
        assert sql.count("%s") == len(params)
