"""Filling in a custom form from a description in the person's own words."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.api.routes import forms as routes
from app.services import form_fill, modules

FIELDS = [
    {"id": 1, "field_type": "text", "label": "Name of new starter"},
    {"id": 2, "field_type": "select", "label": "Office", "options": ["Perth", "Sydney"]},
    {"id": 3, "field_type": "multiselect", "label": "Software", "options": ["Office", "Xero"]},
    {"id": 4, "field_type": "date", "label": "Start date"},
    {"id": 5, "field_type": "checkbox", "label": "Needs a laptop"},
    {"id": 6, "field_type": "password", "label": "Temporary password"},
    {"id": 7, "field_type": "number", "label": "Hours"},
    {"id": 8, "field_type": "hidden", "label": "Internal", "default_value": "x"},
]
USER = {"id": 7, "company_id": 3}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def model(monkeypatch):
    async def trigger(_slug, payload, **_kwargs):
        model.payloads.append(payload)
        return {"status": "succeeded", "response": {"response": json.dumps({"answers": model.answers})}}

    model = SimpleNamespace(payloads=[], answers=[])
    monkeypatch.setattr(modules, "trigger_module", trigger)
    monkeypatch.setattr(form_fill.ai_consent, "is_ai_allowed_for_user", AsyncMock(return_value=True))
    return model


@pytest.mark.anyio
async def test_only_valid_answers_are_filled_in(model):
    model.answers = [
        {"field": 1, "values": ["Kim Lee"]}, {"field": 2, "values": ["perth"]}, {"field": 3, "values": ["Xero", "Photoshop"]},
        {"field": 4, "values": ["2026-05-04"]}, {"field": 5, "values": ["Yes"]}, {"field": 6, "values": ["hunter2"]},
        {"field": 7, "values": ["many"]}, {"field": 8, "values": ["y"]}, {"field": 99, "values": ["z"]},
    ]
    found = await form_fill.suggest_answers({"name": "New starter"}, FIELDS, "Kim Lee starts Monday in Perth with Xero", USER)
    assert found == {1: "Kim Lee", 2: "Perth", 3: ["Xero"], 4: "2026-05-04", 5: "1"}
    prompt = model.payloads[0]["prompt"]
    assert "Temporary password" not in prompt and "Internal" not in prompt and "Sydney" in prompt


@pytest.mark.anyio
async def test_dates_are_read_against_today_and_bad_ones_left_empty(model):
    model.answers = [{"field": 4, "values": ["next Monday"]}]
    assert await form_fill.suggest_answers({"name": "x"}, FIELDS, "Kim starts next Monday", USER) == {}
    assert "today" in model.payloads[0]["prompt"].casefold()


@pytest.mark.anyio
async def test_opted_out_people_send_nothing(model, monkeypatch):
    monkeypatch.setattr(form_fill.ai_consent, "is_ai_allowed_for_user", AsyncMock(return_value=False))
    assert await form_fill.suggest_answers({"name": "x"}, FIELDS, "Kim starts Monday", USER) == {}
    assert model.payloads == []


@pytest.mark.anyio
async def test_the_form_must_be_available_to_the_person(monkeypatch):
    monkeypatch.setattr(routes.forms_repo, "get_form_by_slug", AsyncMock(return_value={"id": 4, "active": True, "name": "x"}))
    monkeypatch.setattr(routes.forms_repo, "can_access_form", AsyncMock(return_value=False))
    with pytest.raises(HTTPException) as caught:
        await routes.api_fill_form("x", routes.FormFillRequest(text="Kim starts Monday"), user=USER)
    assert caught.value.status_code == 403


def test_the_form_page_offers_it():
    template = open("app/templates/forms/submit.html", encoding="utf-8").read()
    assert "data-cf-fill" in template and "form_fill_available" in template
    assert "data-cf-fill" in open("app/static/js/forms.js", encoding="utf-8").read()
