"""The chat assistant answers from articles, gathers details and logs a ticket."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services import ai_options, chat_assistant as subject, modules

NOW = datetime(2026, 5, 1, 9, 0)
ARTICLE = {"id": 5, "slug": "vpn", "title": "Reset the VPN", "is_published": True, "content": "<p>Turn it off and on.</p>", "ai_tags": ["vpn"]}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def chat(monkeypatch):
    state = SimpleNamespace(
        room={"id": 3, "status": "open", "matrix_room_id": "!r", "company_id": 2, "created_by_user_id": 7,
              "ai_bot_response_count": 0, "ai_last_user_message_at": NOW, "ai_customer_message_at": NOW},
        messages=[{"sender_display_name": "Sam", "body": "My VPN will not connect"}],
        technician=False, sent=[], payloads=[], tickets=[], enabled=True,
        answer={"reply": "Turn it off and on.", "articles": ["A1"], "next": "continue", "subject": "", "summary": ""},
    )

    async def trigger(_slug, payload, **_kwargs):
        state.payloads.append(payload)
        return {"status": "succeeded", "response": {"response": json.dumps(state.answer)}}

    async def send(_room, body, **_kwargs):
        state.sent.append(body)
        return True

    async def reserve(_room_id, expected_count, when=None):
        if state.room["ai_bot_response_count"] != expected_count:
            return False
        state.room["ai_bot_response_count"] += 1
        return True

    async def create(_room_id, **kwargs):
        state.tickets.append(kwargs)
        return {"id": 44, "ticket_number": "44"}

    monkeypatch.setattr(modules, "trigger_module", trigger)
    monkeypatch.setattr(subject, "DEBOUNCE_SECONDS", 0)
    monkeypatch.setattr(ai_options, "get", AsyncMock(side_effect=lambda _key: state.enabled))
    monkeypatch.setattr(subject.ai_consent, "is_ai_allowed_for_chat", AsyncMock(return_value=True))
    monkeypatch.setattr(subject.chat_repo, "get_room", AsyncMock(side_effect=lambda _id: dict(state.room)))
    monkeypatch.setattr(subject.chat_repo, "has_technician_message", AsyncMock(side_effect=lambda _id: state.technician))
    monkeypatch.setattr(subject.chat_repo, "get_messages", AsyncMock(side_effect=lambda *_a, **_k: state.messages))
    monkeypatch.setattr(subject.chat_repo, "reserve_ai_bot_response", reserve)
    monkeypatch.setattr(subject.chat_repo, "release_ai_bot_response_reservation", AsyncMock())
    monkeypatch.setattr(subject.kb_repo, "list_articles", AsyncMock(return_value=[ARTICLE]))
    monkeypatch.setattr(subject.waiting, "_article_visible_to_room", lambda _article, _room: True)
    monkeypatch.setattr(subject.waiting, "_send_bot_message", send)
    monkeypatch.setattr(subject.waiting, "_audit", AsyncMock())
    monkeypatch.setattr(subject.chat_ticket_sync, "create_ticket_from_chat", create)
    return state


@pytest.mark.anyio
async def test_answers_from_an_article_with_its_link(chat):
    assert await subject.reply_to(3, NOW) == "replied"
    assert "Turn it off and on." in chat.sent[0]
    assert "/knowledge-base/articles/vpn" in chat.sent[0]
    assert chat.tickets == []


@pytest.mark.anyio
async def test_logs_a_ticket_with_the_gathered_details(chat):
    chat.answer = {"reply": "Thanks, I have what I need.", "articles": [], "next": "ticket", "subject": "VPN fails at home", "summary": "Since Monday."}
    assert await subject.reply_to(3, NOW) == "ticket"
    assert chat.tickets == [{"actor": None, "subject": "VPN fails at home", "summary": "Since Monday."}]
    assert "#44" in chat.sent[-1]


@pytest.mark.anyio
async def test_logs_a_ticket_when_it_has_replied_often_enough(chat):
    chat.room["ai_bot_response_count"] = subject.MAX_REPLIES - 1
    assert await subject.reply_to(3, NOW) == "ticket"


@pytest.mark.anyio
async def test_never_sends_links_the_model_made_up(chat):
    chat.answer["reply"] = "See https://evil.example/login now."
    await subject.reply_to(3, NOW)
    assert "evil.example" not in chat.sent[0]


@pytest.mark.anyio
@pytest.mark.parametrize("change", ["off", "technician", "ticket", "closed", "newer"])
async def test_stays_quiet_when_it_should(chat, change):
    if change == "off":
        chat.enabled = False
    elif change == "technician":
        chat.technician = True
    elif change == "ticket":
        chat.room["linked_ticket_id"] = 9
    elif change == "closed":
        chat.room["status"] = "closed"
    else:
        chat.room["ai_last_user_message_at"] = NOW + timedelta(seconds=5)
    assert await subject.reply_to(3, NOW) == "skipped"
    assert chat.sent == [] and chat.payloads == []


@pytest.mark.anyio
async def test_a_technician_who_answers_meanwhile_wins(chat, monkeypatch):
    async def trigger(_slug, _payload, **_kwargs):
        chat.technician = True
        return {"status": "succeeded", "response": {"response": json.dumps(chat.answer)}}

    monkeypatch.setattr(modules, "trigger_module", trigger)
    assert await subject.reply_to(3, NOW) == "skipped"
    assert chat.sent == []


@pytest.mark.anyio
async def test_a_failing_model_leaves_the_chat_to_the_waiting_assistant(chat, monkeypatch):
    monkeypatch.setattr(modules, "trigger_module", AsyncMock(return_value={"status": "error", "last_error": "down"}))
    assert await subject.reply_to(3, NOW) == "failed"
    assert chat.sent == []


def test_the_switch_is_off_by_default():
    option = next(item for item in ai_options.OPTIONS if item.key == "chat_assistant")
    assert option.default is False


@pytest.mark.anyio
async def test_the_scan_leaves_answered_chats_alone(chat, monkeypatch):
    waiting = subject.waiting
    chat.room["ai_bot_response_count"] = 1
    monkeypatch.setattr(waiting, "_enabled", lambda: True)
    monkeypatch.setattr(waiting, "_eligible_room", AsyncMock(return_value=True))
    monkeypatch.setattr(waiting.chat_repo, "list_ai_waiting_candidate_rooms", AsyncMock(return_value=[chat.room]))
    monkeypatch.setattr(waiting, "_chat_assistant_reply", AsyncMock(return_value="skipped"))
    queue = AsyncMock()
    monkeypatch.setattr(waiting.chat_repo, "create_ai_queue_item", queue)
    await waiting.scan_waiting_rooms_once()
    queue.assert_not_awaited()
    assert chat.sent == []


@pytest.mark.anyio
async def test_the_scan_acknowledges_when_the_assistant_fails(chat, monkeypatch):
    waiting = subject.waiting
    monkeypatch.setattr(waiting, "_enabled", lambda: True)
    monkeypatch.setattr(waiting, "_eligible_room", AsyncMock(return_value=True))
    monkeypatch.setattr(waiting.chat_repo, "list_ai_waiting_candidate_rooms", AsyncMock(return_value=[chat.room]))
    monkeypatch.setattr(waiting, "_chat_assistant_reply", AsyncMock(return_value="failed"))
    await waiting.scan_waiting_rooms_once()
    assert "your request has been received" in chat.sent[0]
