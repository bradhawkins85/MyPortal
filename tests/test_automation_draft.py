"""Automations drafted from a plain-English description."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.features.automations import handlers
from app.features.automations.routes import router
from app.services import automation_draft, automations, modules

ACTIONS = [
    {"slug": "update-ticket", "name": "Update Ticket", "description": "Update fields",
     "payload_schema": {"fields": [{"name": "ticket_id", "type": "string"}, {"name": "priority", "type": "string"},
                                   {"name": "assigned_user_id", "type": "string"}]}},
    {"slug": "add-ticket-reply", "name": "Add Ticket Reply", "description": "Reply",
     "payload_schema": {"fields": [{"name": "ticket_id", "type": "string", "required": True}, {"name": "body", "type": "string", "required": True},
                                   {"name": "is_internal", "type": "boolean"}, {"name": "minutes_spent", "type": "integer"}]}},
]


def answer(**changes):
    return {
        "name": "Raise VPN tickets", "description": "Makes VPN tickets urgent", "kind": "event", "trigger": "tickets.created", "cron": "",
        "conditions": [{"field": "ticket.subject", "operator": "contains", "value": "VPN"}],
        "actions": [{"module": "update-ticket", "note": "Make it urgent", "settings": [{"name": "priority", "value": "urgent"}]}],
        "not_covered": [], **changes,
    }


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def model(monkeypatch):
    async def trigger(_slug, payload, **_kwargs):
        model.payloads.append(payload)
        reply = model.answers.pop(0) if len(model.answers) > 1 else model.answers[0]
        return {"status": "succeeded", "response": {"response": json.dumps(reply)}}

    model = SimpleNamespace(payloads=[], answers=[answer()])
    monkeypatch.setattr(modules, "trigger_module", trigger)
    monkeypatch.setattr(modules, "list_trigger_action_modules", AsyncMock(return_value=ACTIONS))
    monkeypatch.setattr(automation_draft.scheduling, "list_technicians",
                        AsyncMock(return_value=[{"id": 4, "first_name": "Kim", "last_name": "Lee", "email": "kim@example.test"}]))
    monkeypatch.setattr(automation_draft.tickets_service, "list_status_definitions",
                        AsyncMock(return_value=[SimpleNamespace(tech_status="open")]))
    monkeypatch.setattr(automation_draft, "_check_modules", lambda data: None)
    return model


@pytest.mark.anyio
async def test_a_description_becomes_an_automation_that_is_off(model):
    draft = await automation_draft.write("Make new VPN tickets urgent")
    made = draft.automation
    assert made["status"] == "inactive" and made["trigger_event"] == "tickets.created"
    assert made["trigger_filters"] == {"all": [{"contains": {"ticket.subject": "VPN"}}]}
    assert made["action_payload"]["actions"][0] == {
        "module": "update-ticket", "order": 0, "note": "Make it urgent", "payload": {"ticket_id": "{{ticket.id}}", "priority": "urgent"}}
    assert draft.todo == []
    prompt = model.payloads[0]["prompt"]
    assert "Kim Lee" in prompt and "kim@example.test" not in prompt and "webhook.delivered" not in prompt and "tickets.closed" in prompt and "tickets.assigned" in prompt


@pytest.mark.anyio
@pytest.mark.parametrize("bad", [
    {"trigger": "tickets.teleported"},
    {"conditions": [{"field": "ticket.colour", "operator": "equals", "value": "red"}]},
    {"conditions": [{"field": "ticket.subject", "operator": "looks_like", "value": "x"}]},
    {"actions": [{"module": "format-disk", "note": "", "settings": []}]},
    {"actions": [{"module": "update-ticket", "note": "Make it urgent", "settings": [{"name": "colour", "value": "red"}]}]},
    {"actions": [{"module": "add-ticket-reply", "note": "", "settings": [{"name": "minutes_spent", "value": "lots"}]}]},
    {"actions": []},
    {"kind": "scheduled", "trigger": "", "cron": "every day"},
])
async def test_an_answer_that_does_not_fit_is_corrected_not_loosened(model, bad):
    model.answers = [answer(**bad), answer()]
    draft = await automation_draft.write("Make new VPN tickets urgent")
    assert len(model.payloads) == 2 and draft.automation["trigger_filters"]["all"]
    model.answers = [answer(**bad)]
    with pytest.raises(automation_draft.DraftUnavailable):
        await automation_draft.write("Make new VPN tickets urgent")


@pytest.mark.anyio
async def test_missing_settings_and_uncovered_parts_are_listed(model):
    model.answers = [answer(actions=[{"module": "add-ticket-reply", "note": "", "settings": [{"name": "is_internal", "value": "true"}]}],
                            not_covered=["Phoning the customer"])]
    draft = await automation_draft.write("Leave a note and phone the customer")
    assert draft.automation["action_payload"]["actions"][0]["payload"]["is_internal"] is True
    assert any("Body" in item or "body" in item for item in draft.todo) and "Phoning the customer" in " ".join(draft.todo)


@pytest.mark.anyio
async def test_a_schedule_is_supported(model):
    model.answers = [answer(kind="scheduled", trigger="", cron="0 8 * * 1")]
    made = (await automation_draft.write("Every Monday at 8 make VPN tickets urgent")).automation
    assert made["kind"] == "scheduled" and made["cron_expression"] == "0 8 * * 1" and made["trigger_event"] is None


@pytest.mark.anyio
async def test_the_test_run_counts_recent_matches_and_does_nothing_else(model, monkeypatch):
    draft = await automation_draft.write("Make new VPN tickets urgent")
    simulate = AsyncMock(return_value={"scanned": 200, "matched": 2, "tickets": [
        {"id": 1, "subject": "VPN down"}, {"id": 2, "subject": "VPN slow"}]})
    monkeypatch.setattr(automations, "simulate_event_ticket_automation", simulate)
    trial = await automation_draft.test_run(draft.automation)
    assert trial["matched"] == 2 and trial["examples"][0]["subject"] == "VPN down"
    assert await automation_draft.test_run({**draft.automation, "trigger_event": "webhook.delivered"}) is None


@pytest.mark.anyio
async def test_the_page_opens_the_editor_without_saving(model, monkeypatch):
    main = SimpleNamespace(_require_super_admin_page=AsyncMock(return_value=({"id": 1}, None)))
    monkeypatch.setattr(handlers, "_main", lambda: main)
    monkeypatch.setattr(automation_draft, "test_run", AsyncMock(return_value={"scanned": 5, "matched": 1, "examples": []}))
    create = AsyncMock()
    monkeypatch.setattr("app.repositories.automations.create_automation", create)
    shown = AsyncMock()
    monkeypatch.setattr(handlers, "_render_automation_form", shown)
    request = SimpleNamespace(form=AsyncMock(return_value={"request": "Make new VPN tickets urgent"}))
    await handlers.admin_draft_automation(request)
    assert shown.await_args.kwargs["form_values"]["triggerEvent"] == "tickets.created"
    assert shown.await_args.kwargs["draft"]["trial"]["matched"] == 1
    create.assert_not_awaited()
    assert "/admin/automations/draft" in {route.path for route in router.routes}


def test_offered_fields_are_ones_the_editor_suggests():
    editor = Path("app/static/js/automation.js").read_text(encoding="utf-8")
    assert all(f"'{field}'" in editor for field in automation_draft.FIELDS)


@pytest.mark.anyio
async def test_the_editor_shows_the_draft_and_what_is_left(monkeypatch):
    from test_automation_editor_page import render_environment

    html = render_environment().get_template("admin/automations_create_event.html").render(
        can_draft=True, csrf_token="tok", form_values={}, automation_trigger_options=[], automation_modules=[],
        draft={"request": "<b>x</b>", "ready": True, "todo": ["Not included: phoning <i>them</i>"],
               "trial": {"scanned": 50, "matched": 1, "examples": [{"id": 3, "number": "1003", "subject": "<script>"}]}},
    )
    assert "not saved" in html and "1 of your last 50" in html and "#1003" in html
    assert "<script>" not in html.split("af-describe__list")[1].split("</ul>")[0] and "<i>them" not in html
