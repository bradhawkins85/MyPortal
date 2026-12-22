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

    calls = {"trigger": [], "replies": [], "updates": [], "status": [], "events": [],
             "replied": [], "created": [], "tasks": [], "assigned": [], "closed": []}
    answer = {"actions": [], "question": None}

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
    monkeypatch.setattr(tickets_service, "emit_ticket_assigned_event",
                        AsyncMock(side_effect=lambda *a, **k: calls["assigned"].append((k["before"], k["after"]))))
    monkeypatch.setattr(tickets_service, "emit_ticket_closed_event",
                        AsyncMock(side_effect=lambda *a, **k: calls["closed"].append((k["before"], k["after"]))))
    monkeypatch.setattr(tickets_service, "refresh_ticket_resolution_steps", AsyncMock())
    monkeypatch.setattr(tickets_service, "emit_ticket_replied_event",
                        AsyncMock(side_effect=lambda *a, **k: calls["replied"].append(k)))
    monkeypatch.setattr(tickets_service, "create_ticket",
                        AsyncMock(side_effect=lambda **k: calls["created"].append(k) or {"id": 77, **k}))
    monkeypatch.setattr(agent_actions.membership_repo, "list_users_with_permission", AsyncMock(return_value=[
        {"id": 8, "first_name": "Sam", "last_name": "Lee"}, {"id": 9, "first_name": "Kim", "last_name": "Wu"}]))
    monkeypatch.setattr(agent_actions.tickets_repo, "list_ticket_categories", AsyncMock(return_value=["Printing", "Email"]))
    monkeypatch.setattr(agent_actions.tickets_repo, "add_watcher", AsyncMock())
    monkeypatch.setattr(agent_actions.companies_repo, "list_companies", AsyncMock(return_value=[
        {"id": 3, "name": "Acme Dental"}, {"id": 4, "name": "Beta Legal"}, {"id": 5, "name": "Beta Plumbing"}]))
    monkeypatch.setattr(agent_actions.ticket_tasks_repo, "create_task",
                        AsyncMock(side_effect=lambda **k: calls["tasks"].append(k) or {"id": 5, **k}))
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
    assert [p["type"] for p in proposals] == ["set_priority", "log_time"]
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
    assert calls["closed"] == [("open", "waiting_customer")]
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


async def _confirm(calls, answer, action, query="do that to #1234", ticket_ids=(1234,)):
    answer["actions"] = [action]
    [proposal] = await agent_actions.propose(query, TECH, ticket_ids=list(ticket_ids))
    return proposal, await agent_actions.execute(proposal["token"], TECH)


@pytest.mark.anyio
async def test_assign_to_a_named_technician(env):
    calls, answer = env
    proposal, outcome = await _confirm(
        calls, answer, {"type": "assign_to", "ticket_id": 1234, "technician_id": 9}, "assign #1234 to Kim")
    assert '"name": "Kim Wu"' in calls["trigger"][0]["prompt"]
    assert proposal["preview"] == "Assign #1234 Printer offline to Kim Wu"
    assert calls["updates"] == [(1234, {"assigned_user_id": 9})]
    assert calls["assigned"] == [(None, 9)]
    answer["actions"] = [{"type": "assign_to", "ticket_id": 1234, "technician_id": 500}]
    assert await agent_actions.propose("assign #1234 to Bob", TECH, ticket_ids=[1234]) == []


@pytest.mark.anyio
async def test_category_task_and_review_date(env):
    calls, answer = env
    await _confirm(calls, answer, {"type": "set_category", "ticket_id": 1234, "category": "printing"},
                   "change the category of #1234 to printing")
    await _confirm(calls, answer, {"type": "add_task", "ticket_id": 1234, "text": "Order toner"}, "add a task to #1234")
    proposal, _ = await _confirm(
        calls, answer, {"type": "set_review_date", "ticket_id": 1234, "date": "2099-01-05"}, "remind me about #1234")
    assert calls["updates"][0] == (1234, {"category": "Printing"})
    assert calls["tasks"] == [{"ticket_id": 1234, "task_name": "Order toner"}]
    assert calls["updates"][1][1]["review_date"].isoformat() == "2099-01-05"
    assert "5 January 2099" in proposal["preview"]
    answer["actions"] = [{"type": "set_review_date", "ticket_id": 1234, "date": "2001-01-05"}]
    assert await agent_actions.propose("review #1234 later, set a date", TECH, ticket_ids=[1234]) == []


@pytest.mark.anyio
async def test_reply_to_the_customer_says_so_and_notifies_them(env, monkeypatch):
    calls, answer = env
    monkeypatch.setattr(agent_actions.tickets_repo, "get_ticket",
                        AsyncMock(return_value={**TICKET, "requester_id": 40}))
    proposal, _ = await _confirm(
        calls, answer, {"type": "send_reply", "ticket_id": 1234, "text": "We've ordered it."}, "reply on #1234")
    assert proposal["preview"] == "Send this reply to the customer on #1234 Printer offline: “We've ordered it.”"
    assert calls["replies"][0]["is_internal"] is False
    assert len(calls["replied"]) == 1


@pytest.mark.anyio
async def test_no_reply_can_be_sent_without_a_requester_or_on_a_billed_ticket(env, monkeypatch):
    calls, _ = env
    monkeypatch.setattr(agent_actions.tickets_repo, "get_ticket", AsyncMock(return_value={**TICKET, "company_id": None}))
    with pytest.raises(agent_actions.ActionError, match="company and a requester"):
        await agent_actions.execute(agent_actions.sign({"type": "send_reply", "ticket_id": 1234, "text": "Hi"}, 8), TECH)
    monkeypatch.setattr(agent_actions.tickets_repo, "get_ticket",
                        AsyncMock(return_value={**TICKET, "xero_invoice_number": "INV-1"}))
    with pytest.raises(agent_actions.ActionError, match="billed"):
        await agent_actions.execute(
            agent_actions.sign({"type": "log_time", "ticket_id": 1234, "minutes": 5, "text": ""}, 8), TECH)
    assert calls["replies"] == []


@pytest.mark.anyio
async def test_a_new_ticket_can_be_created_for_a_named_company(env):
    calls, answer = env
    proposal, outcome = await _confirm(
        calls, answer,
        {"type": "create_ticket", "ticket_id": None, "subject": "Replace UPS", "text": "Battery is failing", "company": "acme"},
        "create a ticket for Acme to replace the UPS", ticket_ids=())
    assert proposal["preview"] == "Create a ticket for Acme Dental: “Replace UPS”"
    assert calls["created"][0]["company_id"] == 3 and calls["created"][0]["requester_id"] == 8
    assert outcome["ticket_id"] == 77 and outcome["url"] == "/admin/tickets/77"


@pytest.mark.anyio
async def test_the_agent_asks_when_a_detail_is_missing(env):
    calls, answer = env
    answer["question"] = "How many minutes should I log?"
    plan = await agent_actions.plan("log some time on #1234", TECH, ticket_ids=[1234])
    assert plan == {"actions": [], "question": "How many minutes should I log?"}
    # Which ticket is meant needs no AI request.
    calls["trigger"].clear()
    plan = await agent_actions.plan("set it to urgent please", TECH, ticket_ids=[])
    assert "Which ticket" in plan["question"] and calls["trigger"] == []
    answer.update(actions=[{"type": "create_ticket", "subject": "New PC", "company": "beta"}], question=None)
    plan = await agent_actions.plan("create a ticket for Beta for a new PC", TECH, ticket_ids=[])
    assert plan["actions"] == [] and "Beta Legal" in plan["question"] and "Beta Plumbing" in plan["question"]


def test_agent_page_renders_action_cards():
    template = Path("app/templates/search.html").read_text(encoding="utf-8")
    assert "data-agent-action-list" in template
    script = Path("app/static/js/agent.js").read_text(encoding="utf-8")
    assert "/api/agent/actions/execute" in script
    assert "renderActions(payload.proposed_actions);" in script
