import asyncio
import io
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi import status
from starlette.datastructures import FormData, UploadFile

from app import main
from app.features.receive_sms import routes as receive_sms_routes
from app.features.receive_sms.routes import InboundAttachment, InboundSMS, file_inbound_sms
from app.features.tickets import admin_routes
from app.repositories import ticket_attachments as attachments_repo
from app.services import ticket_attachments as attachments_service

ROOT = Path(__file__).resolve().parent.parent
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


def test_migration_adds_reply_id():
    sql = (ROOT / "migrations" / "631_ticket_attachment_reply.sql").read_text()
    assert "-- phase: expand" in sql
    assert "ADD COLUMN IF NOT EXISTS reply_id INT NULL" in sql
    assert "CREATE INDEX IF NOT EXISTS idx_ticket_attachments_reply" in sql


def test_link_to_reply_binds_each_id(monkeypatch):
    execute = AsyncMock(return_value=None)
    monkeypatch.setattr(attachments_repo.db, "execute", execute)

    asyncio.run(attachments_repo.link_to_reply([4, 5], 9))
    calls = [call.args for call in execute.await_args_list]
    assert [params for _sql, params in calls] == [(9, 4), (9, 5)]
    assert all(sql.endswith("WHERE id = ?") for sql, _params in calls)

    execute.reset_mock()
    asyncio.run(attachments_repo.link_to_reply([], 9))
    execute.assert_not_awaited()


def test_save_file_bytes_passes_reply_id(monkeypatch, tmp_path):
    create = AsyncMock(return_value={"id": 1})
    monkeypatch.setattr(attachments_service.attachments_repo, "create_attachment", create)
    monkeypatch.setattr(attachments_service, "_get_upload_directory", lambda: tmp_path)
    monkeypatch.setattr(attachments_service, "_sniff_mime_type", lambda _head: "image/png")
    monkeypatch.setattr(attachments_service, "ensure_not_blocked", AsyncMock(return_value=None))

    asyncio.run(
        attachments_service.save_file_bytes(
            3,
            contents=PNG,
            original_filename="a.png",
            mime_type="image/png",
            access_level="closed",
            uploaded_by_user_id=None,
            reply_id=11,
        )
    )

    assert create.await_args.kwargs["reply_id"] == 11


@pytest.fixture
def sms_stubs(monkeypatch):
    async def none(*_a, **_k):
        return None

    async def no_contact(*_a, **_k):
        return {"requester_id": None, "requester_staff_id": None, "company_id": None}

    async def keep(ticket, *_a, **_k):
        return ticket

    async def status_value(_s):
        return "new"

    monkeypatch.setattr(receive_sms_routes, "_ai_select_sms_ticket", none)
    monkeypatch.setattr(receive_sms_routes, "_find_contact", no_contact)
    monkeypatch.setattr(receive_sms_routes, "_ensure_sms_link", none)
    monkeypatch.setattr(receive_sms_routes, "_find_ticket_by_sms_contact", none)
    monkeypatch.setattr(receive_sms_routes, "_find_sms_ticket", none)
    monkeypatch.setattr(receive_sms_routes, "_ensure_sms_contact", keep)
    monkeypatch.setattr(receive_sms_routes, "_link_ticket_to_contact", keep)
    monkeypatch.setattr(receive_sms_routes, "_refresh_sms_ticket_ai", none)
    monkeypatch.setattr(receive_sms_routes.tickets_service, "emit_ticket_replied_event", none)
    monkeypatch.setattr(receive_sms_routes.tickets_service, "emit_ticket_updated_event", none)
    monkeypatch.setattr(receive_sms_routes.tickets_service, "resolve_status_or_default", status_value)
    save = AsyncMock(return_value={})
    monkeypatch.setattr(receive_sms_routes.ticket_attachments, "save_file_bytes", save)
    return save


def _mms():
    return InboundSMS(
        from_number="+61400123456",
        sender_name="Pat",
        text="look",
        received_at=datetime(2026, 6, 16, 14, 30, tzinfo=timezone.utc),
        attachments=(InboundAttachment(filename="", content_type="image/jpeg", data=b"\xff\xd8x"),),
    )


def test_inbound_mms_append_links_reply(monkeypatch, sms_stubs):
    ticket = {"id": 55, "requester_id": None, "status": "open"}
    monkeypatch.setattr(receive_sms_routes, "_find_sms_ticket", AsyncMock(return_value=ticket))
    monkeypatch.setattr(
        receive_sms_routes.tickets_repo, "create_reply", AsyncMock(return_value={"id": 66})
    )

    filed = asyncio.run(file_inbound_sms(_mms()))

    assert filed.action == "appended"
    assert filed.reply_id == 66
    assert sms_stubs.await_args.kwargs["reply_id"] == 66


def test_inbound_mms_new_ticket_links_initial_reply(monkeypatch, sms_stubs):
    monkeypatch.setattr(
        receive_sms_routes.tickets_service,
        "create_ticket",
        AsyncMock(return_value={"id": 55, "requester_id": None, "status": "new"}),
    )
    list_replies = AsyncMock(return_value=[{"id": 70, "body": "look"}])
    monkeypatch.setattr(receive_sms_routes.tickets_repo, "list_replies", list_replies)

    filed = asyncio.run(file_inbound_sms(_mms()))

    assert filed.action == "created"
    assert filed.reply_id == 70
    assert sms_stubs.await_args.kwargs["reply_id"] == 70
    list_replies.assert_awaited_once_with(55, include_internal=False)


@pytest.mark.anyio("asyncio")
async def test_admin_reply_links_uploads_and_inline_images(monkeypatch):
    class DummySanitized:
        def __init__(self, html: str):
            self.html = html
            self.text_content = html
            self.has_rich_content = True

    upload = UploadFile(filename="note.txt", file=io.BytesIO(b"hello"))
    form_data = FormData([("body", "<p>reply</p>"), ("isInternal", "1"), ("attachments", upload)])

    class DummyRequest:
        url = type("url", (), {"path": "/admin/tickets/3"})()

        async def form(self):
            return form_data

    monkeypatch.setattr(
        main, "_require_helpdesk_page", AsyncMock(return_value=({"id": 9, "is_super_admin": True}, None))
    )
    monkeypatch.setattr(main, "sanitize_rich_text", lambda value: DummySanitized(str(value or "")))
    monkeypatch.setattr(
        main.tickets_repo, "get_ticket", AsyncMock(return_value={"id": 3, "company_id": 1, "xero_invoice_number": None})
    )
    monkeypatch.setattr(main.tickets_repo, "create_reply", AsyncMock(return_value={"id": 81}))
    monkeypatch.setattr(main.tickets_repo, "set_ticket_status", AsyncMock(return_value=None))
    monkeypatch.setattr(main.tickets_repo, "add_watcher", AsyncMock(return_value=None))
    monkeypatch.setattr(main.tickets_service, "schedule_ticket_ai_refresh", lambda *_a, **_k: None)
    monkeypatch.setattr(main.tickets_service, "broadcast_ticket_event", AsyncMock(return_value=None))
    monkeypatch.setattr(main.tickets_service, "emit_ticket_updated_event", AsyncMock(return_value=None))
    monkeypatch.setattr(main.tickets_service, "emit_ticket_replied_event", AsyncMock(return_value=None))
    monkeypatch.setattr(
        admin_routes.attachments_service,
        "persist_inline_images_for_ticket_body",
        AsyncMock(return_value=("<p>reply</p>", [{"id": 5}])),
    )
    save_mock = AsyncMock(return_value={"id": 1})
    monkeypatch.setattr(admin_routes.attachments_service, "save_uploaded_file", save_mock)
    link_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(admin_routes.attachments_repo, "link_to_reply", link_mock)

    response = await admin_routes.admin_create_ticket_reply(3, DummyRequest())

    assert response.status_code == status.HTTP_303_SEE_OTHER
    assert save_mock.await_args.kwargs["reply_id"] == 81
    link_mock.assert_awaited_once_with([5], 81)


def test_timeline_renders_reply_attachments():
    template = (ROOT / "app" / "templates" / "admin" / "ticket_detail.html").read_text()
    assert "reply.attachments" in template
    assert "data-reply-attachments" in template


def test_inbound_mms_new_ticket_ties_pick_lowest_id(monkeypatch, sms_stubs):
    monkeypatch.setattr(
        receive_sms_routes.tickets_service,
        "create_ticket",
        AsyncMock(return_value={"id": 55, "requester_id": None, "status": "new"}),
    )
    same = datetime(2026, 6, 16, 14, 30, tzinfo=timezone.utc)
    monkeypatch.setattr(
        receive_sms_routes.tickets_repo,
        "list_replies",
        AsyncMock(return_value=[{"id": 72, "created_at": same}, {"id": 71, "created_at": same}]),
    )

    filed = asyncio.run(file_inbound_sms(_mms()))

    assert filed.reply_id == 71
