from __future__ import annotations

import base64
import io
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs, unquote, urlparse

import pytest
from fastapi import status
from starlette.datastructures import FormData, UploadFile

from app import main
from app.features.tickets import admin_routes
from app.services.sms_gate import config as sms_config
from app.services.sms_gate import ticket_replies

ROOT = Path(__file__).resolve().parents[1]


class _Sanitized:
    def __init__(self, html: str):
        self.html = html
        self.text_content = html
        self.has_rich_content = True


class _Request:
    def __init__(self, form: FormData) -> None:
        self.url = type("url", (), {"path": "/admin/tickets/9"})()
        self._form = form

    async def form(self):
        return self._form


def _messages(response) -> list[str]:
    parsed = urlparse(response.headers.get("location", ""))
    values = [v for vs in parse_qs(parsed.query).values() for v in vs]
    for cookie in response.headers.getlist("set-cookie"):
        encoded = cookie.split("=", 1)[1].split(";", 1)[0]
        values.append(base64.b64decode(unquote(encoded)).decode("utf-8"))
    return [unquote(v) for v in values]


def _setup(monkeypatch, *, sms_enabled: bool = False, available: bool = True):
    monkeypatch.setattr(
        main, "_require_helpdesk_page", AsyncMock(return_value=({"id": 5, "is_super_admin": True}, None))
    )
    monkeypatch.setattr(admin_routes, "sanitize_rich_text", lambda value: _Sanitized(str(value or "")))
    ticket = {"id": 9, "company_id": 1, "requester_id": 2, "xero_invoice_number": None, "sms_contact": "+61400000001", "sms_enabled": sms_enabled}
    monkeypatch.setattr(main.tickets_repo, "get_ticket", AsyncMock(return_value=ticket))
    monkeypatch.setattr(main.tickets_repo, "create_reply", AsyncMock(return_value={"id": 81}))
    update_mock = AsyncMock(return_value=ticket)
    monkeypatch.setattr(main.tickets_repo, "update_ticket", update_mock)
    monkeypatch.setattr(main.tickets_repo, "set_ticket_status", AsyncMock(return_value=None))
    monkeypatch.setattr(main.tickets_repo, "add_watcher", AsyncMock(return_value=None))
    monkeypatch.setattr(main.tickets_service, "schedule_ticket_ai_refresh", lambda *a, **k: None)
    monkeypatch.setattr(main.tickets_service, "broadcast_ticket_event", AsyncMock(return_value=None))
    monkeypatch.setattr(main.tickets_service, "emit_ticket_updated_event", AsyncMock(return_value=None))
    monkeypatch.setattr(main.tickets_service, "emit_ticket_replied_event", AsyncMock(return_value=None))
    option = ticket_replies.ReplySMSOption(
        available=available, numbers=("+61400000001",), default_on=sms_enabled and available
    )
    monkeypatch.setattr(ticket_replies, "reply_sms_option", AsyncMock(return_value=option))
    schedule_mock = MagicMock()
    monkeypatch.setattr(ticket_replies, "schedule_reply_sms", schedule_mock)
    queue_mock = AsyncMock(return_value=[41])
    monkeypatch.setattr(ticket_replies, "queue_reply_sms", queue_mock)
    monkeypatch.setattr(sms_config, "require_config", MagicMock(return_value=object()))
    return update_mock, schedule_mock


def _save_attachments(monkeypatch):
    async def save(*, ticket_id, file, access_level, uploaded_by_user_id, reply_id=None):
        mime = "image/png" if file.filename.endswith(".png") else "application/pdf"
        return {"id": 701 if file.filename.endswith(".png") else 702, "original_filename": file.filename, "mime_type": mime}

    monkeypatch.setattr(admin_routes.attachments_service, "save_uploaded_file", save)


def _upload(name: str) -> UploadFile:
    return UploadFile(filename=name, file=io.BytesIO(b"x"))


@pytest.mark.anyio("asyncio")
async def test_send_as_sms_schedules_send_and_enables_sms(monkeypatch):
    update_mock, schedule_mock = _setup(monkeypatch, sms_enabled=False)
    _save_attachments(monkeypatch)
    form = FormData(
        [("body", "<p>Hello there</p>"), ("sendSms", "1"), ("attachments", _upload("a.png")), ("attachments", _upload("b.pdf"))]
    )

    response = await admin_routes.admin_create_ticket_reply(9, _Request(form))

    assert response.status_code == status.HTTP_303_SEE_OTHER
    schedule_mock.assert_called_once()
    kwargs = schedule_mock.call_args.kwargs
    assert kwargs["reply_id"] == 81
    assert kwargs["ticket_id"] == 9
    assert kwargs["text"] == "Hello there"
    assert kwargs["phone_numbers"] == ("+61400000001",)
    assert sorted(kwargs["attachment_ids"]) == [701, 702]
    assert kwargs["pending_log_ids"] == [41]
    ticket_replies.queue_reply_sms.assert_awaited_once()
    update_mock.assert_awaited_once_with(9, sms_enabled=1)
    messages = _messages(response)
    assert any("sending by SMS" in m and "b.pdf" in m for m in messages)
    assert not any("a.png" in m for m in messages)


@pytest.mark.anyio("asyncio")
async def test_reply_without_toggle_keeps_opt_out(monkeypatch):
    update_mock, schedule_mock = _setup(monkeypatch, sms_enabled=False)
    form = FormData([("body", "<p>Hello</p>")])

    response = await admin_routes.admin_create_ticket_reply(9, _Request(form))

    assert response.status_code == status.HTTP_303_SEE_OTHER
    schedule_mock.assert_not_called()
    update_mock.assert_not_awaited()


@pytest.mark.anyio("asyncio")
async def test_internal_note_never_sends_sms(monkeypatch):
    update_mock, schedule_mock = _setup(monkeypatch, sms_enabled=True)
    form = FormData([("body", "<p>Secret</p>"), ("sendSms", "1"), ("isInternal", "true")])

    response = await admin_routes.admin_create_ticket_reply(9, _Request(form))

    assert response.status_code == status.HTTP_303_SEE_OTHER
    schedule_mock.assert_not_called()
    update_mock.assert_not_awaited()


@pytest.mark.anyio("asyncio")
async def test_sms_not_configured_still_saves_reply(monkeypatch):
    update_mock, schedule_mock = _setup(monkeypatch)
    monkeypatch.setattr(
        sms_config, "require_config", MagicMock(side_effect=sms_config.SMSGateNotConfigured("no"))
    )
    form = FormData([("body", "<p>Hello</p>"), ("sendSms", "1")])

    response = await admin_routes.admin_create_ticket_reply(9, _Request(form))

    assert response.status_code == status.HTTP_303_SEE_OTHER
    main.tickets_repo.create_reply.assert_awaited_once()
    schedule_mock.assert_not_called()
    update_mock.assert_not_awaited()
    assert any("isn't fully set up" in m for m in _messages(response))


@pytest.mark.anyio("asyncio")
async def test_sms_option_unavailable_still_saves_reply(monkeypatch):
    _, schedule_mock = _setup(monkeypatch, available=False)
    form = FormData([("body", "<p>Hello</p>"), ("sendSms", "1")])

    response = await admin_routes.admin_create_ticket_reply(9, _Request(form))

    assert response.status_code == status.HTTP_303_SEE_OTHER
    schedule_mock.assert_not_called()
    assert any("no SMS numbers" in m for m in _messages(response))


@pytest.mark.anyio("asyncio")
async def test_nothing_to_send(monkeypatch):
    update_mock, schedule_mock = _setup(monkeypatch)
    form = FormData([("body", "<p> </p>"), ("sendSms", "1")])

    response = await admin_routes.admin_create_ticket_reply(9, _Request(form))

    assert response.status_code == status.HTTP_303_SEE_OTHER
    schedule_mock.assert_not_called()
    update_mock.assert_not_awaited()
    assert any("nothing to send by SMS" in m for m in _messages(response))


def test_template_has_send_as_sms_toggle():
    template = (ROOT / "app/templates/admin/ticket_detail.html").read_text(encoding="utf-8")
    assert 'name="sendSms"' in template
    assert "data-reply-sms-toggle" in template
    assert "ticket_reply_sms.default_on" in template
    assert "ticket_reply_sms.js" in template
    script = (ROOT / "app/static/js/ticket_reply_sms.js").read_text(encoding="utf-8")
    assert "isInternal" in script
    assert "data-reply-sms-skipped" in script


@pytest.mark.anyio("asyncio")
async def test_unexpected_sms_error_still_saves_reply_and_logs_no_details(monkeypatch):
    from loguru import logger

    update_mock, schedule_mock = _setup(monkeypatch)
    monkeypatch.setattr(
        ticket_replies,
        "reply_sms_option",
        AsyncMock(side_effect=RuntimeError("0400111222 Hello customer secret")),
    )
    create_reply = main.tickets_repo.create_reply
    captured: list[str] = []
    sink_id = logger.add(lambda message: captured.append(str(message)), level="DEBUG")
    form = FormData([("body", "<p>Hello customer secret</p>"), ("sendSms", "1")])
    try:
        response = await admin_routes.admin_create_ticket_reply(9, _Request(form))
    finally:
        logger.remove(sink_id)

    assert response.status_code == status.HTTP_303_SEE_OTHER
    create_reply.assert_awaited_once()
    schedule_mock.assert_not_called()
    messages = _messages(response)
    assert any("wasn't sent by SMS" in m for m in messages)
    joined = "\n".join(captured)
    assert "RuntimeError" in joined
    assert "0400111222" not in joined and "Hello customer secret" not in joined
    assert "+61400000001" not in joined


def test_template_image_types_match_server_whitelist():
    template = (ROOT / "app/templates/admin/ticket_detail.html").read_text(encoding="utf-8")
    marker = 'data-reply-sms-image-types="'
    listed = template.split(marker, 1)[1].split('"', 1)[0].split()
    assert set(listed) == set(ticket_replies.IMAGE_MIME_TYPES)
