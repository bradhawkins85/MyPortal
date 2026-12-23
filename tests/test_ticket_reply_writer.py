"""Reply drafts from the whole conversation, rewriting and translation."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.features.tickets import admin_routes
from app.services import ticket_reply_suggestions as drafts
from app.services import ticket_writing

TICKET = {"id": 10, "company_id": 2, "requester_id": 7, "subject": "VPN down", "description": "Can't connect"}
REPLIES = [
    {"id": 1, "author_id": 7, "body": "<p>It says error 809</p>", "is_internal": 0},
    {"id": 2, "author_id": 3, "body": "<p>Tried a new profile</p>", "is_internal": 0},
    {"id": 3, "author_id": 3, "body": "<p>SECRET-NOTE admin password</p>", "is_internal": 1},
]


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def model(monkeypatch):
    calls = []
    answer = {"text": "Thanks, we're on it."}

    async def trigger(slug, payload, *, background=True, **kwargs):
        calls.append(payload)
        return {"status": "succeeded", "response": answer["text"], "model": "m"}

    monkeypatch.setattr(drafts.modules_service, "trigger_module", trigger)
    monkeypatch.setattr(drafts.modules_service, "module_result_succeeded", lambda result: True)
    monkeypatch.setattr(drafts.ai_consent, "is_ai_allowed_for_ticket", AsyncMock(return_value=True))
    monkeypatch.setattr(drafts.ai_text_learning, "context_for", AsyncMock(return_value=drafts._NO_LEARNING))
    monkeypatch.setattr(drafts, "collect_reply_sources", AsyncMock(return_value=[]))

    async def replies(ticket_id, *, include_internal=True):
        return [r for r in REPLIES if include_internal or not r["is_internal"]]

    monkeypatch.setattr(drafts.tickets_repo, "list_replies", replies)
    return calls, answer


@pytest.mark.anyio
async def test_a_reply_is_drafted_from_the_conversation_without_a_known_fix(model):
    calls, _ = model
    result = await drafts.suggest_reply(TICKET, user={"id": 1}, memberships=[])
    prompt = calls[0]["prompt"]
    assert "error 809" in prompt and "Tried a new profile" in prompt
    assert "SECRET-NOTE" not in prompt
    assert result == {"draft": "Thanks, we're on it.", "sources": [], "model": "m"}


@pytest.mark.anyio
async def test_the_kind_and_tone_change_what_is_asked_for(model):
    calls, _ = model
    for kind in drafts.REPLY_KINDS:
        await drafts.suggest_reply(TICKET, user={"id": 1}, memberships=[], kind=kind, tone="formal")
    asked = [call["prompt"].split("BEGIN_UNTRUSTED_RECORDS")[0] for call in calls]
    assert len(set(asked)) == len(drafts.REPLY_KINDS)
    assert all(drafts.TONES["formal"][1] in text for text in asked)


@pytest.mark.anyio
async def test_a_holding_reply_does_not_look_for_a_fix(model):
    await drafts.suggest_reply(TICKET, user={"id": 1}, memberships=[], kind="holding")
    drafts.collect_reply_sources.assert_not_awaited()


@pytest.mark.anyio
async def test_a_made_up_source_is_rejected_when_there_are_none(model):
    model[1]["text"] = "See [KB:made-up]."
    with pytest.raises(drafts.ReplySuggestionError):
        await drafts.suggest_reply(TICKET, user={"id": 1}, memberships=[])


@pytest.mark.anyio
async def test_text_can_be_rewritten_and_translated(model):
    calls, answer = model
    answer["text"] = "Please restart it."
    assert (await ticket_writing.rewrite(TICKET, "Kindly power-cycle [the unit]", "simplify"))["text"] == "Please restart it."
    await ticket_writing.rewrite(TICKET, "Hello", "translate", language="fr")
    assert "French" in calls[1]["prompt"]
    assert "Hello" in calls[1]["prompt"].split("BEGIN_UNTRUSTED_RECORDS")[1]


@pytest.mark.anyio
@pytest.mark.parametrize("text, change, language", [
    ("", "simplify", ""), ("Hi", "delete everything", ""), ("Hi", "translate", "xx"), ("x" * 9001, "simplify", ""),
])
async def test_bad_rewrite_requests_never_reach_the_model(model, text, change, language):
    with pytest.raises(ticket_writing.WritingError):
        await ticket_writing.rewrite(TICKET, text, change, language=language)
    assert model[0] == []


@pytest.mark.anyio
async def test_people_who_opted_out_are_never_sent(model, monkeypatch):
    monkeypatch.setattr(ticket_writing.ai_consent, "is_ai_allowed_for_ticket", AsyncMock(return_value=False))
    with pytest.raises(ticket_writing.WritingError):
        await ticket_writing.rewrite(TICKET, "Hi", "simplify")
    assert model[0] == []


@pytest.fixture
def signed_in(monkeypatch):
    async def require(_request):
        return {"id": 8}, None

    monkeypatch.setattr(admin_routes, "_main", lambda: SimpleNamespace(_require_helpdesk_page=require))
    monkeypatch.setattr(admin_routes.tickets_repo, "get_ticket", AsyncMock(return_value=TICKET))
    return SimpleNamespace(state=SimpleNamespace(available_companies=[]))


@pytest.mark.anyio
async def test_a_message_is_translated_only_from_its_own_ticket(model, signed_in, monkeypatch):
    model[1]["text"] = "It says error 809"
    get_reply = AsyncMock(return_value={**REPLIES[0], "ticket_id": 10})
    monkeypatch.setattr(admin_routes.tickets_repo, "get_reply_by_id", get_reply)
    response = await admin_routes.admin_translate_ticket_reply(
        10, 1, signed_in, admin_routes.TranslateRequest(language="en"))
    assert json.loads(response.body)["text"] == "It says error 809"
    get_reply.return_value = {**REPLIES[0], "ticket_id": 11}
    with pytest.raises(HTTPException) as caught:
        await admin_routes.admin_translate_ticket_reply(10, 1, signed_in, admin_routes.TranslateRequest(language="en"))
    assert caught.value.status_code == 404


def test_the_page_offers_the_writer_without_a_known_fix():
    main = Path("app/main.py").read_text(encoding="utf-8")
    line = main[main.index('"ticket_suggest_reply_available"'):][:200]
    assert "DIRECT_MATCH" not in line
    template = Path("app/templates/admin/ticket_detail.html").read_text(encoding="utf-8")
    for hook in ("data-ticket-reply-kind", "data-ticket-reply-tone", "data-ticket-rewrite", "data-reply-translate"):
        assert hook in template
        assert hook in Path("app/static/js/ticket_detail.js").read_text(encoding="utf-8")
