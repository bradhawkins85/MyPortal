from __future__ import annotations

import base64
import math
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
from loguru import logger
import pytest
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient

from app import main
from app.api.dependencies.auth import get_current_user
from app.features.sms_gateway import inbox as routes
from app.repositories import sms_message_attachments, sms_messages, ticket_attachments
from app.security.sms_crypto import SMSCryptoNotConfigured
from app.services.sms_gate import banner, health as health_module, media
from app.services.sms_gate import inbox as inbox_service
from app.services.sms_gate.client import OutboundAttachment, SMSGateClient
from app.services.sms_gate.config import SMSGateNotConfigured
from app.services.sms_gate.health import DeviceStatus, SMSGateHealth
from app.services.sms_gate.sending import SendResult

NOW = datetime(2026, 12, 9, 12, 0, 0)
NUMBER = "+61400111222"


def _device(stale=False):
    return DeviceStatus("d", "Phone", None, stale)


def _page(rows=(), total=0):
    return sms_messages.MessagePage(
        rows=list(rows), total=total, page=1, page_size=25, name_scan_capped=False
    )


@pytest.fixture(autouse=True)
def _reset_banner():
    banner.reset_cache()
    yield
    banner.reset_cache()


class Env:
    pass


@pytest.fixture
def env(monkeypatch):
    e = Env()
    e.user = {"id": 9}
    e.granted = {"company.switch_all"}

    async def has_permission(user_id: int, permission: str) -> bool:
        return permission in e.granted

    async def auth(request):
        return e.user, None

    monkeypatch.setattr(main, "_require_authenticated_user", auth)
    monkeypatch.setattr(main.membership_repo, "user_has_permission", has_permission)
    e.render = AsyncMock(return_value=HTMLResponse("ok"))
    monkeypatch.setattr(main, "_render_template", e.render)
    e.list = AsyncMock(return_value=_page())
    monkeypatch.setattr(sms_messages, "list_messages", e.list)
    e.send = AsyncMock(return_value=SendResult("queued", "g", [1, 2], None))
    monkeypatch.setattr(inbox_service, "send_inbox_message", e.send)
    e.health = AsyncMock(
        return_value=SMSGateHealth(True, True, True, (_device(),), (), "", ())
    )
    monkeypatch.setattr(health_module, "check_health", e.health)
    e.get = AsyncMock(return_value=None)
    monkeypatch.setattr(sms_messages, "get_message", e.get)
    e.load = AsyncMock(return_value=None)
    monkeypatch.setattr(media, "load_picture", e.load)
    monkeypatch.setattr(routes, "_utcnow", lambda: NOW)
    monkeypatch.setattr(routes.sending, "is_enabled", lambda: True)
    e.module = {"slug": "sms-gateway", "enabled": True}
    monkeypatch.setattr(routes.modules_service, "get_module", AsyncMock(side_effect=lambda slug, **kw: e.module))
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[get_current_user] = lambda: e.user
    e.app = app
    e.client = TestClient(app)
    return e


def _extra(env) -> dict:
    return env.render.await_args.kwargs["extra"]


@pytest.mark.parametrize(
    "method,url",
    [
        ("get", "/admin/sms"),
        ("post", "/admin/sms/send"),
        ("get", "/api/sms/connection"),
        ("get", "/api/sms/messages/1"),
        ("get", "/api/sms/messages/1/media/2"),
    ],
)
def test_customer_is_refused_everywhere(env, method, url):
    env.granted = {"helpdesk.technician"}
    response = getattr(env.client, method)(url)
    assert response.status_code == 403
    env.list.assert_not_awaited()
    env.send.assert_not_awaited()
    env.health.assert_not_awaited()
    env.get.assert_not_awaited()
    env.load.assert_not_awaited()
    env.granted = {"company.switch_all"}
    assert env.client.get("/admin/sms").status_code == 200


def test_page_passes_filters_to_repository(env):
    rows = [
        {"id": 1, "direction": "inbound", "status": "received", "body": "hi", "occurred_at": NOW}
    ]
    env.list.return_value = _page(rows, total=120)
    response = env.client.get(
        "/admin/sms?q=ann&direction=inbound&status=failed&range=7d&sort=oldest&page=2&page_size=50"
    )
    assert response.status_code == 200
    env.list.assert_awaited_once_with(
        sms_messages.MessageFilters(
            direction="inbound",
            status="failed",
            since=datetime(2026, 12, 2, 12, 0, 0),
            query="ann",
        ),
        sort="oldest",
        page=2,
        page_size=50,
    )
    extra = _extra(env)
    assert env.render.await_args.args[0] == "admin/sms_inbox.html"
    assert all(isinstance(row, routes.InboxRow) for row in extra["rows"])
    assert extra["total_pages"] == math.ceil(120 / 50)
    assert extra["filters"]["range"] == "7d"


def test_hostile_params_fall_back(env):
    response = env.client.get(
        "/admin/sms",
        params={
            "direction": "x",
            "status": "';--",
            "range": "forever",
            "sort": "id desc",
            "page": "abc",
            "page_size": "-1",
            "q": "%'",
        },
    )
    assert response.status_code == 200
    env.list.assert_awaited_once_with(
        sms_messages.MessageFilters(direction=None, status=None, since=None, query="%'"),
        sort="newest",
        page=1,
        page_size=25,
    )


def test_huge_page_falls_back_to_first_page(env):
    assert env.client.get("/admin/sms?page=99999999999999999999").status_code == 200
    assert env.list.await_args.kwargs["page"] == 1
    env.client.get("/admin/sms?page=10000")
    assert env.list.await_args.kwargs["page"] == 10_000
    env.client.get("/admin/sms?page=10001")
    assert env.list.await_args.kwargs["page"] == 1


def test_number_search_without_keys_is_reported(env):
    env.list.side_effect = SMSCryptoNotConfigured("no keys")
    assert env.client.get("/admin/sms?q=0400111222").status_code == 200
    extra = _extra(env)
    assert extra["search_needs_keys"] is True
    assert extra["rows"] == []


def test_compose_flag_opens_modal_without_js(env):
    env.client.get("/admin/sms?compose=1")
    assert _extra(env)["compose_open"] is True
    env.client.get("/admin/sms")
    assert _extra(env)["compose_open"] is False
    compose = _extra(env)["compose"]
    assert compose["max_recipients"] == 20 and compose["max_pictures"] == 5
    assert compose["max_picture_mb"] == 10 and compose["max_chars"] == 1600


@pytest.mark.parametrize("configured,state", [(False, "not_configured"), (True, "checking")])
def test_page_render_makes_no_network_call(env, monkeypatch, configured, state):
    env.health.side_effect = AssertionError("network")
    for name in dir(SMSGateClient):
        if not name.startswith("_") and callable(getattr(SMSGateClient, name)):
            monkeypatch.setattr(SMSGateClient, name, MagicMock(side_effect=AssertionError("network")))
    monkeypatch.setattr(banner, "load_config", lambda: object() if configured else None)
    assert env.client.get("/admin/sms").status_code == 200
    assert _extra(env)["banner"].state == state


@pytest.mark.parametrize(
    "report,state",
    [
        (SMSGateHealth(True, True, True, (_device(),), (), "", ()), "ok"),
        (SMSGateHealth(True, True, True, (_device(True),), (), "", ("stale",)), "phone_offline"),
        (SMSGateHealth(True, True, True, (), (), "", ("none",)), "phone_offline"),
        (SMSGateHealth(True, False, False, (), (), "", ("down",)), "unreachable"),
        (SMSGateHealth(False, False, False, (), (), "", ("x",)), "not_configured"),
        (SMSGateHealth(True, True, True, (_device(),), (), "", ("Webhook trouble",)), "attention"),
    ],
)
def test_connection_endpoint_maps_health(env, report, state):
    env.health.return_value = report
    response = env.client.get("/api/sms/connection")
    assert response.status_code == 200
    assert response.json()["state"] == state
    assert response.headers["cache-control"] == "private, no-store"
    if state == "attention":
        assert response.json()["message"] == "Webhook trouble"
    if state == "phone_offline":
        assert "hasn't connected recently" in response.json()["message"]


def test_connection_endpoint_caches_for_a_minute(env, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(banner, "_monotonic", lambda: now[0])
    assert env.client.get("/api/sms/connection").json()["state"] == "ok"
    now[0] += banner.BANNER_TTL_SECONDS - 1
    assert env.client.get("/api/sms/connection").json()["state"] == "ok"
    assert env.health.await_count == 1
    now[0] += 2
    env.client.get("/api/sms/connection")
    assert env.health.await_count == 2


def test_connection_endpoint_health_failure_is_unknown(env):
    env.health.side_effect = httpx.ConnectError("boom")
    response = env.client.get("/api/sms/connection")
    assert response.status_code == 200
    assert response.json() == {
        "state": "unknown",
        "message": "Couldn't check the connection to your phone.",
    }


def test_row_view_marks_unreadable():
    row = routes.build_row(
        {"id": 3, "direction": "inbound", "status": "received", "body": None,
         "phone_number": None, "decrypt_error": True}
    )
    assert row.readable is False and row.preview == ""
    long = routes.build_row({"id": 4, "direction": "inbound", "status": "sent", "body": "x" * 300})
    assert len(long.preview) == 121 and long.preview.endswith("…")
    assert routes.build_row({"id": 5, "status": "sent", "body": "a\nb\r\nc"}).preview == "a b c"
    expected = {
        "received": ("Received", "info"),
        "queued": ("Sending", "info"),
        "sent": ("Sent", "neutral"),
        "delivered": ("Delivered", "success"),
        "failed": ("Failed", "danger"),
    }
    for state, pair in expected.items():
        built = routes.build_row({"id": 1, "status": state})
        assert (built.status_label, built.status_variant) == pair


def _post(env, *, accept=None, files=None, data=None):
    headers = {"accept": accept} if accept else {}
    return env.client.post(
        "/admin/sms/send",
        data=data if data is not None else {"numbers": f"{NUMBER}, +61400333444", "message": "Hi"},
        files=files if files is not None else [("pictures", ("a.jpg", b"JPEGDATA", "image/jpeg"))],
        headers=headers,
        follow_redirects=False,
    )


def test_send_route_json_and_redirect(env):
    captured: list[str] = []
    sink = logger.add(lambda m: captured.append(str(m)), level="DEBUG")
    response = _post(env, accept="application/json")
    assert response.status_code == 200
    assert response.json() == {"status": "queued", "count": 2}
    env.send.assert_awaited_once_with(
        numbers=[NUMBER, "+61400333444"],
        text="Hi",
        pictures=[OutboundAttachment("a.jpg", "image/jpeg", b"JPEGDATA")],
        sent_by_user_id=9,
    )
    redirect = _post(env)
    assert redirect.status_code == 303 and redirect.headers["location"] == "/admin/sms"

    env.send.side_effect = inbox_service.InboxSendError(inbox_service.ERR_EMPTY)
    bad = _post(env, accept="application/json")
    assert bad.status_code == 422 and bad.json() == {"detail": inbox_service.ERR_EMPTY}
    assert _post(env).status_code == 303

    env.send.side_effect = SMSGateNotConfigured("off")
    off = _post(env, accept="application/json")
    assert off.status_code == 503 and off.json()["status"] == "not_configured"
    assert _post(env).status_code == 303

    env.send.side_effect = None
    env.send.return_value = SendResult("failed", None, [1], "No signal")
    failed = _post(env, accept="application/json")
    assert failed.status_code == 200
    assert failed.json() == {"status": "failed", "message": "No signal"}
    flashed = _post(env)
    assert flashed.status_code == 303
    for response in (redirect, bad, off, failed, flashed):
        assert NUMBER not in response.text
        assert NUMBER not in str(response.headers)
        assert base64.b64encode(NUMBER.encode()).decode() not in str(response.headers)
    logger.remove(sink)
    assert not any(NUMBER in m or "+61400333444" in m or "Hi" in m.split("|")[-1] for m in captured)


def test_send_route_rejects_oversized_picture_without_sending(env, monkeypatch):
    monkeypatch.setattr(inbox_service, "MAX_PICTURE_BYTES", 8)
    response = _post(
        env,
        accept="application/json",
        files=[("pictures", ("a.jpg", b"123456789", "image/jpeg"))],
    )
    assert response.status_code == 422
    assert response.json() == {"detail": inbox_service.ERR_PICTURE_TOO_BIG}
    env.send.assert_not_awaited()


def test_send_route_rejects_too_many_pictures_before_reading(env):
    files = [("pictures", (f"{i}.jpg", b"x", "image/jpeg")) for i in range(6)]
    response = _post(env, accept="application/json", files=files)
    assert response.status_code == 422
    assert response.json() == {"detail": inbox_service.ERR_TOO_MANY_PICTURES}
    env.send.assert_not_awaited()


def test_send_route_without_pictures_sends_empty_list(env):
    response = env.client.post(
        "/admin/sms/send",
        data={"numbers": NUMBER, "message": "Hi"},
        headers={"accept": "application/json"},
    )
    assert response.status_code == 200
    assert env.send.await_args.kwargs["pictures"] == []


def test_detail_and_media_endpoints(env, monkeypatch):
    message = {
        "id": 7, "direction": "inbound", "status": "received", "error": None,
        "phone_number": NUMBER, "contact_name": "Ann", "body": "Hello",
        "occurred_at": datetime(2026, 12, 1, 1, 2, 3), "ticket_id": None,
        "ticket_reply_id": None,
    }
    env.get.return_value = message
    monkeypatch.setattr(
        sms_message_attachments,
        "list_for_message",
        AsyncMock(return_value=[{"id": 4, "filename": "p.jpg", "content_type": "image/jpeg"}]),
    )
    body = env.client.get("/api/sms/messages/7")
    assert body.status_code == 200
    data = body.json()
    assert data["number"] == NUMBER and data["body"] == "Hello" and data["readable"] is True
    assert data["occurred_at"] == "2026-12-01T01:02:03+00:00"
    assert data["media"] == [
        {"id": 4, "filename": "p.jpg", "content_type": "image/jpeg",
         "url": "/api/sms/messages/7/media/4"}
    ]
    assert body.headers["cache-control"] == "private, no-store"

    linked = {**message, "ticket_id": 12, "ticket_reply_id": 81}
    env.get.return_value = linked
    monkeypatch.setattr(
        ticket_attachments,
        "list_reply_attachments",
        AsyncMock(
            return_value=[
                {"id": 33, "ticket_id": 12, "original_filename": "t.png", "mime_type": "image/png"},
                {"id": 34, "ticket_id": 99, "original_filename": "o.png", "mime_type": "image/png"},
            ]
        ),
    )
    media_items = env.client.get("/api/sms/messages/7").json()["media"]
    assert media_items == [
        {"id": 33, "filename": "t.png", "content_type": "image/png",
         "url": "/api/tickets/12/attachments/33/download"}
    ]

    env.get.return_value = None
    assert env.client.get("/api/sms/messages/8").status_code == 404

    env.load.return_value = ({"content_type": "image/jpeg"}, b"BYTES")
    picture = env.client.get("/api/sms/messages/7/media/4")
    assert picture.status_code == 200 and picture.content == b"BYTES"
    assert picture.headers["content-type"] == "image/jpeg"
    assert picture.headers["cache-control"] == "private, no-store"
    assert picture.headers["x-content-type-options"] == "nosniff"
    assert picture.headers["content-disposition"] == 'inline; filename="picture"'
    env.load.return_value = ({"content_type": "text/html", "filename": "evil.html"}, b"<script>")
    hostile = env.client.get("/api/sms/messages/7/media/4")
    assert hostile.headers["content-type"] == "application/octet-stream"
    assert hostile.headers["content-disposition"] == 'attachment; filename="picture"'
    assert "evil" not in str(hostile.headers)
    env.load.return_value = None
    assert env.client.get("/api/sms/messages/7/media/9").status_code == 404


def test_unreadable_detail_renders(env, monkeypatch):
    env.get.return_value = {
        "id": 7, "direction": "inbound", "status": "received", "phone_number": None,
        "contact_name": None, "body": None, "decrypt_error": True,
        "occurred_at": NOW, "ticket_id": None, "ticket_reply_id": None,
    }
    monkeypatch.setattr(sms_message_attachments, "list_for_message", AsyncMock(return_value=[]))
    response = env.client.get("/api/sms/messages/7")
    assert response.status_code == 200
    assert response.json()["readable"] is False and response.json()["body"] is None


def test_openapi_documents_sms_endpoints(env):
    schema = env.client.get("/openapi.json").json()["paths"]
    for path in (
        "/api/sms/connection",
        "/api/sms/messages/{message_id}",
        "/api/sms/messages/{message_id}/media/{attachment_id}",
    ):
        operation = schema[path]["get"]
        assert operation["tags"] == ["SMS Gate"] and operation["summary"]
    assert "/admin/sms/send" not in schema


def test_image_types_come_from_the_validator():
    from app.services.sms_gate import ticket_replies

    assert set(routes.IMAGE_TYPES.split(",")) == set(ticket_replies.IMAGE_MIME_TYPES)


def test_oversized_request_is_refused_before_parsing(env, monkeypatch):
    parse = AsyncMock()
    monkeypatch.setattr(routes, "parse_csrf_form", parse)
    big = {"numbers": NUMBER, "message": "x" * (routes.FORM_OVERHEAD_BYTES + 6 * 10_485_760)}
    response = _post(env, accept="application/json", data=big, files=[])
    assert response.status_code == 413
    assert response.json() == {"detail": routes.ERR_REQUEST_TOO_LARGE}
    flashed = _post(env, data=big, files=[])
    assert flashed.status_code == 303 and flashed.headers["location"] == "/admin/sms"
    parse.assert_not_awaited()
    env.send.assert_not_awaited()


def test_send_requires_csrf_token(env):
    from app.security.csrf import CSRFMiddleware
    from tests.test_csrf_middleware import _dummy_manager

    env.app.add_middleware(CSRFMiddleware, manager=_dummy_manager)
    client = TestClient(env.app)
    refused = client.post("/admin/sms/send", data={"numbers": NUMBER, "message": "Hi"})
    assert refused.status_code == 403
    env.send.assert_not_awaited()
    accepted = client.post(
        "/admin/sms/send",
        data={"numbers": NUMBER, "message": "Hi", "_csrf": "test-token"},
        follow_redirects=False,
    )
    assert accepted.status_code == 303
    env.send.assert_awaited_once()


def test_unexpected_send_error_text_is_not_echoed(env):
    env.send.side_effect = inbox_service.InboxSendError("secret detail +61400111222")
    response = _post(env, accept="application/json")
    assert response.status_code == 422
    assert response.json() == {"detail": routes.ERR_SEND_REJECTED}
    assert "secret" not in response.text


def test_every_send_error_constant_is_passed_through():
    for message in routes._SAFE_SEND_ERRORS:
        assert routes._send_error_message(inbox_service.InboxSendError(message)) == message


@pytest.mark.parametrize("module_on,configured,expected", [
    (True, True, True), (False, True, False), (True, False, False)])
def test_can_send_needs_module_and_credentials(env, monkeypatch, module_on, configured, expected):
    env.module = {"slug": "sms-gateway", "enabled": module_on}
    monkeypatch.setattr(routes.sending, "is_enabled", lambda: configured)
    env.client.get("/admin/sms")
    compose = _extra(env)["compose"]
    assert compose["can_send"] is expected
    assert compose["module_off"] is (not module_on)


def test_missing_module_disables_send(env):
    env.module = None
    env.client.get("/admin/sms")
    assert _extra(env)["compose"]["can_send"] is False


def test_huge_ids_give_404_without_touching_the_database(env):
    big = 2**63
    assert env.client.get(f"/api/sms/messages/{big}").status_code == 404
    assert env.client.get(f"/api/sms/messages/1/media/{big}").status_code == 404
    assert env.client.get(f"/api/sms/messages/{big}/media/1").status_code == 404
    assert env.client.get("/api/sms/messages/0").status_code == 404
    env.get.assert_not_awaited()
    env.load.assert_not_awaited()


def test_detail_flags_pictures_that_were_not_kept(env, monkeypatch):
    env.get.return_value = {
        "id": 7, "direction": "inbound", "status": "received", "phone_number": NUMBER,
        "contact_name": None, "body": "Hi", "occurred_at": NOW, "ticket_id": None,
        "ticket_reply_id": None, "media_count": 2,
    }
    monkeypatch.setattr(
        sms_message_attachments, "list_for_message",
        AsyncMock(return_value=[{"id": 4, "filename": "p.jpg", "content_type": "image/jpeg"}]),
    )
    assert env.client.get("/api/sms/messages/7").json()["pictures_missing"] is True
    env.get.return_value = {**env.get.return_value, "media_count": 1}
    assert env.client.get("/api/sms/messages/7").json()["pictures_missing"] is False


def test_page_past_the_last_page_reports_total(env):
    env.list.return_value = sms_messages.MessagePage(
        rows=[], total=3, page=9, page_size=25, name_scan_capped=False
    )
    env.client.get("/admin/sms?page=9")
    extra = _extra(env)
    assert extra["rows"] == [] and extra["total"] == 3 and extra["page"] == 9
