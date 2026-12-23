"""Regression tests: ``/tickets/new`` opens the create-ticket modal."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from starlette.requests import Request

from app import main as main_module
from app.features.tickets import portal_routes


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


async def _receive() -> dict[str, Any]:
    return {"type": "http.request", "body": b"", "more_body": False}


def _request() -> Request:
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/tickets/new",
        "headers": [],
        "query_string": b"",
    }
    return Request(scope, _receive)


@pytest.mark.anyio("asyncio")
async def test_tickets_new_redirects_to_list_with_modal_hash(monkeypatch):
    monkeypatch.setattr(
        main_module,
        "_require_menu_page_access",
        AsyncMock(return_value=({"id": 1}, None)),
    )

    response = await portal_routes.portal_tickets_new_redirect(_request())

    assert response.status_code == 303
    assert response.headers["location"] == "/tickets#new"


def test_tickets_page_opens_create_modal_for_new_hash():
    template = (
        Path(__file__).resolve().parents[1] / "app" / "templates" / "tickets" / "index.html"
    ).read_text(encoding="utf-8")

    assert "js/tickets_portal_list.js" in template
    script = (
        Path(__file__).resolve().parents[1]
        / "app"
        / "static"
        / "js"
        / "tickets_portal_list.js"
    ).read_text(encoding="utf-8")
    assert "window.location.hash === '#new'" in script
