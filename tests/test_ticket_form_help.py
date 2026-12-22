"""Help while a customer writes a request: cited answer, right form, missing details."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.features.tickets import portal_routes
from app.services import modules, ticket_form_help as subject

USER = {"id": 7, "company_id": 3}
SUGGESTIONS = [
    {"type": "knowledge_base", "id": 5, "title": "Reset the VPN", "url": "/knowledge-base/articles/vpn"},
    {"type": "ticket", "id": 9, "title": "Old ticket", "url": "/tickets/9"},
]


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def model(monkeypatch):
    async def trigger(_slug, payload, **_kwargs):
        model.payloads.append(payload)
        return {"status": "succeeded", "response": {"response": json.dumps(model.answer)}}

    model = SimpleNamespace(payloads=[], answer={"answer": "", "articles": [], "form": "", "questions": []})
    monkeypatch.setattr(modules, "trigger_module", trigger)
    monkeypatch.setattr(subject.ai_consent, "is_ai_allowed_for_user", AsyncMock(return_value=True))
    monkeypatch.setattr(subject.kb_repo, "get_article_by_id", AsyncMock(return_value={
        "id": 5, "is_published": True, "content": "<p>Turn it off and on.</p>"}))
    monkeypatch.setattr(subject.forms_repo, "list_forms_for_user", AsyncMock(return_value=[
        {"name": "New starter", "description": "Someone is joining", "slug": "new-starter"}]))
    monkeypatch.setattr(subject.catalog_repo, "list_items", AsyncMock(return_value=[
        {"id": 4, "name": "Laptop", "description": "Order a laptop"}]))
    return model


@pytest.mark.anyio
async def test_answer_lists_the_articles_it_used(model):
    model.answer = {"answer": "Turn it off and on.", "articles": ["A1"], "form": "", "questions": ["Which computer?"]}
    found = await subject.help_with_draft("VPN will not connect", "", USER, SUGGESTIONS)
    assert found["answer"] == "Turn it off and on."
    assert found["sources"] == [{"title": "Reset the VPN", "url": "/knowledge-base/articles/vpn"}]
    assert found["questions"] == ["Which computer?"]
    assert "Turn it off and on" in model.payloads[0]["prompt"]
    # A resolved ticket can hold internal notes; it is never read for this.
    assert "Old ticket" not in model.payloads[0]["prompt"]


@pytest.mark.anyio
async def test_answer_without_a_given_article_is_dropped(model):
    model.answer = {"answer": "Reinstall Windows.", "articles": ["A9"], "form": "F9", "questions": []}
    found = await subject.help_with_draft("VPN will not connect", "", USER, SUGGESTIONS)
    assert found == {"answer": "", "sources": [], "questions": [], "form": None}


@pytest.mark.anyio
@pytest.mark.parametrize("chosen,form", [
    ("F1", {"title": "New starter", "url": "/forms/new-starter"}),
    ("F2", {"title": "Laptop", "url": "/service-catalog/4"}),
])
async def test_the_right_form_is_offered(model, chosen, form):
    model.answer = {"answer": "", "articles": [], "form": chosen, "questions": []}
    assert (await subject.help_with_draft("Someone new starts Monday", "", USER, []))["form"] == form


@pytest.mark.anyio
async def test_opted_out_people_and_short_drafts_send_nothing(model, monkeypatch):
    assert (await subject.help_with_draft("Hi", "", USER, []))["questions"] == []
    monkeypatch.setattr(subject.ai_consent, "is_ai_allowed_for_user", AsyncMock(return_value=False))
    assert (await subject.help_with_draft("VPN will not connect", "", USER, SUGGESTIONS))["answer"] == ""
    assert model.payloads == []


@pytest.mark.anyio
async def test_a_failing_model_leaves_the_form_usable(model, monkeypatch):
    monkeypatch.setattr(modules, "trigger_module", AsyncMock(side_effect=RuntimeError("down")))
    assert (await subject.help_with_draft("VPN will not connect", "", USER, SUGGESTIONS))["answer"] == ""


@pytest.mark.anyio
async def test_route_needs_ticket_access(monkeypatch):
    monkeypatch.setattr(portal_routes, "_main", lambda: SimpleNamespace(
        _require_menu_page_access=AsyncMock(return_value=(None, "redirect"))))
    response = await portal_routes.portal_ticket_answer(SimpleNamespace())
    assert response.status_code == 403


def test_the_form_offers_the_help():
    template = open("app/templates/tickets/index.html", encoding="utf-8").read()
    script = open("app/static/js/ticket_suggestions.js", encoding="utf-8").read()
    assert "data-ticket-help-button" in template and "data-ticket-help-status" in template
    assert "/tickets/suggestions/answer" in script
