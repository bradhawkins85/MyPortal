"""Notes on long tickets, attached files and customer mood, kept for later AI calls."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.repositories import ticket_ai_notes as repo, ticket_risk as risk_repo
from app.services import ai_attachments, ai_options, modules, ticket_files, ticket_history, ticket_risk, tickets
from app.services.ai_prompt_security import UntrustedRecord
from migration_schema import FakeDatabase

START = datetime(2026, 5, 1, 9, 0)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def db(monkeypatch):
    database = FakeDatabase()
    for module in (repo, risk_repo):
        monkeypatch.setattr(module, "db", database)
    return database


@pytest.fixture
def model(monkeypatch):
    async def trigger(_slug, payload, **_kwargs):
        model.payloads.append(payload)
        return {"status": model.status, "response": {"response": json.dumps(model.answer)}}

    model = SimpleNamespace(payloads=[], answer={"notes": "Router swapped, still dropping."}, status="succeeded")
    monkeypatch.setattr(modules, "trigger_module", trigger)
    return model


def _replies(count: int, first: int = 1) -> list[dict]:
    return [{"id": number, "body": f"<p>Message {number}</p>", "author_id": 7, "created_at": START + timedelta(hours=number)}
            for number in range(first, first + count)]


@pytest.mark.anyio
async def test_short_tickets_need_no_notes(db, model):
    history = await ticket_history.for_ticket(5, _replies(ticket_history.RECENT + 2))
    assert history.notes == "" and len(history.recent) == ticket_history.RECENT + 2
    assert model.payloads == []


@pytest.mark.anyio
async def test_older_replies_become_notes_once(db, model):
    replies = _replies(30)
    history = await ticket_history.for_ticket(5, replies)
    assert history.notes == "Router swapped, still dropping."
    assert history.recent == replies[-ticket_history.RECENT:]
    assert "Message 1<" not in model.payloads[0]["prompt"] and "Message 1" in model.payloads[0]["prompt"]
    assert "Message 30" not in model.payloads[0]["prompt"]
    # Nothing new: the stored notes are used without another request.
    assert (await ticket_history.for_ticket(5, replies)).notes == history.notes
    assert len(model.payloads) == 1


@pytest.mark.anyio
async def test_new_replies_are_added_to_the_notes_and_none_is_missed(db, model):
    await ticket_history.for_ticket(5, _replies(30))
    waiting = await ticket_history.for_ticket(5, _replies(32))
    # Too few to update yet, so they are given in full.
    assert len(model.payloads) == 1 and waiting.recent[0]["id"] == 19
    await ticket_history.for_ticket(5, _replies(40))
    prompt = model.payloads[1]["prompt"]
    assert "Router swapped" in prompt and "Message 19" in prompt and "Message 18\"" not in prompt


@pytest.mark.anyio
async def test_notes_are_rewritten_when_an_older_reply_disappears(db, model):
    """A deleted reply, or one whose writer opted out of AI, must not live on in the notes."""

    replies = _replies(30)
    await ticket_history.for_ticket(5, replies)
    await ticket_history.for_ticket(5, replies[:3] + replies[4:])
    assert "Router swapped" not in model.payloads[1]["prompt"]


@pytest.mark.anyio
async def test_without_the_model_more_recent_replies_are_not_hidden(db, model):
    model.status = "skipped"
    history = await ticket_history.for_ticket(5, _replies(30))
    assert history.notes == "" and len(history.recent) == 30


def test_the_summary_prompt_carries_notes_and_files():
    record = UntrustedRecord("ticket-history", "notes", {"text": "Router swapped"}, "Use")
    prompt = tickets._render_insights_prompt({"id": 5, "subject": "x"}, _replies(3), {}, extra=[record])
    assert "Router swapped" in prompt and "Message 3" in prompt


FILES = [
    {"id": 1, "original_filename": "error.png", "mime_type": "image/png", "file_size": 90_000, "access_level": "closed", "uploaded_by_user_id": 7},
    {"id": 2, "original_filename": "logo.png", "mime_type": "image/png", "file_size": 900, "access_level": "closed", "uploaded_by_user_id": 7},
    {"id": 3, "original_filename": "private.txt", "mime_type": "text/plain", "file_size": 90_000, "access_level": "restricted", "uploaded_by_user_id": 7},
    {"id": 4, "original_filename": "theirs.txt", "mime_type": "text/plain", "file_size": 90_000, "access_level": "closed", "uploaded_by_user_id": 8},
]


@pytest.fixture
def files(monkeypatch):
    seen = SimpleNamespace(excluded=None)

    async def load(_ticket_id, _selector, *, max_files, exclude_ids):
        seen.excluded = set(exclude_ids)
        loaded = ai_attachments.LoadedAttachments()
        if 1 not in exclude_ids:
            loaded.images = [{"mime_type": "image/jpeg", "data": "x"}]
            loaded.records = [UntrustedRecord("ticket-attachment:1", "file", {"filename": "error.png", "type": "image", "image_number": 1}, "Use")]
            loaded.included_ids = [1]
        return loaded

    monkeypatch.setattr(ticket_files.ai_attachments, "load_ticket_attachments", load)
    monkeypatch.setattr(ticket_files.attachments_repo, "list_attachments", AsyncMock(return_value=FILES))
    monkeypatch.setattr(ticket_files.ai_consent, "opted_out_user_ids", AsyncMock(return_value={8}))
    monkeypatch.setattr(ai_options, "get", AsyncMock(return_value=True))
    return seen


@pytest.mark.anyio
async def test_screenshots_are_read_once(db, model, files):
    model.answer = {"images": [{"number": 1, "notes": "Outlook: error 0x800CCC0E"}]}
    records = await ticket_files.for_ticket(5)
    assert files.excluded == {2, 3, 4}
    assert model.payloads[0]["images"] and "0x800CCC0E" in str(records[0].content)
    await ticket_files.for_ticket(5)
    assert len(model.payloads) == 1


@pytest.mark.anyio
async def test_a_file_whose_uploader_opts_out_later_is_no_longer_used(db, model, files, monkeypatch):
    model.answer = {"images": [{"number": 1, "notes": "Outlook error"}]}
    await ticket_files.for_ticket(5)
    monkeypatch.setattr(ticket_files.ai_consent, "opted_out_user_ids", AsyncMock(return_value={7, 8}))
    assert await ticket_files.for_ticket(5) == []


@pytest.mark.anyio
async def test_files_are_left_alone_unless_switched_on(db, model, files, monkeypatch):
    monkeypatch.setattr(ai_options, "get", AsyncMock(return_value=False))
    assert await ticket_files.for_ticket(5) == [] and model.payloads == []


@pytest.mark.anyio
async def test_a_file_the_model_cannot_read_is_tried_again_later(db, model, files):
    model.status = "error"
    assert await ticket_files.for_ticket(5) == []
    model.status, model.answer = "succeeded", {"images": [{"number": 1, "notes": "Outlook error"}]}
    ticket_files.forget_failures()
    assert len(await ticket_files.for_ticket(5)) == 1


@pytest.mark.anyio
async def test_mood_checks_run_by_themselves_and_start_automations(monkeypatch):
    monkeypatch.setattr(ai_options, "get", AsyncMock(return_value=True))
    queue = [{"id": 5, "needs_sentiment": True}]
    monkeypatch.setattr(ticket_risk, "build_queue", AsyncMock(return_value=queue))
    monkeypatch.setattr(ticket_risk.ai_consent, "is_ai_allowed_for_ticket", AsyncMock(return_value=True))
    monkeypatch.setattr(ticket_risk.tickets_repo, "get_ticket", AsyncMock(return_value={"id": 5, "requester_id": 7}))
    monkeypatch.setattr(ticket_risk.risk_repo, "list_public_replies", AsyncMock(return_value=[{"id": 9, "author_id": 7, "body": "Still broken!"}]))
    monkeypatch.setattr(ticket_risk.risk_repo, "save_sentiment", AsyncMock())
    monkeypatch.setattr(modules, "trigger_module", AsyncMock(return_value={
        "status": "succeeded", "response": {"response": '{"sentiment": "angry", "reason": "Third time"}'}}))
    emit = AsyncMock()
    monkeypatch.setattr(tickets, "emit_customer_upset_event", emit)
    assert await ticket_risk.check_automatically() == 1
    emit.assert_awaited_once()
    assert emit.await_args.kwargs["mood"] == {"sentiment": "angry", "reason": "Third time"}


@pytest.mark.anyio
async def test_mood_checks_wait_for_the_switch(monkeypatch):
    monkeypatch.setattr(ai_options, "get", AsyncMock(return_value=False))
    build = AsyncMock()
    monkeypatch.setattr(ticket_risk, "build_queue", build)
    assert await ticket_risk.check_automatically() == 0
    build.assert_not_awaited()


@pytest.mark.anyio
async def test_a_message_the_model_cannot_judge_is_not_sent_again_and_again(monkeypatch):
    ticket_risk.forget_unreadable()
    monkeypatch.setattr(ai_options, "get", AsyncMock(return_value=True))
    monkeypatch.setattr(ticket_risk, "build_queue", AsyncMock(return_value=[{"id": 5, "needs_sentiment": True}]))
    monkeypatch.setattr(ticket_risk.ai_consent, "is_ai_allowed_for_ticket", AsyncMock(return_value=True))
    monkeypatch.setattr(ticket_risk.tickets_repo, "get_ticket", AsyncMock(return_value={"id": 5, "requester_id": 7}))
    monkeypatch.setattr(ticket_risk.risk_repo, "list_public_replies", AsyncMock(return_value=[{"id": 9, "author_id": 7, "body": "?"}]))
    trigger = AsyncMock(return_value={"status": "succeeded", "response": {"response": "no idea"}})
    monkeypatch.setattr(modules, "trigger_module", trigger)
    await ticket_risk.check_automatically()
    asked = trigger.await_count
    await ticket_risk.check_automatically()
    assert trigger.await_count == asked


def test_the_new_automation_trigger_and_switches_exist():
    from app.services import automations

    assert "tickets.customer_upset" in {item["value"] for item in automations.TRIGGER_EVENTS}
    keys = {option.key: option.default for option in ai_options.OPTIONS}
    assert keys["read_attachments"] is False and keys["customer_mood"] is False


@pytest.mark.anyio
@pytest.mark.parametrize("latest,expected", [
    ({"id": 9, "author_id": 7}, "angry"),
    ({"id": 10, "author_id": 2}, None),  # a technician has answered since
])
async def test_the_ticket_shows_the_current_mood_only(monkeypatch, latest, expected):
    monkeypatch.setattr(ticket_risk.risk_repo, "list_sentiment", AsyncMock(return_value={5: {"reply_id": 9, "sentiment": "angry", "reason": "Third time"}}))
    mood = await ticket_risk.current_mood({"id": 5, "requester_id": 7}, [latest, {"id": 11, "author_id": 2, "is_internal": True}])
    assert (mood or {}).get("sentiment") == expected


@pytest.mark.anyio
async def test_ticket_reports_use_files_and_older_notes(monkeypatch):
    from app.services.ai_insights import common

    monkeypatch.setattr(common, "without_opted_out", AsyncMock(side_effect=lambda rows: rows))
    monkeypatch.setattr("app.repositories.tickets.get_ticket", AsyncMock(return_value={"id": 5, "subject": "Mail", "requester_id": 7}))
    monkeypatch.setattr("app.repositories.tickets.list_replies", AsyncMock(return_value=_replies(2)))
    monkeypatch.setattr(repo, "get_history", AsyncMock(return_value={"notes": "Router swapped"}))
    monkeypatch.setattr(ticket_files, "for_ticket", AsyncMock(return_value=[
        UntrustedRecord("ticket-file:1", "file", {"filename": "error.png", "notes": "0x800CCC0E"}, "Use")]))
    text = str([source.data for source in await common.conversation(5, include_internal=True)])
    assert "0x800CCC0E" in text and "Router swapped" not in text  # short tickets need no older notes
    monkeypatch.setattr("app.repositories.tickets.list_replies", AsyncMock(return_value=_replies(60)))
    monkeypatch.setattr(ticket_history, "for_ticket", AsyncMock(return_value=ticket_history.History("Router swapped", [])))
    assert "Router swapped" in str([source.data for source in await common.conversation(5, include_internal=True)])
    # Text meant for the customer never draws on notes that hold internal remarks.
    assert "Router swapped" not in str([source.data for source in await common.conversation(5, include_internal=False)])
