"""Page context, follow-ups, live figures and action plans in one Agent answer."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.api.routes import agent as routes
from app.schemas.agent import AgentQueryRequest
from app.services import agent as agent_service
from app.services import agent_actions, agent_page_context

ANSWER = {
    "query": "q", "status": "succeeded", "answer": "It is offline.", "generated_at": "2026-01-01T00:00:00+00:00",
    "sources": {}, "context": {"companies": []},
}
REQUEST = SimpleNamespace(state=SimpleNamespace(active_company_id=1, available_companies=[]))
TECH = {"id": 8, "is_super_admin": False}


@pytest.fixture
def route(monkeypatch):
    seen = {"turns": []}

    async def execute(query, user, **kwargs):
        seen.update(query=query, **kwargs)
        return dict(ANSWER)

    async def append_turn(conversation_id, **kwargs):
        seen["turns"].append(kwargs)

    async def plan(query, user, *, ticket_ids):
        seen.update(action_query=query, ticket_ids=ticket_ids)
        return seen.get("plan") or {"actions": [], "question": None}

    monkeypatch.setattr(routes.agent_service, "execute_agent_query", execute)
    monkeypatch.setattr(routes.agent_service, "standalone_question",
                        AsyncMock(side_effect=lambda query, turns: seen.get("standalone") or query))
    monkeypatch.setattr(routes.agent_conversations_repo, "get", AsyncMock(return_value=None))
    monkeypatch.setattr(routes.agent_conversations_repo, "create", AsyncMock())
    monkeypatch.setattr(routes.agent_conversations_repo, "append_turn", append_turn)
    monkeypatch.setattr(routes.quality_repo, "record_response", AsyncMock(return_value=5))
    monkeypatch.setattr(agent_actions, "plan", plan)
    monkeypatch.setattr(agent_page_context, "resolve", AsyncMock(return_value=None))
    return seen


@pytest.mark.anyio
async def test_actions_use_the_ticket_page_the_person_came_from(route, monkeypatch):
    monkeypatch.setattr(agent_page_context, "resolve", AsyncMock(
        return_value={"about": "ticket:1234", "label": "#1234 Printer", "ticket_id": 1234, "evidence": []}))
    await routes.query_agent(AgentQueryRequest(query="set it to urgent", about="ticket:1234"), REQUEST, TECH)
    assert route["ticket_ids"] == [1234]
    assert route["about_ticket_id"] == 1234
    await routes.query_agent(AgentQueryRequest(query="set #5566 to urgent", about="ticket:1234"), REQUEST, TECH)
    assert route["ticket_ids"] == [5566]
    # Too short to be read as a ticket number, but clearly not the ticket on the page.
    await routes.query_agent(AgentQueryRequest(query="set #5 to urgent", about="ticket:1234"), REQUEST, TECH)
    assert route["ticket_ids"] == []


@pytest.mark.anyio
async def test_actions_understand_a_follow_up(route):
    route["standalone"] = "Set ticket #1234 to urgent"
    await routes.query_agent(AgentQueryRequest(query="make it urgent", conversation_id="c1"), REQUEST, TECH)
    assert route["action_query"] == "Set ticket #1234 to urgent" and route["ticket_ids"] == [1234]


@pytest.mark.anyio
async def test_a_missing_detail_becomes_a_question_the_next_message_answers(route):
    route["plan"] = {"actions": [], "question": "How many minutes should I log?"}
    response = await routes.query_agent(AgentQueryRequest(query="log time on #1234"), REQUEST, TECH)
    assert response.needs_clarification and response.clarifying_question == "How many minutes should I log?"
    assert route["turns"][1]["payload"]["needs_clarification"] is True
    assert route["turns"][1]["content"] == "How many minutes should I log?"


@pytest.mark.parametrize("about", ["ticket:abc", "company:1", "ticket:1 OR 1=1", "ticket:-4"])
def test_page_context_is_validated(about):
    with pytest.raises(ValueError):
        AgentQueryRequest(query="hello", about=about)


@pytest.mark.anyio
async def test_page_context_needs_access_to_the_record(monkeypatch):
    ticket = {"id": 9, "ticket_number": "9", "subject": "Printer", "company_id": 3, "requester_id": 40}
    monkeypatch.setattr(agent_page_context.tickets_repo, "get_ticket", AsyncMock(return_value=ticket))
    monkeypatch.setattr(agent_page_context.tickets_repo, "is_ticket_watcher", AsyncMock(return_value=False))
    monkeypatch.setattr(agent_page_context, "is_staff", AsyncMock(return_value=False))
    assert await agent_page_context.resolve("ticket:9", {"id": 7}, memberships=[{"company_id": 1}]) is None
    mine = await agent_page_context.resolve("ticket:9", {"id": 40}, memberships=[])
    assert mine["ticket_id"] == 9 and mine["label"] == "#9 Printer"

    asset = {"id": 4, "name": "PC-1", "company_id": 3, "customer_visible": 1, "os_name": "Windows 11",
             "serial_number": "ABC", "archived_at": None}
    monkeypatch.setattr(agent_page_context.assets_repo, "get_asset_by_id", AsyncMock(return_value=asset))
    assert await agent_page_context.resolve("asset:4", {"id": 7}, memberships=[{"company_id": 3}]) is None
    found = await agent_page_context.resolve(
        "asset:4", {"id": 7}, memberships=[{"company_id": 3, "can_manage_assets": 1}])
    assert found["ticket_id"] is None and "Windows 11" in found["evidence"][0]["excerpt"]


@pytest.fixture
def answering(monkeypatch):
    prompts = []

    async def trigger(slug, payload, *, background=True, on_complete=None):
        prompts.append(payload)
        return {"status": "succeeded", "response": {"response": "There are 3 [Live:tickets-1], such as [Ticket:#1]."}}

    monkeypatch.setattr(agent_service.modules_service, "trigger_module", trigger)
    monkeypatch.setattr(agent_service.rag_retrieval, "retrieve_candidates", AsyncMock(return_value=[]))
    monkeypatch.setattr(agent_service.rag_retrieval, "is_staff", AsyncMock(return_value=True))
    monkeypatch.setattr(agent_service.ai_consent, "is_ai_allowed_for_user", AsyncMock(return_value=True))
    monkeypatch.setattr(agent_service, "_load_relationship_evidence", AsyncMock(return_value=[]))
    monkeypatch.setattr(agent_service.agent_lookups, "run", AsyncMock(return_value=[{
        "source_type": "live_data", "source_id": "tickets-1", "title": "Open tickets", "score": 1.0,
        "full_excerpt": True, "excerpt": "Exact total right now: 3 tickets.",
        "records": [{"source_type": "tickets", "source_id": 1, "title": "Printer", "excerpt": "open",
                     "metadata": {"status": "open", "priority": "high"}}],
    }]))
    return prompts


@pytest.mark.anyio
async def test_live_figures_are_evidence_and_their_tickets_can_be_cited(answering):
    result = await agent_service.execute_agent_query("how many open tickets?", TECH, memberships=[])
    assert "Exact total right now: 3 tickets." in answering[0]["prompt"]
    assert result["answer"] == "There are 3 [Live:tickets-1], such as [Ticket:#1]."
    assert [item["id"] for item in result["sources"]["tickets"]] == [1]


@pytest.mark.anyio
async def test_page_evidence_reaches_the_answer(answering):
    agent_service.agent_lookups.run.return_value = []
    await agent_service.execute_agent_query(
        "what does this run?", TECH, memberships=[],
        page_evidence=[{"source_type": "assets", "source_id": "4", "title": "PC-1", "score": 1.0,
                        "excerpt": "Operating system: Windows 11"}])
    assert "Operating system: Windows 11" in answering[0]["prompt"]


def test_search_page_offers_follow_ups_and_one_approval():
    page = Path("app/templates/search.html").read_text(encoding="utf-8")
    script = Path("app/static/js/agent.js").read_text(encoding="utf-8")
    for hook in ("data-agent-confirm-all", "data-agent-new-conversation", "data-agent-about"):
        assert hook in page and hook in script
    nav = Path("app/templates/base.html").read_text(encoding="utf-8")
    assert "?about=ticket:" in nav and "?about=asset:" in nav
