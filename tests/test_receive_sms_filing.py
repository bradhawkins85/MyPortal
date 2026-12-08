import asyncio
from datetime import datetime, timezone

import pytest

from app.features.receive_sms import routes as receive_sms_routes
from app.features.receive_sms.routes import InboundAttachment, InboundSMS, file_inbound_sms
from app.security import sms_crypto
from app.services import incoming_webhooks


@pytest.fixture(autouse=True)
def _stub_helpers(monkeypatch):
    async def none(*_a, **_k):
        return None

    async def no_contact(*_a, **_k):
        return {"requester_id": None, "requester_staff_id": None, "company_id": None}

    async def keep(ticket, *_a, **_k):
        return ticket

    async def no_replies(*_a, **_k):
        return []

    monkeypatch.setattr(receive_sms_routes.tickets_repo, "list_replies", no_replies)
    monkeypatch.setattr(receive_sms_routes, "_ai_select_sms_ticket", none)
    monkeypatch.setattr(receive_sms_routes, "_find_contact", no_contact)
    monkeypatch.setattr(receive_sms_routes, "_ensure_sms_link", none)
    monkeypatch.setattr(receive_sms_routes, "_find_ticket_by_sms_contact", none)
    monkeypatch.setattr(receive_sms_routes, "_find_sms_ticket", none)
    monkeypatch.setattr(receive_sms_routes, "_ensure_sms_contact", keep)
    monkeypatch.setattr(receive_sms_routes.tickets_service, "schedule_ticket_ai_refresh", lambda *_a, **_k: None)
    monkeypatch.setattr(receive_sms_routes.tickets_service, "emit_ticket_replied_event", none)
    monkeypatch.setattr(receive_sms_routes.tickets_service, "emit_ticket_updated_event", none)

    async def status(_s):
        return "new"

    monkeypatch.setattr(receive_sms_routes.tickets_service, "resolve_status_or_default", status)


def _mms(**kwargs):
    return InboundSMS(
        from_number="+61400123456",
        sender_name="Pat",
        text=kwargs.pop("text", ""),
        received_at=datetime(2026, 6, 16, 14, 30, tzinfo=timezone.utc),
        attachments=kwargs.pop("attachments", ()),
    )


def _capture_create(monkeypatch):
    created: dict = {}

    async def fake_create(**kwargs):
        created.update(kwargs)
        return {"id": 55, "requester_id": None, "status": "new"}

    monkeypatch.setattr(receive_sms_routes.tickets_service, "create_ticket", fake_create)
    return created


def test_file_inbound_sms_picture_only_mms(monkeypatch):
    created = _capture_create(monkeypatch)
    saved: list[dict] = []

    async def fake_save(ticket_id, **kwargs):
        saved.append({"ticket_id": ticket_id, **kwargs})
        return {}

    monkeypatch.setattr(receive_sms_routes.ticket_attachments, "save_file_bytes", fake_save)
    attachment = InboundAttachment(filename="", content_type="image/jpeg", data=b"\xff\xd8x")

    filed = asyncio.run(file_inbound_sms(_mms(attachments=(attachment,))))

    assert filed.action == "created"
    assert filed.ticket_id == 55
    assert filed.reply_id is None
    assert created["description"] == "Picture message"
    assert len(saved) == 1
    assert saved[0]["ticket_id"] == 55
    assert saved[0]["access_level"] == "closed"
    assert saved[0]["uploaded_by_user_id"] is None
    assert saved[0]["original_filename"] == "picture-1.jpg"


def test_blocked_attachment_does_not_fail_filing(monkeypatch):
    _capture_create(monkeypatch)

    async def blocked(*_a, **_k):
        raise ValueError("blocked file type")

    monkeypatch.setattr(receive_sms_routes.ticket_attachments, "save_file_bytes", blocked)
    attachment = InboundAttachment(filename="a.exe", content_type="application/x-msdownload", data=b"MZ")

    filed = asyncio.run(file_inbound_sms(_mms(text="hi", attachments=(attachment,))))

    assert filed.ticket_id == 55


def test_tasker_route_logs_encrypted_row(monkeypatch):
    _capture_create(monkeypatch)
    logged: dict = {}

    async def fake_log(**kwargs):
        logged.update(kwargs)
        return 1

    monkeypatch.setattr(receive_sms_routes.sms_crypto, "ensure_configured", lambda: None)
    monkeypatch.setattr(receive_sms_routes.sms_messages, "create_message", fake_log)
    payload = receive_sms_routes.ReceiveSMSPayload(
        type="SMSIn", **{"from": "+61400123456"}, name="Pat", message="SGVsbG8=", date="2026-06-16", time="14:30"
    )

    result = asyncio.run(receive_sms_routes.receive_sms(payload, request=None, api_key_record={"id": 1}))

    assert result == {"status": "created", "ticket_id": 55, "sms_date": "2026-06-16"}
    assert logged["source"] == "tasker"
    assert logged["status"] == "received"
    assert logged["direction"] == "inbound"
    assert logged["ticket_id"] == 55


def test_tasker_route_skips_log_when_crypto_missing_and_survives_log_failure(monkeypatch):
    _capture_create(monkeypatch)
    calls: list[int] = []

    async def fake_log(**_kwargs):
        calls.append(1)
        raise RuntimeError("db down")

    def not_configured():
        raise sms_crypto.SMSCryptoNotConfigured("missing")

    monkeypatch.setattr(receive_sms_routes.sms_messages, "create_message", fake_log)
    payload = receive_sms_routes.ReceiveSMSPayload(
        type="SMSIn", **{"from": "+61400123456"}, message="SGVsbG8=", date="2026-06-16", time="14:30"
    )
    monkeypatch.setattr(receive_sms_routes.sms_crypto, "ensure_configured", not_configured)
    asyncio.run(receive_sms_routes.receive_sms(payload, request=None, api_key_record={"id": 1}))
    assert calls == []

    monkeypatch.setattr(receive_sms_routes.sms_crypto, "ensure_configured", lambda: None)
    result = asyncio.run(receive_sms_routes.receive_sms(payload, request=None, api_key_record={"id": 1}))
    assert calls == [1]
    assert result["status"] == "created"


def test_redacted_incoming_routes_store_no_body():
    assert incoming_webhooks.route_redacts_body("/api/integration-modules/receive-sms/inbound")
    assert incoming_webhooks.route_redacts_body("/api/integration-modules/sms-gate/webhook")
    assert not incoming_webhooks.route_redacts_body("/api/backup-status")
    assert incoming_webhooks.route_provider("/api/integration-modules/sms-gate/webhook") == "SMS Gate"


def test_attachment_io_error_does_not_fail_or_skip_events(monkeypatch):
    emitted: list[str] = []

    async def existing(*_a, **_k):
        return {"id": 77, "requester_id": None, "status": "open"}

    async def reply(**_k):
        return {"id": 9}

    async def replied(*_a, **_k):
        emitted.append("replied")

    async def updated(*_a, **_k):
        emitted.append("updated")

    async def disk_full(*_a, **_k):
        raise OSError("disk full")

    async def keep(ticket, *_a, **_k):
        return ticket

    monkeypatch.setattr(receive_sms_routes, "_find_sms_ticket", existing)
    monkeypatch.setattr(receive_sms_routes, "_link_ticket_to_contact", keep)
    monkeypatch.setattr(receive_sms_routes.tickets_repo, "create_reply", reply)
    monkeypatch.setattr(receive_sms_routes.tickets_service, "emit_ticket_replied_event", replied)
    monkeypatch.setattr(receive_sms_routes.tickets_service, "emit_ticket_updated_event", updated)
    monkeypatch.setattr(receive_sms_routes.ticket_attachments, "save_file_bytes", disk_full)
    attachment = InboundAttachment(filename="p.jpg", content_type="image/jpeg", data=b"x")

    filed = asyncio.run(file_inbound_sms(_mms(text="hi", attachments=(attachment,))))

    assert filed.action == "appended"
    assert filed.reply_id == 9
    assert emitted == ["replied", "updated"]
