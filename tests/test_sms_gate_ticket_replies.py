from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from io import BytesIO

import pytest
from PIL import Image

from app.services.sms_gate import ticket_replies as tr
from app.services.sms_gate.client import OutboundAttachment
from app.services.sms_gate.sending import SendResult


def _png(size: int, noise: bool = True) -> bytes:
    image = Image.frombytes("RGB", (size, size), os.urandom(size * size * 3)) if noise else Image.new("RGB", (size, size))
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def _setup_option(monkeypatch, *, module=True, configured=True):
    async def fake_module(slug):
        return {"enabled": module}

    monkeypatch.setattr(tr.modules_service, "get_module", fake_module)
    monkeypatch.setattr(tr, "is_enabled", lambda: configured)


@pytest.mark.asyncio
async def test_option_available_and_default_on(monkeypatch):
    _setup_option(monkeypatch)
    option = await tr.reply_sms_option({"sms_contact": "0400111222", "sms_enabled": 1})
    assert option.available and option.default_on
    assert option.numbers == ("0400111222",)


@pytest.mark.asyncio
async def test_option_opted_out_defaults_off(monkeypatch):
    _setup_option(monkeypatch)
    option = await tr.reply_sms_option({"sms_contact": "0400111222", "sms_enabled": 0})
    assert option.available is True
    assert option.default_on is False


@pytest.mark.asyncio
async def test_option_hidden_without_numbers_or_module(monkeypatch):
    _setup_option(monkeypatch)
    assert (await tr.reply_sms_option({"sms_contact": "", "sms_enabled": 1})).available is False
    _setup_option(monkeypatch, module=False)
    assert (await tr.reply_sms_option({"sms_contact": "0400111222", "sms_enabled": 1})).available is False
    _setup_option(monkeypatch, configured=False)
    assert (await tr.reply_sms_option({"sms_contact": "0400111222", "sms_enabled": 1})).available is False


def test_split_pictures_by_mime():
    pictures, rest = tr.split_pictures(
        [{"id": 1, "mime_type": "image/png"}, {"id": 2, "mime_type": "application/pdf"}]
    )
    assert [p["id"] for p in pictures] == [1]
    assert [p["id"] for p in rest] == [2]


def test_shrink_keeps_small_pictures_unchanged():
    pic = OutboundAttachment("a.png", "image/png", _png(20))
    assert tr.shrink_pictures([pic]) == [pic]


def test_shrink_resizes_large_png_to_jpeg():
    data = _png(3000)
    assert len(data) > tr.MMS_MAX_TOTAL_BYTES
    result = tr.shrink_pictures([OutboundAttachment("big.png", "image/png", data)])
    assert len(result) == 1
    assert len(result[0].data) <= tr.MMS_MAX_TOTAL_BYTES
    assert result[0].content_type == "image/jpeg"
    assert result[0].filename == "big.jpg"


def test_shrink_undecodable_raises():
    with pytest.raises(tr.MMSTooLarge):
        tr.shrink_pictures([OutboundAttachment("x.png", "image/png", b"x" * 100)], budget=10)


def _patch_attachments(monkeypatch, rows, tmp_path):
    async def get_attachment(attachment_id):
        return rows.get(attachment_id)

    monkeypatch.setattr(tr.attachments_repo, "get_attachment", get_attachment)

    def attachment_path(row):
        path = tmp_path / row["filename"]
        return path

    monkeypatch.setattr(tr.attachments_service, "attachment_path", attachment_path)


@pytest.mark.asyncio
async def test_too_large_pictures_record_failure(monkeypatch, tmp_path):
    (tmp_path / "a.png").write_bytes(_png(10))
    _patch_attachments(
        monkeypatch,
        {1: {"id": 1, "filename": "a.png", "mime_type": "image/png"}},
        tmp_path,
    )

    def boom(pictures):
        raise tr.MMSTooLarge("x")

    monkeypatch.setattr(tr, "shrink_pictures", boom)
    sent = []
    created, updated = [], []

    async def fake_send(**kwargs):
        sent.append(kwargs)

    async def create_message(**kwargs):
        created.append(kwargs)
        return len(created)

    async def update_status(message_id, **kwargs):
        updated.append((message_id, kwargs))

    monkeypatch.setattr(tr, "send_message", fake_send)
    monkeypatch.setattr(tr.sms_messages, "create_message", create_message)
    monkeypatch.setattr(tr.sms_messages, "update_status", update_status)

    result = await tr.send_reply_sms(
        ticket_id=5, reply_id=81, text="hi",
        phone_numbers=["0400111222", "0400333444"], attachment_ids=[1], sent_by_user_id=3,
    )
    assert not sent
    assert result.status == "failed" and result.log_ids == [1, 2]
    assert [c["status"] for c in created] == ["failed", "failed"]
    assert all(c["source"] == "ticket_reply" and c["ticket_reply_id"] == 81 for c in created)
    assert [u[1]["error"] for u in updated] == [tr.TOO_LARGE_ERROR] * 2


@pytest.mark.asyncio
async def test_send_reply_sms_passes_reply_ids_and_pictures(monkeypatch, tmp_path):
    (tmp_path / "a.png").write_bytes(_png(10))
    (tmp_path / "b.pdf").write_bytes(b"%PDF")
    _patch_attachments(
        monkeypatch,
        {
            1: {"id": 1, "filename": "a.png", "original_filename": "pic.png", "mime_type": "image/png"},
            2: {"id": 2, "filename": "b.pdf", "original_filename": "b.pdf", "mime_type": "application/pdf"},
        },
        tmp_path,
    )
    calls = []

    async def fake_send(**kwargs):
        calls.append(kwargs)
        return SendResult("queued", "g1", [1], None)

    monkeypatch.setattr(tr, "send_message", fake_send)
    await tr.send_reply_sms(
        ticket_id=5, reply_id=81, text="hi",
        phone_numbers=["0400111222"], attachment_ids=[1, 2], sent_by_user_id=3,
    )
    (call,) = calls
    assert call["source"] == "ticket_reply" and call["ticket_reply_id"] == 81
    assert call["ticket_id"] == 5 and call["sent_by_user_id"] == 3
    assert [a.filename for a in call["attachments"]] == ["pic.png"]


def _row(rid, reply, fp, status, number="0400111222", body="hi", error=None, **extra):
    return {
        "id": rid, "ticket_reply_id": reply, "phone_fingerprint": fp,
        "phone_number": number, "body": body, "status": status,
        "error": error, "status_at": None, **extra,
    }


def _patch_rows(monkeypatch, rows):
    async def list_rows(ticket_id):
        return list(rows)

    monkeypatch.setattr(tr.sms_messages, "list_ticket_reply_messages", list_rows)


@pytest.mark.asyncio
async def test_statuses_aggregate_latest_per_number(monkeypatch):
    rows = [
        _row(1, 9, "A", "failed", error="SMS Gate unreachable"),
        _row(2, 9, "B", "delivered", number="0400333444"),
        _row(3, 9, "A", "queued"),
    ]
    _patch_rows(monkeypatch, rows)
    status = (await tr.reply_sms_statuses(1))[9]
    assert status.state == "sending" and status.label == "SMS sending"
    assert status.variant == "info" and not status.can_retry

    rows[2] = _row(3, 9, "A", "delivered")
    status = (await tr.reply_sms_statuses(1))[9]
    assert (status.state, status.variant, status.label) == ("delivered", "success", "SMS delivered")

    rows.append(_row(4, 9, "B", "sent", number="0400333444"))
    assert (await tr.reply_sms_statuses(1))[9].state == "sent"

    rows.append(_row(5, 9, "B", "failed", number="0400333444", error="SMS Gate unreachable"))
    status = (await tr.reply_sms_statuses(1))[9]
    assert status.state == "failed" and status.variant == "danger"
    assert status.error == "SMS Gate unreachable" and status.can_retry


@pytest.mark.asyncio
async def test_statuses_flag_unreadable_rows(monkeypatch):
    _patch_rows(monkeypatch, [_row(1, 9, "A", "failed", body=None, decrypt_error=True)])
    assert (await tr.reply_sms_statuses(1))[9].error == "SMS could not be read"


def _patch_retry(monkeypatch, rows):
    _patch_rows(monkeypatch, rows)

    @asynccontextmanager
    async def lock(name, timeout=10):
        assert len(name) <= 64
        yield True

    monkeypatch.setattr(tr.db, "acquire_lock", lock)

    async def list_reply_attachments(reply_id):
        return [
            {"id": 1, "mime_type": "image/png"},
            {"id": 2, "mime_type": "application/pdf"},
        ]

    monkeypatch.setattr(tr.attachments_repo, "list_reply_attachments", list_reply_attachments)
    sent = []

    async def fake_send(**kwargs):
        sent.append(kwargs)
        rows.append(_row(len(rows) + 1, kwargs["reply_id"], "A", "queued"))
        return SendResult("queued", "g", [1], None)

    monkeypatch.setattr(tr, "send_reply_sms", fake_send)
    return sent


@pytest.mark.asyncio
async def test_retry_resends_only_failed_numbers(monkeypatch):
    rows = [
        _row(1, 9, "A", "failed", body="hello", error="x"),
        _row(2, 9, "B", "delivered", number="0400333444", body="hello"),
    ]
    sent = _patch_retry(monkeypatch, rows)
    result = await tr.retry_reply_sms(ticket_id=1, reply_id=9, sent_by_user_id=4)
    assert result is not None
    (call,) = sent
    assert call["phone_numbers"] == ["0400111222"]
    assert call["text"] == "hello" and call["attachment_ids"] == [1]
    assert call["sent_by_user_id"] == 4


@pytest.mark.asyncio
async def test_retry_twice_sends_once(monkeypatch):
    rows = [_row(1, 9, "A", "failed", error="x")]
    sent = _patch_retry(monkeypatch, rows)
    assert await tr.retry_reply_sms(ticket_id=1, reply_id=9, sent_by_user_id=4) is not None
    assert await tr.retry_reply_sms(ticket_id=1, reply_id=9, sent_by_user_id=4) is None
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_schedule_reply_sms_logs_without_details(monkeypatch):
    async def boom(**kwargs):
        raise RuntimeError("secret 0400111222")

    monkeypatch.setattr(tr, "send_reply_sms", boom)
    logged = []
    monkeypatch.setattr(tr.logger, "error", lambda msg, **kw: logged.append((msg, kw)))
    task = tr.schedule_reply_sms(
        ticket_id=1, reply_id=9, text="t", phone_numbers=["0400111222"],
        attachment_ids=[], sent_by_user_id=None,
    )
    await task
    await asyncio.sleep(0)
    assert logged == [("Ticket reply SMS failed", {"error": "RuntimeError", "ticket_id": 1, "reply_id": 9})]
    assert not tr._BACKGROUND_TASKS
