"""The page behind a quote's link, and what it does and doesn't show."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from app import main
from app.core.database import db
from app.security import csrf
from app.services import quote_acceptance as acceptance


@pytest.fixture
def client(monkeypatch):
    async def nothing(*args, **kwargs):
        return None

    for name in ("connect", "disconnect", "run_migrations"):
        monkeypatch.setattr(db, name, nothing)
    monkeypatch.setattr(main.scheduler_service, "start", nothing)
    monkeypatch.setattr(main.scheduler_service, "stop", nothing)
    monkeypatch.setattr(main.settings, "enable_csrf", True)
    with TestClient(main.app, follow_redirects=False) as test_client:
        yield test_client


@pytest.fixture
def view(monkeypatch):
    quote_view = acceptance.QuoteView(
        quote={"quote_number": "QUO123", "company_id": 7, "user_id": 2, "assigned_user_id": 3, "name": None,
               "assigned_user_email": "tech@msp.example", "po_number": None, "magic_link_token": "tok",
               "expires_at": datetime.now(timezone.utc) + timedelta(days=5)},
        company={"id": 7, "name": "Example Pty Ltd", "address": "9 Secret Lane", "require_po": 0},
        items=[{"id": 1, "product_id": 5, "quantity": 2, "price": Decimal("50.00"), "line_total": Decimal("100.00"),
                "product_name": "<b>Widget</b>", "sku": "W-1", "stock": 0, "subscription_category_id": None}],
        freight=Decimal("12.00"),
        response=None,
    )

    async def load(token):
        return quote_view if token == "tok" else None

    monkeypatch.setattr(acceptance, "load", load)
    return quote_view


def test_page_shows_the_quote_and_nothing_private(client, view):
    response = client.get("/quotes/magic/tok")
    assert response.status_code == 200
    assert "$112.00" in response.text
    assert "&lt;b&gt;Widget&lt;/b&gt;" in response.text
    assert "Accept quote" in response.text and "Download PDF" in response.text
    assert "Secret Lane" not in response.text and "tech@msp.example" not in response.text
    assert "no-store" in response.headers["cache-control"]
    assert response.headers["referrer-policy"] == "no-referrer"
    assert "noindex" in response.headers["x-robots-tag"]


def test_accepted_page_does_not_name_who_accepted(client, view):
    view.response = {"response": "accepted", "name": "Sam Lee", "email": "sam@example.com",
                     "responded_at": datetime.now(timezone.utc)}
    text = client.get("/quotes/magic/tok?do=accept").text
    assert "was accepted on" in text
    assert "Sam Lee" not in text and "sam@example.com" not in text
    assert "Email me a code" not in text


def test_unknown_link_is_not_found(client, view):
    assert client.get("/quotes/magic/nope").status_code == 404
    assert client.get("/quotes/magic/nope/pdf").status_code == 404
    assert client.post("/quotes/magic/nope/accept", data={}).status_code == 404


def test_form_errors_keep_what_was_typed(client, view):
    response = client.post("/quotes/magic/tok/accept", data={"name": "Sam Lee"})
    assert response.status_code == 400
    assert 'value="Sam Lee"' in response.text
    assert "Enter your work email address." in response.text


def test_asking_for_a_code_moves_on_to_entering_it(client, view, monkeypatch):
    async def request_code(quote_view, form):
        return "ref-1"

    monkeypatch.setattr(acceptance, "request_code", request_code)
    response = client.post("/quotes/magic/tok/accept", data={"name": "Sam"})
    assert response.status_code == 303
    assert response.headers["location"] == "/quotes/magic/tok?confirm=ref-1"


def test_quote_links_need_no_session_but_the_rest_of_quotes_does():
    assert "/quotes/magic/" in csrf.DEFAULT_EXEMPT_PREFIXES
    assert not any("/quotes/load/QUO1".startswith(prefix) for prefix in csrf.DEFAULT_EXEMPT_PREFIXES)
