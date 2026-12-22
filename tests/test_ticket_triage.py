"""AI triage suggestions for new tickets."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from starlette.datastructures import FormData

from app.features.tickets import admin_routes
from app.services import ticket_triage

TICKET = {"id": 7, "company_id": 3, "subject": "Outlook keeps crashing", "description": "Since today",
          "category": None, "priority": "normal", "assigned_user_id": None, "ticket_number": "1007"}


class Store:
    def __init__(self):
        self.rows: dict[int, dict] = {}
        self.decisions: list[tuple] = []

    async def get(self, ticket_id):
        row = self.rows.get(ticket_id)
        return dict(row) if row else None

    async def save(self, ticket_id, values):
        self.rows[ticket_id] = {"ticket_id": ticket_id, "missing_info": [], **values}

    async def decide(self, ticket_id, status, *, user_id):
        self.rows[ticket_id]["status"] = status
        self.decisions.append((ticket_id, status, user_id))


@pytest.fixture
def store(monkeypatch):
    store = Store()
    monkeypatch.setattr(ticket_triage.triage_repo, "get", store.get)
    monkeypatch.setattr(ticket_triage.triage_repo, "save", store.save)
    monkeypatch.setattr(ticket_triage.triage_repo, "decide", store.decide)
    monkeypatch.setattr(ticket_triage.tickets_repo, "get_ticket", AsyncMock(return_value=dict(TICKET)))
    monkeypatch.setattr(ticket_triage.ai_consent, "is_ai_allowed_for_ticket", AsyncMock(return_value=True))
    return store


def _modules(monkeypatch, response, *, status="succeeded"):
    from app.services import modules as modules_service

    calls = []

    async def trigger(slug, payload, *, background=True, on_complete=None):
        calls.append({"slug": slug, "payload": payload, "background": background})
        return {"status": status, "model": "small", "response": {"response": json.dumps(response)}}

    monkeypatch.setattr(modules_service, "trigger_module", trigger)
    monkeypatch.setattr(ticket_triage.tickets_repo, "list_ticket_categories", AsyncMock(return_value=["Email", "Network"]))
    monkeypatch.setattr(modules_service, "_load_duplicate_candidates", AsyncMock(return_value={
        5: {"id": 5, "company_id": 3, "subject": "Outlook crash", "description": "crash"},
    }))
    return calls


def test_parse_triage_only_accepts_allowed_values():
    parsed = ticket_triage.parse_triage(
        {"response": '{"category": "email", "priority": "HIGH", "duplicate_of": 5, "missing_info": [" Which device? "]}'},
        categories=["Email"], priorities=("urgent", "high", "normal", "low"), duplicate_ids=[5],
    )
    assert parsed == {"category": "Email", "priority": "high", "duplicate_of": 5, "missing_info": ["Which device?"],
                      "confidence": "low"}
    for bad in (
        {"category": "Made up", "priority": None, "duplicate_of": None, "missing_info": []},
        {"category": None, "priority": "whenever", "duplicate_of": None, "missing_info": []},
        {"category": None, "priority": None, "duplicate_of": 99, "missing_info": []},
        {"category": None, "priority": None, "duplicate_of": None, "missing_info": ["a", "b", "c", "d"]},
        {"category": None, "priority": None, "duplicate_of": None, "missing_info": "Which device?"},
    ):
        with pytest.raises(ValueError):
            ticket_triage.parse_triage(json.dumps(bad), categories=["Email"], priorities=("high",), duplicate_ids=[5])


@pytest.mark.anyio
async def test_triage_ticket_stores_validated_suggestion(store, monkeypatch):
    calls = _modules(monkeypatch, {"category": "Email", "priority": "high", "duplicate_of": 5,
                                   "missing_info": ["Which version of Outlook?"]})
    monkeypatch.setattr(ticket_triage, "suggest_assignee", AsyncMock(return_value={
        "user_id": 9, "name": "Sam", "reason": "Resolved 4 Email tickets in the last six months; 1 open now."}))

    result = await ticket_triage.triage_ticket(7)

    assert calls[0]["slug"] == "ollama" and calls[0]["background"] is False
    assert calls[0]["payload"]["usage_feature"] == "ticket_triage"
    assert calls[0]["payload"]["format"] == "json"
    assert 'Allowed categories: ["Email", "Network"]' in calls[0]["payload"]["prompt"]
    assert "Allowed duplicate ticket IDs: [5]" in calls[0]["payload"]["prompt"]
    assert result["status"] == "pending"
    assert result["category"] == "Email" and result["priority"] == "high" and result["duplicate_of"] == 5
    assert result["assignee_user_id"] == 9
    assert result["missing_info"] == ["Which version of Outlook?"]


@pytest.mark.anyio
async def test_existing_suggestion_is_not_rerun_unless_forced(store, monkeypatch):
    store.rows[7] = {"ticket_id": 7, "status": "dismissed", "missing_info": []}
    calls = _modules(monkeypatch, {"category": None, "priority": None, "duplicate_of": None, "missing_info": []})
    assert (await ticket_triage.triage_ticket(7))["status"] == "dismissed"
    assert calls == []


@pytest.mark.anyio
async def test_opted_out_ticket_is_never_sent(store, monkeypatch):
    calls = _modules(monkeypatch, {})
    monkeypatch.setattr(ticket_triage.ai_consent, "is_ai_allowed_for_ticket", AsyncMock(return_value=False))
    result = await ticket_triage.triage_ticket(7)
    assert calls == []
    assert result["status"] == "skipped"


@pytest.mark.anyio
async def test_invalid_model_answer_is_stored_as_failed(store, monkeypatch):
    _modules(monkeypatch, {"category": "Nonsense", "priority": None, "duplicate_of": None, "missing_info": []})
    result = await ticket_triage.triage_ticket(7)
    assert result["status"] == "failed"
    assert result["error"] == "The AI model returned an invalid answer."


@pytest.mark.anyio
async def test_suggest_assignee_prefers_most_resolved_then_lighter_load(monkeypatch):
    monkeypatch.setattr(ticket_triage.triage_repo, "resolvers_for_category", AsyncMock(return_value=[
        {"user_id": 1, "resolved": 6}, {"user_id": 2, "resolved": 6}, {"user_id": 3, "resolved": 9},
    ]))
    monkeypatch.setattr(ticket_triage.triage_repo, "resolvers_for_company", AsyncMock(return_value=[]))
    monkeypatch.setattr(ticket_triage.technician_availability, "away", AsyncMock(return_value=set()))
    monkeypatch.setattr(ticket_triage.technician_availability, "on_call_out_of_hours", AsyncMock(return_value=None))
    loads = {1: 5, 2: 1, 3: 0}
    monkeypatch.setattr(ticket_triage.triage_repo, "open_ticket_count", AsyncMock(side_effect=lambda uid: loads[uid]))

    async def permission(user_id, key):
        return user_id != 3  # user 3 can no longer be assigned tickets

    monkeypatch.setattr(ticket_triage.membership_repo, "user_has_role_permission", permission)
    monkeypatch.setattr(ticket_triage.users_repo, "get_user_by_id", AsyncMock(return_value={
        "id": 2, "first_name": "Alex", "last_name": "Lee"}))

    result = await ticket_triage.suggest_assignee(TICKET, "Email")

    assert result == {"user_id": 2, "name": "Alex Lee",
                      "reason": "Resolved 6 Email tickets in the last six months; 1 open now."}


@pytest.mark.anyio
async def test_apply_updates_only_ticked_fields_and_records_decision(store, monkeypatch):
    store.rows[7] = {"ticket_id": 7, "status": "pending", "category": "Email", "priority": "high",
                     "assignee_user_id": 9, "missing_info": []}
    update = AsyncMock()
    monkeypatch.setattr(ticket_triage.tickets_repo, "update_ticket", update)
    monkeypatch.setattr(ticket_triage.membership_repo, "user_has_role_permission", AsyncMock(return_value=True))

    changes = await ticket_triage.apply(7, ["priority", "assignee", "status"], user={"id": 4})

    update.assert_awaited_once_with(7, priority="high", assigned_user_id=9)
    assert changes == {"before": {"priority": "normal", "assigned_user_id": None},
                       "after": {"priority": "high", "assigned_user_id": 9}}
    assert store.decisions == [(7, "applied", 4)]


@pytest.mark.anyio
async def test_apply_refuses_handled_suggestions_and_unassignable_users(store, monkeypatch):
    store.rows[7] = {"ticket_id": 7, "status": "dismissed", "missing_info": []}
    with pytest.raises(ticket_triage.TriageError):
        await ticket_triage.apply(7, ["category"], user={"id": 4})
    store.rows[7] = {"ticket_id": 7, "status": "pending", "assignee_user_id": 9, "missing_info": []}
    monkeypatch.setattr(ticket_triage.membership_repo, "user_has_role_permission", AsyncMock(return_value=False))
    with pytest.raises(ticket_triage.TriageError):
        await ticket_triage.apply(7, ["assignee"], user={"id": 4})


@pytest.mark.anyio
async def test_present_hides_values_the_ticket_already_has(store, monkeypatch):
    store.rows[7] = {"ticket_id": 7, "status": "pending", "category": "Email", "priority": "normal",
                     "assignee_user_id": None, "duplicate_of": None, "missing_info": ["Which device?"]}
    view = await ticket_triage.present({**TICKET, "category": "Email"})
    assert view["category"] is None and view["priority"] is None
    assert view["has_changes"] is False
    assert view["missing_info"] == ["Which device?"]


def test_schedule_is_off_when_setting_disabled(monkeypatch):
    monkeypatch.setattr(ticket_triage, "get_settings", lambda: SimpleNamespace(ticket_ai_triage_enabled=False))
    ticket_triage.schedule_triage(7, delay=0)
    assert 7 not in ticket_triage._pending


class _FormRequest(SimpleNamespace):
    async def form(self):
        return self._form


@pytest.fixture
def routes(monkeypatch):
    audits = []

    async def require(_request):
        return {"id": 4}, None

    monkeypatch.setattr(admin_routes, "_main", lambda: SimpleNamespace(_require_helpdesk_page=require))
    monkeypatch.setattr(admin_routes.tickets_repo, "get_ticket", AsyncMock(return_value=dict(TICKET)))
    monkeypatch.setattr(admin_routes.audit_service, "record", AsyncMock(side_effect=lambda **kw: audits.append(kw)))
    monkeypatch.setattr(admin_routes.tickets_service, "schedule_ticket_ai_refresh", lambda ticket_id: None)
    monkeypatch.setattr(admin_routes.tickets_service, "broadcast_ticket_event", AsyncMock())
    monkeypatch.setattr(admin_routes.tickets_service, "emit_ticket_details_updated_event", AsyncMock())
    return audits


@pytest.mark.anyio
async def test_apply_route_applies_ticked_fields_and_audits(routes, monkeypatch):
    apply = AsyncMock(return_value={"before": {"priority": "normal"}, "after": {"priority": "high"}})
    monkeypatch.setattr(ticket_triage, "apply", apply)
    request = _FormRequest(_form=FormData([("apply", "priority"), ("apply", "category")]))

    response = await admin_routes.admin_apply_ticket_triage(7, request)

    assert response.status_code == 303
    assert apply.await_args.args[:2] == (7, ["priority", "category"])
    assert routes[0]["action"] == "ticket.triage.apply"
    assert routes[0]["after"] == {"priority": "high"}


@pytest.mark.anyio
async def test_dismiss_route_reports_already_handled(routes, monkeypatch):
    monkeypatch.setattr(ticket_triage, "dismiss", AsyncMock(side_effect=ticket_triage.TriageError("handled")))
    response = await admin_routes.admin_dismiss_ticket_triage(7, _FormRequest(_form=FormData()))
    assert response.status_code == 303
    assert routes == []


def test_ticket_page_shows_triage_card_and_ask_button():
    template = Path("app/templates/admin/ticket_detail.html").read_text(encoding="utf-8")
    assert 'action="/admin/tickets/{{ ticket.id }}/triage/apply"' in template
    assert 'formaction="/admin/tickets/{{ ticket.id }}/triage/dismiss"' in template
    assert 'name="apply" value="assignee"' in template
    assert "data-ticket-triage-ask" in template
    script = Path("app/static/js/ticket_detail.js").read_text(encoding="utf-8")
    assert "initialiseTriageQuestions();" in script


def test_new_tickets_schedule_triage():
    source = Path("app/services/tickets.py").read_text(encoding="utf-8")
    start = source.index("async def create_ticket(")
    body = source[start:source.index("async def _run_ticket_created_automations", start)]
    assert "ticket_triage.schedule_triage(new_ticket_id)" in body
    assert body.index("if trigger_automations:\n        await _run_ticket_created_automations") < body.index("schedule_triage")
