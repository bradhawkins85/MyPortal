"""Ticket actions the Agent proposes and a technician confirms."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services import agent_actions

TICKET = {"id": 1234, "ticket_number": "1234", "company_id": 3, "subject": "Printer offline",
          "status": "open", "priority": "normal", "assigned_user_id": None}
STATUSES = [
    SimpleNamespace(tech_status="open", tech_label="Open", hide_from_technicians=False),
    SimpleNamespace(tech_status="waiting_customer", tech_label="Waiting on customer", hide_from_technicians=False),
    SimpleNamespace(tech_status="secret", tech_label="Hidden", hide_from_technicians=True),
]
TECH = {"id": 8, "is_super_admin": False}


@pytest.fixture
def env(monkeypatch):
    from app.services import modules as modules_service
    from app.services import tickets as tickets_service

    calls = {"trigger": [], "replies": [], "updates": [], "status": [], "events": []}
    answer = {"actions": []}

    async def trigger(slug, payload, *, background=True, on_complete=None):
        calls["trigger"].append(payload)
        return {"status": "succeeded", "response": {"response": json.dumps(answer)}}

    async def create_reply(**kwargs):
        calls["replies"].append(kwargs)
        return {"id": 99, **kwargs}

    async def update_ticket(ticket_id, **fields):
        calls["updates"].append((ticket_id, fields))

    async def set_status(ticket_id, value):
        calls["status"].append((ticket_id, value))

    monkeypatch.setattr(modules_service, "trigger_module", trigger)
    monkeypatch.setattr(agent_actions.membership_repo, "user_has_permission", AsyncMock(return_value=True))
    monkeypatch.setattr(agent_actions.membership_repo, "user_has_role_permission", AsyncMock(return_value=True))
    monkeypatch.setattr(agent_actions.tickets_repo, "get_ticket", AsyncMock(return_value=dict(TICKET)))
    monkeypatch.setattr(agent_actions.tickets_repo, "create_reply", create_reply)
    monkeypatch.setattr(agent_actions.tickets_repo, "update_ticket", update_ticket)
    monkeypatch.setattr(agent_actions.tickets_repo, "set_ticket_status", set_status)
    monkeypatch.setattr(agent_actions.companies_repo, "get_company_by_id",
                        AsyncMock(return_value={"default_ticket_replies_billable": 0}))
    monkeypatch.setattr(agent_actions.ai_consent, "is_ai_allowed_for_ticket", AsyncMock(return_value=True))
    monkeypatch.setattr(tickets_service, "list_status_definitions", AsyncMock(return_value=STATUSES))
    monkeypatch.setattr(tickets_service, "schedule_ticket_ai_refresh", lambda ticket_id: None)
    monkeypatch.setattr(tickets_service, "broadcast_ticket_event", AsyncMock())
    monkeypatch.setattr(tickets_service, "emit_ticket_updated_event",
                        AsyncMock(side_effect=lambda *a, **k: calls["events"].append(k)))
    monkeypatch.setattr(tickets_service, "refresh_ticket_resolution_steps", AsyncMock())
    monkeypatch.setattr(agent_actions, "_used_tokens", {})
    monkeypatch.setattr(agent_actions, "get_settings", lambda: SimpleNamespace(secret_key="test-secret"))
    return calls, answer


@pytest.mark.anyio
async def test_questions_and_non_technicians_get_no_proposals(env, monkeypatch):
    calls, _ = env
    assert await agent_actions.propose("what is wrong with #1234?", TECH, ticket_ids=[1234]) == []
    assert await agent_actions.propose("add a note to the ticket", TECH, ticket_ids=[]) == []
    monkeypatch.setattr(agent_actions.membership_repo, "user_has_permission", AsyncMock(return_value=False))
    assert await agent_actions.propose("set #1234 to urgent", TECH, ticket_ids=[1234]) == []
    assert calls["trigger"] == []


@pytest.mark.anyio
async def test_propose_keeps_only_valid_actions_with_previews(env):
    calls, answer = env
    answer["actions"] = [
        {"type": "set_priority", "ticket_id": 1234, "priority": "Urgent"},
        {"type": "set_status", "ticket_id": 1234, "status": "secret"},  # hidden status: dropped
        {"type": "delete_ticket", "ticket_id": 1234},  # not an allowed action
        {"type": "add_note", "ticket_id": 555, "text": "x"},  # ticket not in the request
        {"type": "log_time", "ticket_id": 1234, "minutes": 20, "text": "Replaced toner"},
    ]

    proposals = await agent_actions.propose("set #1234 to urgent and log 20 minutes", TECH, ticket_ids=[1234])

    prompt = calls["trigger"][0]["prompt"]
    assert calls["trigger"][0]["usage_feature"] == "agent_actions"
    assert '"waiting_customer"' in prompt and '"secret"' not in prompt
    types = [p["type"] for p in proposals]
    # Only the first three suggestions are considered; of those only the valid one survives.
    assert types == ["set_priority"]
    assert proposals[0]["preview"] == "Change the priority of #1234 Printer offline to Urgent"
    assert proposals[0]["token"]


@pytest.mark.anyio
async def test_confirmed_log_time_follows_company_billable_default(env):
    calls, _ = env
    token = agent_actions.sign({"type": "log_time", "ticket_id": 1234, "minutes": 20, "text": "Replaced toner"}, 8)

    outcome = await agent_actions.execute(token, TECH)

    reply = calls["replies"][0]
    assert reply["minutes_spent"] == 20 and reply["is_internal"] is True and reply["is_billable"] is False
    assert reply["author_id"] == 8 and reply["body"] == "<p>Replaced toner</p>"
    assert outcome["after"] == {"minutes_spent": 20}
    assert calls["events"][0]["reply"]["id"] == 99


@pytest.mark.anyio
async def test_token_is_single_use_and_bound_to_the_user(env):
    calls, _ = env
    token = agent_actions.sign({"type": "set_status", "ticket_id": 1234, "status": "waiting_customer"}, 8)
    with pytest.raises(agent_actions.ActionError, match="someone else"):
        await agent_actions.execute(token, {"id": 9, "is_super_admin": True})
    await agent_actions.execute(token, TECH)
    assert calls["status"] == [(1234, "waiting_customer")]
    with pytest.raises(agent_actions.ActionError, match="already been done"):
        await agent_actions.execute(token, TECH)


@pytest.mark.anyio
async def test_tampered_or_invalid_actions_are_refused(env):
    with pytest.raises(agent_actions.ActionError, match="verified"):
        await agent_actions.execute("not-a-token", TECH)
    token = agent_actions.sign({"type": "set_status", "ticket_id": 1234, "status": "secret"}, 8)
    with pytest.raises(agent_actions.ActionError, match="no longer valid"):
        await agent_actions.execute(token, TECH)


@pytest.mark.anyio
async def test_permission_is_checked_again_when_confirming(env, monkeypatch):
    calls, _ = env
    token = agent_actions.sign({"type": "assign_to_me", "ticket_id": 1234}, 8)
    monkeypatch.setattr(agent_actions.membership_repo, "user_has_permission", AsyncMock(return_value=False))
    with pytest.raises(agent_actions.ActionError, match="permission"):
        await agent_actions.execute(token, TECH)
    assert calls["updates"] == []


@pytest.mark.anyio
async def test_note_text_is_escaped(env):
    calls, _ = env
    token = agent_actions.sign({"type": "add_note", "ticket_id": 1234, "text": "<script>x</script>\n\nok"}, 8)
    await agent_actions.execute(token, TECH)
    assert calls["replies"][0]["body"] == "<p>&lt;script&gt;x&lt;/script&gt;</p><p>ok</p>"


@pytest.mark.anyio
async def test_execute_route_audits_confirmed_action(monkeypatch):
    from app.api.routes import agent as agent_routes
    from app.schemas.agent import AgentActionExecuteRequest

    audits = []
    monkeypatch.setattr(agent_actions, "execute", AsyncMock(return_value={
        "type": "set_priority", "ticket_id": 1234, "before": {"priority": "normal"},
        "after": {"priority": "urgent"}, "url": "/admin/tickets/1234"}))
    monkeypatch.setattr(agent_routes.audit_service, "record", AsyncMock(side_effect=lambda **k: audits.append(k)))

    response = await agent_routes.execute_agent_action(
        AgentActionExecuteRequest(token="t"), SimpleNamespace(), current_user={"id": 8})

    assert response.status == "done" and response.url == "/admin/tickets/1234"
    assert audits[0]["action"] == "agent.action.set_priority"
    assert audits[0]["after"] == {"priority": "urgent"}

    from fastapi import HTTPException

    monkeypatch.setattr(agent_actions, "execute", AsyncMock(side_effect=agent_actions.ActionError("expired")))
    with pytest.raises(HTTPException) as caught:
        await agent_routes.execute_agent_action(
            AgentActionExecuteRequest(token="t"), SimpleNamespace(), current_user={"id": 8})
    assert caught.value.status_code == 400
    assert caught.value.detail == "This suggestion has expired. Ask again."


def test_agent_page_renders_action_cards():
    template = Path("app/templates/search.html").read_text(encoding="utf-8")
    assert "data-agent-action-list" in template
    script = Path("app/static/js/agent.js").read_text(encoding="utf-8")
    assert "/api/agent/actions/execute" in script
    assert "renderActions(payload.proposed_actions);" in script
