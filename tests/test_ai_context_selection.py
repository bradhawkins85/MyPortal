"""AI prompts must keep the evidence that matters when they have to be shortened."""

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from app.services import agent as agent_service
from app.services import tickets as tickets_service


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)


def _replies(count: int, size: int) -> list[dict]:
    return [
        {
            "id": index,
            "author_id": 5,
            "is_internal": False,
            "body": f"REPLY{index}. " + "word " * (size // 5),
            "created_at": NOW + timedelta(hours=index),
        }
        for index in range(1, count + 1)
    ]


def _kept(prompt: str, count: int) -> list[int]:
    return [index for index in range(1, count + 1) if f"REPLY{index}." in prompt]


def _envelope(prompt: str) -> dict:
    body = prompt.split("BEGIN_UNTRUSTED_RECORDS\n", 1)[1].split("\nEND_UNTRUSTED_RECORDS", 1)[0]
    return json.loads(body)


RENDERERS = {
    "insights": lambda ticket, replies: tickets_service._render_insights_prompt(
        ticket, replies, {}, ["vpn"]
    ),
    "summary": lambda ticket, replies: tickets_service._render_prompt(ticket, replies, {}),
    "tags": lambda ticket, replies: tickets_service._render_tags_prompt(
        ticket, replies, {}, ["vpn"]
    ),
}


@pytest.mark.parametrize("name", sorted(RENDERERS))
@pytest.mark.parametrize(("description_chars", "reply_chars"), [(400, 1200), (8500, 300), (30000, 700)])
def test_ticket_prompts_drop_the_oldest_replies_first(name, description_chars, reply_chars):
    ticket = {"id": 1, "subject": "VPN", "description": "d " * (description_chars // 2), "requester_id": 5}
    prompt = RENDERERS[name](ticket, _replies(12, reply_chars))

    kept = _kept(prompt, 12)
    assert len(prompt) <= tickets_service._MAX_AI_PROMPT_CHARS
    assert 12 in kept and len(kept) >= 5
    assert kept == list(range(min(kept), 13))
    # Shortening never cuts a record in half.
    assert _envelope(prompt)["records"][0]["record_id"] == "ticket:1"


def test_one_enormous_newest_reply_is_shortened_not_dropped():
    ticket = {"id": 1, "subject": "VPN", "description": "short", "requester_id": 5}
    replies = _replies(3, 300) + [
        {"id": 4, "author_id": 5, "is_internal": False, "body": "REPLY4. " + "log " * 20000, "created_at": NOW}
    ]
    prompt = RENDERERS["insights"](ticket, replies)
    assert 4 in _kept(prompt, 4)
    _envelope(prompt)


def test_resolution_prompt_keeps_flagged_steps_when_shortened():
    ticket = {"id": 1, "subject": "VPN", "description": "d " * 10000, "status": "resolved"}
    replies = _replies(16, 1500)
    replies[0]["is_resolution_step"] = True
    prompt = tickets_service._render_resolution_prompt(ticket, replies)
    kept = _kept(prompt, 16)
    assert 1 in kept and 16 in kept
    assert len(prompt) <= tickets_service._MAX_AI_PROMPT_CHARS


def _candidates(count: int) -> list[dict]:
    return [
        {
            "source_type": "knowledge_base",
            "source_id": index,
            "title": f"Article {index}",
            "excerpt": "Reconnect the VPN client then clear the cached credentials. " * 30,
            "score": 0.9 - index * 0.01,
            "metadata": {"slug": f"a-{index}"},
        }
        for index in range(count)
    ]


def test_agent_context_keeps_whole_records_and_the_end_marker():
    prompt = agent_service._build_llm_context("fix the vpn", _candidates(30))
    records = _envelope(prompt)["records"]
    evidence = [r for r in records if r["record_id"] != "user-query"]
    assert 0 < len(evidence) < 30
    assert [f"Article {i}" in r["content"] for i, r in enumerate(evidence)] == [True] * len(evidence)
    assert agent_service._count_tokens(prompt) <= agent_service._rag_context_token_budget() + 100
    assert "chunks_checked=30" in prompt


def test_agent_evidence_includes_most_of_an_indexed_passage():
    long_excerpt = "alpha " * 250 + "THE-ACTUAL-FIX"
    prompt = agent_service._build_llm_context(
        "q", [{"source_type": "tickets", "source_id": 1, "title": "T", "excerpt": long_excerpt}]
    )
    assert "THE-ACTUAL-FIX" in prompt


def test_conversation_context_keeps_the_latest_turns():
    turns = [
        {"role": "user" if i % 2 == 0 else "agent", "content": f"TURN{i}. " + "blah " * 60}
        for i in range(10)
    ]
    context = agent_service._build_conversation_context(turns)
    kept = [i for i in range(10) if f"TURN{i}." in context]
    assert 9 in kept and 8 in kept
    assert kept == list(range(min(kept), 10))
    assert context.index(f"TURN{min(kept)}.") < context.index("TURN9.")


def test_explicit_ticket_evidence_reads_the_latest_replies():
    ticket = {"id": 4321, "subject": "Printer", "status": "open", "priority": "high",
              "ai_summary": "Printer is offline.", "description": "The printer died."}
    excerpt = agent_service._explicit_ticket_excerpt(ticket, _replies(20, 200), staff=True)
    kept = _kept(excerpt, 20)
    assert 20 in kept and len(kept) >= 5
    assert "Printer is offline." in excerpt and "The printer died." in excerpt
    assert "open" in excerpt and "high" in excerpt
    assert len(excerpt) > 1000


@pytest.mark.anyio
@pytest.mark.parametrize("status", ["queued", "failed", "error"])
async def test_refresh_keeps_the_previous_summary_until_a_new_one_arrives(monkeypatch, status):
    stored: list[dict] = []

    async def update_ticket(_ticket_id, **fields):
        stored.append(fields)

    async def trigger(_slug, _payload, *, background=True, on_complete=None):
        if status == "error":
            raise RuntimeError("model offline")
        if status == "failed":
            await on_complete({"status": "failed"})
        return {"status": status}

    ticket = {"id": 9, "subject": "s", "description": "d", "requester_id": 5, "ai_summary": "Old summary"}
    monkeypatch.setattr(tickets_service.tickets_repo, "get_ticket", AsyncMock(return_value=ticket))
    monkeypatch.setattr(tickets_service.tickets_repo, "list_replies", AsyncMock(return_value=[]))
    monkeypatch.setattr(tickets_service.tickets_repo, "update_ticket", update_ticket)
    monkeypatch.setattr(tickets_service.user_repo, "get_user_by_id", AsyncMock(return_value=None))
    monkeypatch.setattr(tickets_service.ai_consent, "is_ai_allowed_for_ticket", AsyncMock(return_value=True))
    monkeypatch.setattr(tickets_service.ai_consent, "filter_replies_for_ai", AsyncMock(return_value=[]))
    monkeypatch.setattr(tickets_service, "get_preferred_tags", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        tickets_service.ai_text_learning, "context_for", AsyncMock(return_value=tickets_service._NO_LEARNING)
    )
    monkeypatch.setattr(tickets_service.modules_service, "trigger_module", trigger)
    monkeypatch.setattr(tickets_service, "_emit_ai_refresh_update", AsyncMock())

    for refresh in (
        tickets_service.refresh_ticket_ai_insights,
        tickets_service.refresh_ticket_ai_summary,
        tickets_service.refresh_ticket_ai_tags,
    ):
        stored.clear()
        await refresh(9)
        assert stored
        for fields in stored:
            assert "ai_summary" not in fields
            assert "ai_tags" not in fields
            assert "ai_resolution_state" not in fields
