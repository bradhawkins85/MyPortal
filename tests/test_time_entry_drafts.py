"""Drafting a billable time entry from a technician's ticket activity."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.features.tickets import admin_routes
from app.services import time_entry_drafts as drafts

TICKET = {"id": 7, "company_id": 3, "subject": "Printer offline"}


def _at(hour, minute=0):
    return datetime(2026, 11, 30, hour, minute, tzinfo=timezone.utc)


REPLIES = [
    {"id": 1, "author_id": 4, "body": "Earlier work", "minutes_spent": 30, "created_at": _at(9)},
    {"id": 2, "author_id": 5, "body": "Someone else", "minutes_spent": None, "created_at": _at(10)},
    {"id": 3, "author_id": 4, "body": "Restarted the print spooler", "minutes_spent": None,
     "is_internal": True, "created_at": _at(11)},
    {"id": 4, "author_id": 4, "body": "Reinstalled the driver; test page printed", "minutes_spent": 0,
     "created_at": _at(11, 30)},
]


def test_activity_is_mine_since_my_last_logged_time():
    activity, cutoff = drafts.activity_since_last_entry(REPLIES, 4)
    assert [reply["id"] for reply in activity] == [3, 4]
    assert cutoff == _at(9)


def test_open_minutes_counts_only_after_cutoff():
    clocks = [
        {"started_at": _at(8), "last_seen_at": _at(8, 50), "ended_at": _at(8, 50)},
        {"started_at": _at(8, 50), "last_seen_at": _at(9, 20), "ended_at": None},
        {"started_at": _at(11), "last_seen_at": _at(11, 25), "ended_at": _at(11, 25)},
    ]
    assert drafts.open_minutes(clocks, _at(9)) == 45


def test_round_minutes_clamps_and_rounds_up_to_five():
    assert drafts.round_minutes(1) == 5
    assert drafts.round_minutes(12) == 15
    assert drafts.round_minutes(9999) == 480


def test_parse_draft_maps_labour_type_and_rejects_invented_ones():
    labour = {"Remote support": {"id": 2, "name": "Remote support"}}
    parsed = drafts.parse_draft(
        '{"note": "Restarted the print spooler and reinstalled the driver.", "minutes": 22, "labour_type": "remote support"}',
        labour,
    )
    assert parsed == {"note": "Restarted the print spooler and reinstalled the driver.", "minutes": 25,
                      "labour_type_id": 2, "labour_type_name": "Remote support"}
    with pytest.raises(ValueError):
        drafts.parse_draft('{"note": "x", "minutes": 10, "labour_type": "Onsite"}', labour)
    with pytest.raises(ValueError):
        drafts.parse_draft('{"note": "x", "minutes": "ten", "labour_type": null}', labour)


@pytest.fixture
def service(monkeypatch):
    from app.services import modules as modules_service

    calls = []

    async def trigger(slug, payload, *, background=True, on_complete=None):
        calls.append(payload)
        return {"status": "succeeded", "model": "m", "response": {"response": json.dumps(
            {"note": "Restarted the print spooler and reinstalled the printer driver.", "minutes": 90,
             "labour_type": "Remote support"})}}

    monkeypatch.setattr(modules_service, "trigger_module", trigger)
    monkeypatch.setattr(drafts.ai_consent, "is_ai_allowed_for_ticket", AsyncMock(return_value=True))
    monkeypatch.setattr(drafts.tickets_repo, "list_replies", AsyncMock(return_value=REPLIES))
    monkeypatch.setattr(drafts.clocks_repo, "list_user_clocks", AsyncMock(return_value=[
        {"started_at": _at(10, 55), "last_seen_at": _at(11, 35), "ended_at": _at(11, 35)},
    ]))
    monkeypatch.setattr(drafts.labour_types_repo, "list_labour_types", AsyncMock(return_value=[
        {"id": 2, "name": "Remote support"}, {"id": 3, "name": "Onsite"},
    ]))
    monkeypatch.setattr(modules_service, "_ai_prompt_ticket_text", lambda value, limit: str(value or "")[:limit])
    return calls


@pytest.mark.anyio
async def test_draft_time_entry_uses_activity_and_caps_estimate(service):
    draft = await drafts.draft_time_entry(TICKET, user={"id": 4})

    prompt = service[0]["prompt"]
    assert service[0]["usage_feature"] == "ticket_time_entry_drafts"
    assert "Restarted the print spooler" in prompt and "Someone else" not in prompt and "Earlier work" not in prompt
    assert "about 40 minutes" in prompt
    assert 'Allowed labour types: ["Remote support", "Onsite"]' in prompt
    # 90 minutes is more than twice the 40 minutes the ticket was open: capped to the open time.
    assert draft["minutes"] == 40
    assert draft["labour_type_id"] == 2
    assert draft["basis"] == "Based on your 2 updates since your last time entry and about 40 minutes with the ticket open."


@pytest.mark.anyio
async def test_draft_time_entry_needs_new_activity(service, monkeypatch):
    monkeypatch.setattr(drafts.tickets_repo, "list_replies", AsyncMock(return_value=REPLIES[:2]))
    with pytest.raises(drafts.DraftError, match="since your last time entry"):
        await drafts.draft_time_entry(TICKET, user={"id": 4})
    assert service == []


@pytest.mark.anyio
async def test_draft_time_entry_respects_ai_opt_out(service, monkeypatch):
    monkeypatch.setattr(drafts.ai_consent, "is_ai_allowed_for_ticket", AsyncMock(return_value=False))
    with pytest.raises(drafts.DraftError):
        await drafts.draft_time_entry(TICKET, user={"id": 4})
    assert service == []


@pytest.mark.anyio
async def test_route_returns_draft_or_friendly_error(monkeypatch):
    async def require(_request):
        return {"id": 4}, None

    monkeypatch.setattr(admin_routes, "_main", lambda: SimpleNamespace(_require_helpdesk_page=require))
    monkeypatch.setattr(admin_routes.tickets_repo, "get_ticket", AsyncMock(return_value=TICKET))
    monkeypatch.setattr(drafts, "draft_time_entry", AsyncMock(return_value={
        "note": "Did it.", "minutes": 15, "labour_type_id": 2, "labour_type_name": "Remote support",
        "basis": "Based on your 1 update.", "model": "m"}))
    body = json.loads((await admin_routes.admin_draft_ticket_time_entry(7, SimpleNamespace())).body)
    assert body == {"note": "Did it.", "minutes": 15, "labour_type_id": 2,
                    "labour_type_name": "Remote support", "basis": "Based on your 1 update."}

    monkeypatch.setattr(drafts, "draft_time_entry", AsyncMock(side_effect=RuntimeError("secret path")))
    response = await admin_routes.admin_draft_ticket_time_entry(7, SimpleNamespace())
    assert response.status_code == 422
    assert "secret" not in response.body.decode()

    monkeypatch.setattr(drafts, "draft_time_entry", AsyncMock(side_effect=drafts.DraftError("no_activity")))
    response = await admin_routes.admin_draft_ticket_time_entry(7, SimpleNamespace())
    assert json.loads(response.body) == {"detail": drafts.MESSAGES["no_activity"]}


def test_reply_form_has_draft_button_and_script():
    template = Path("app/templates/admin/ticket_detail.html").read_text(encoding="utf-8")
    assert "data-ticket-time-entry-draft" in template
    script = Path("app/static/js/ticket_detail.js").read_text(encoding="utf-8")
    assert "/time-entry-draft" in script
    assert "initialiseTimeEntryDraft();" in script
