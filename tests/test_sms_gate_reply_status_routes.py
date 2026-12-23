from __future__ import annotations

import base64
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, unquote, urlparse

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.datastructures import FormData

from app import main
from app.api.dependencies.auth import get_current_user
from app.features.sms_gateway import ticket_replies as routes
from app.services.sms_gate import ticket_replies
from app.services.sms_gate.config import SMSGateNotConfigured
from app.services.sms_gate.sending import SendResult

ROOT = Path(__file__).resolve().parents[1]


def _status() -> ticket_replies.ReplySMSStatus:
    return ticket_replies.ReplySMSStatus(
        reply_id=81,
        state="failed",
        label="SMS failed",
        variant="danger",
        error="No signal",
        can_retry=True,
        recipients=(
            ticket_replies.ReplySMSRecipient(
                "+61400111222", "failed", "No signal", datetime(2026, 1, 2, 3, 4, tzinfo=timezone.utc)
            ),
        ),
    )


def _client(monkeypatch) -> TestClient:
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[get_current_user] = lambda: {"id": 5, "is_super_admin": True}
    return TestClient(app)


def test_status_endpoint_returns_reply_statuses(monkeypatch):
    monkeypatch.setattr(routes.tickets_repo, "get_ticket", AsyncMock(return_value={"id": 12}))
    monkeypatch.setattr(ticket_replies, "reply_sms_statuses", AsyncMock(return_value={81: _status()}))
    client = _client(monkeypatch)
    # The module dependency is built per call; override whatever the router holds.
    for dep in routes.router.dependencies:
        client.app.dependency_overrides[dep.dependency] = lambda: {}
    response = client.get("/api/tickets/12/sms-status")
    assert response.status_code == 200
    reply = response.json()["replies"][0]
    assert reply["reply_id"] == 81 and reply["state"] == "failed" and reply["variant"] == "danger"
    assert reply["can_retry"] is True
    assert reply["recipients"][0]["phone_number"] == "…222"
    assert "+61400111222" not in response.text
    assert reply["recipients"][0]["at"].startswith("2026-01-02T03:04")


def test_status_endpoint_404_for_missing_ticket(monkeypatch):
    monkeypatch.setattr(routes.tickets_repo, "get_ticket", AsyncMock(return_value=None))
    statuses = AsyncMock(return_value={})
    monkeypatch.setattr(ticket_replies, "reply_sms_statuses", statuses)
    client = _client(monkeypatch)
    for dep in routes.router.dependencies:
        client.app.dependency_overrides[dep.dependency] = lambda: {}
    assert client.get("/api/tickets/404/sms-status").status_code == 404
    statuses.assert_not_awaited()


class _Request:
    def __init__(self, accept: str = "") -> None:
        self.headers = {"accept": accept} if accept else {}

    async def form(self, **_kwargs):
        return FormData()


def _messages(response) -> list[str]:
    parsed = urlparse(response.headers.get("location", ""))
    values = [v for vs in parse_qs(parsed.query).values() for v in vs]
    for cookie in response.headers.getlist("set-cookie"):
        encoded = cookie.split("=", 1)[1].split(";", 1)[0]
        values.append(base64.b64decode(unquote(encoded)).decode("utf-8"))
    return [unquote(v) for v in values]


def _has(response, text: str) -> bool:
    return any(text in value for value in _messages(response))


def _setup(monkeypatch, *, reply_ticket_id: int = 12, outcome=None, error=None):
    monkeypatch.setattr(main, "_require_helpdesk_page", AsyncMock(return_value=({"id": 5}, None)))
    monkeypatch.setattr(routes, "parse_csrf_form", AsyncMock(return_value=FormData()))
    monkeypatch.setattr(
        routes.tickets_repo, "get_reply_by_id", AsyncMock(return_value={"id": 81, "ticket_id": reply_ticket_id})
    )
    retry = AsyncMock(
        side_effect=error, return_value=outcome or SendResult("queued", "g1", [1], None)
    )
    monkeypatch.setattr(ticket_replies, "retry_reply_sms", retry)
    return retry


@pytest.mark.asyncio
async def test_retry_post_requires_reply_on_ticket(monkeypatch):
    retry = _setup(monkeypatch, reply_ticket_id=99)
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as caught:
        await routes.retry_ticket_reply_sms(12, 81, _Request())
    assert caught.value.status_code == 404
    retry.assert_not_awaited()


@pytest.mark.asyncio
async def test_retry_post_json_and_redirect(monkeypatch):
    retry = _setup(monkeypatch)
    response = await routes.retry_ticket_reply_sms(12, 81, _Request("application/json"))
    assert response.status_code == 200
    assert b'"queued"' in response.body
    retry.assert_awaited_with(ticket_id=12, reply_id=81, sent_by_user_id=5)

    response = await routes.retry_ticket_reply_sms(12, 81, _Request())
    assert response.status_code == 303
    assert response.headers["location"].startswith("/admin/tickets/12#reply-81")
    assert _has(response, "Sending the SMS again.")


@pytest.mark.asyncio
async def test_retry_outcomes_are_not_errors(monkeypatch):
    _setup(monkeypatch, outcome=ticket_replies.RetryOutcome.NOTHING_TO_RETRY)
    response = await routes.retry_ticket_reply_sms(12, 81, _Request("application/json"))
    assert response.status_code == 200 and b"nothing_to_retry" in response.body
    _setup(monkeypatch, outcome=ticket_replies.RetryOutcome.BUSY)
    response = await routes.retry_ticket_reply_sms(12, 81, _Request("application/json"))
    assert response.status_code == 200 and b"busy" in response.body
    _setup(monkeypatch, outcome=SendResult("failed", None, [1], "No signal"))
    response = await routes.retry_ticket_reply_sms(12, 81, _Request())
    assert _has(response, "The SMS failed again: No signal")


@pytest.mark.asyncio
async def test_retry_not_configured_returns_503(monkeypatch):
    _setup(monkeypatch, error=SMSGateNotConfigured("x"))
    response = await routes.retry_ticket_reply_sms(12, 81, _Request("application/json"))
    assert response.status_code == 503
    response = await routes.retry_ticket_reply_sms(12, 81, _Request())
    assert response.status_code == 303
    assert _has(response, "SMS Gate isn't set up.")


def test_timeline_template_has_sms_pill_and_retry():
    html = (ROOT / "app/templates/admin/ticket_detail.html").read_text(encoding="utf-8")
    assert "data-reply-sms-status" in html
    assert "data-reply-sms-status-url" in html
    form = html[html.index("data-reply-sms-retry>") :]
    form = form[: form.index("</form>")]
    assert 'name="_csrf"' in form
    assert 'status--{{ sms_status.variant }}' in html
    portal = (ROOT / "app/templates/tickets/detail.html")
    if portal.exists():
        assert "data-reply-sms" not in portal.read_text(encoding="utf-8")


def _permissions(monkeypatch, granted: set[str]):
    async def has_permission(user_id: int, permission: str) -> bool:
        return permission in granted

    monkeypatch.setattr(main.membership_repo, "user_has_permission_in_any_company", has_permission)


def _auth_client(monkeypatch, user: dict, granted: set[str]) -> TestClient:
    _permissions(monkeypatch, granted)
    monkeypatch.setattr(routes.tickets_repo, "get_ticket", AsyncMock(return_value={"id": 12}))
    statuses = AsyncMock(return_value={81: _status()})
    monkeypatch.setattr(ticket_replies, "reply_sms_statuses", statuses)
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[get_current_user] = lambda: user
    for dep in routes.router.dependencies:
        app.dependency_overrides[dep.dependency] = lambda: {}
    client = TestClient(app)
    client.statuses = statuses  # type: ignore[attr-defined]
    return client


@pytest.mark.parametrize(
    "granted",
    [{"helpdesk.technician"}, set()],
    ids=["customer-with-menu-tickets-mapping", "non-technician"],
)
def test_status_endpoint_refuses_non_technicians(monkeypatch, granted):
    client = _auth_client(monkeypatch, {"id": 7}, granted)
    response = client.get("/api/tickets/12/sms-status")
    assert response.status_code == 403
    client.statuses.assert_not_awaited()
    assert "222" not in response.text


def test_status_endpoint_allows_real_technician(monkeypatch):
    client = _auth_client(monkeypatch, {"id": 8}, {"company.switch_all"})
    assert client.get("/api/tickets/12/sms-status").status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("granted", [{"helpdesk.technician"}, set()])
async def test_retry_refuses_non_technicians(monkeypatch, granted):
    from fastapi import HTTPException

    _permissions(monkeypatch, granted)
    monkeypatch.setattr(main, "_require_authenticated_user", AsyncMock(return_value=({"id": 7}, None)))
    retry = AsyncMock()
    monkeypatch.setattr(ticket_replies, "retry_reply_sms", retry)
    request = type("R", (), {"state": type("S", (), {})(), "headers": {}})()
    with pytest.raises(HTTPException) as caught:
        await routes.retry_ticket_reply_sms(12, 81, request)
    assert caught.value.status_code == 403
    retry.assert_not_awaited()


@pytest.mark.asyncio
async def test_retry_allows_real_technician(monkeypatch):
    _permissions(monkeypatch, {"company.switch_all"})
    monkeypatch.setattr(main, "_require_authenticated_user", AsyncMock(return_value=({"id": 8}, None)))
    monkeypatch.setattr(routes, "parse_csrf_form", AsyncMock(return_value=FormData()))
    monkeypatch.setattr(routes.tickets_repo, "get_reply_by_id", AsyncMock(return_value={"id": 81, "ticket_id": 12}))
    retry = AsyncMock(return_value=SendResult("queued", "g", [1], None))
    monkeypatch.setattr(ticket_replies, "retry_reply_sms", retry)
    request = type("R", (), {"state": type("S", (), {})(), "headers": {"accept": "application/json"}})()
    response = await routes.retry_ticket_reply_sms(12, 81, request)
    assert response.status_code == 200
    retry.assert_awaited_once()
