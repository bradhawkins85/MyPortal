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
    data = _png(800)
    budget = 300_000
    assert len(data) > budget
    result = tr.shrink_pictures([OutboundAttachment("big.png", "image/png", data)], budget=budget)
    assert len(result) == 1
    assert len(result[0].data) <= budget
    assert result[0].content_type == "image/jpeg"
    assert result[0].filename == "big.jpg"


def test_shrink_drops_undecodable_picture():
    assert tr.shrink_pictures([OutboundAttachment("x.heic", "image/heic", b"x" * 100)], budget=10) == []


def test_shrink_drops_picture_over_pixel_cap(monkeypatch):
    monkeypatch.setattr(tr, "MAX_IMAGE_PIXELS", 100)
    big = OutboundAttachment("big.png", "image/png", _png(50))
    assert tr.shrink_pictures([big], budget=10) == []


def test_shrink_still_too_large_raises():
    with pytest.raises(tr.MMSTooLarge):
        tr.shrink_pictures([OutboundAttachment("n.png", "image/png", _png(500))], budget=100)


def test_shrink_applies_exif_orientation():
    image = Image.new("RGB", (200, 100), (255, 0, 0))
    exif = Image.Exif()
    exif[0x0112] = 6
    buffer = BytesIO()
    image.save(buffer, format="JPEG", exif=exif.tobytes(), quality=95)
    pic = OutboundAttachment("r.jpg", "image/jpeg", buffer.getvalue())
    (result,) = tr.shrink_pictures([pic], budget=len(pic.data) - 1)
    with Image.open(BytesIO(result.data)) as out:
        assert out.size == (100, 200)


def test_shrink_composites_transparency_on_white():
    image = Image.new("RGBA", (1000, 1000), (0, 0, 0, 0))
    image.putpixel((0, 0), (1, 2, 3, 255))
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    pic = OutboundAttachment("t.png", "image/png", buffer.getvalue())
    (result,) = tr.shrink_pictures([pic], budget=len(pic.data) - 1)
    with Image.open(BytesIO(result.data)) as out:
        assert out.getpixel((500, 500))[0] > 240


def test_shrink_shares_budget_between_pictures():
    small = OutboundAttachment("s.png", "image/png", _png(20))
    big = OutboundAttachment("b.png", "image/png", _png(800))
    budget = 700_000
    result = tr.shrink_pictures([small, big], budget=budget)
    assert result[0] is small
    assert result[1].content_type == "image/jpeg"
    assert len(result[1].data) <= budget // 2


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
        {
            1: {"id": 1, "ticket_id": 5, "filename": "a.png", "mime_type": "image/png"},
            2: {"id": 2, "ticket_id": 5, "filename": "p.pdf", "mime_type": "application/pdf"},
        },
        tmp_path,
    )

    def boom(pictures):
        raise tr.MMSTooLarge("x")

    monkeypatch.setattr(tr, "shrink_pictures_report", boom)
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
        phone_numbers=["0400111222", "0400333444"], attachment_ids=[1, 2], sent_by_user_id=3,
    )
    assert not sent
    assert result.status == "failed" and result.log_ids == [1, 2]
    assert [c["status"] for c in created] == ["failed", "failed"]
    assert [c["media_count"] for c in created] == [0, 0]
    assert all(c["source"] == "ticket_reply" and c["ticket_reply_id"] == 81 for c in created)
    assert [u[1]["error"] for u in updated] == [tr.TOO_LARGE_ERROR] * 2


@pytest.mark.asyncio
async def test_send_reply_sms_skips_other_tickets_attachments(monkeypatch, tmp_path):
    (tmp_path / "a.png").write_bytes(_png(10))
    (tmp_path / "o.png").write_bytes(_png(10))
    (tmp_path / "r.png").write_bytes(_png(10))
    _patch_attachments(
        monkeypatch,
        {
            1: {"id": 1, "ticket_id": 5, "filename": "a.png", "mime_type": "image/png"},
            2: {"id": 2, "ticket_id": 99, "filename": "o.png", "mime_type": "image/png"},
            3: {"id": 3, "ticket_id": 5, "reply_id": 7, "filename": "r.png", "mime_type": "image/png"},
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
        phone_numbers=["0400111222"], attachment_ids=[1, 2, 3], sent_by_user_id=3,
    )
    assert [a.filename for a in calls[0]["attachments"]] == ["a.png"]


@pytest.mark.asyncio
async def test_send_reply_sms_passes_reply_ids_and_pictures(monkeypatch, tmp_path):
    (tmp_path / "a.png").write_bytes(_png(10))
    (tmp_path / "b.pdf").write_bytes(b"%PDF")
    _patch_attachments(
        monkeypatch,
        {
            1: {"id": 1, "ticket_id": 5, "filename": "a.png", "original_filename": "pic.png", "mime_type": "image/png"},
            2: {"id": 2, "ticket_id": 5, "filename": "b.pdf", "original_filename": "b.pdf", "mime_type": "application/pdf"},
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
    assert isinstance(await tr.retry_reply_sms(ticket_id=1, reply_id=9, sent_by_user_id=4), SendResult)
    assert (
        await tr.retry_reply_sms(ticket_id=1, reply_id=9, sent_by_user_id=4)
        is tr.RetryOutcome.NOTHING_TO_RETRY
    )
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_concurrent_retries_send_once(monkeypatch):
    rows = [_row(1, 9, "A", "failed", error="x")]
    _patch_rows(monkeypatch, rows)

    @asynccontextmanager
    async def lock(name, timeout=10):
        yield True  # SQLite behaviour: no real lock

    monkeypatch.setattr(tr.db, "acquire_lock", lock)

    async def list_reply_attachments(reply_id):
        await asyncio.sleep(0)
        return []

    monkeypatch.setattr(tr.attachments_repo, "list_reply_attachments", list_reply_attachments)
    sent = []

    async def fake_send(**kwargs):
        await asyncio.sleep(0.01)
        sent.append(kwargs)
        rows.append(_row(len(rows) + 1, 9, "A", "queued"))
        return SendResult("queued", "g", [1], None)

    monkeypatch.setattr(tr, "send_reply_sms", fake_send)
    results = await asyncio.gather(
        *(tr.retry_reply_sms(ticket_id=1, reply_id=9, sent_by_user_id=4) for _ in range(3))
    )
    assert len(sent) == 1
    assert results.count(tr.RetryOutcome.NOTHING_TO_RETRY) == 2


@pytest.mark.asyncio
async def test_retry_reports_busy_lock(monkeypatch):
    _patch_rows(monkeypatch, [_row(1, 9, "A", "failed")])

    @asynccontextmanager
    async def lock(name, timeout=10):
        yield False

    monkeypatch.setattr(tr.db, "acquire_lock", lock)
    assert (
        await tr.retry_reply_sms(ticket_id=1, reply_id=9, sent_by_user_id=4)
        is tr.RetryOutcome.BUSY
    )


@pytest.mark.asyncio
async def test_unreadable_failure_cannot_retry(monkeypatch):
    _patch_rows(monkeypatch, [_row(1, 9, "A", "failed", body=None, decrypt_error=True)])
    status = (await tr.reply_sms_statuses(1))[9]
    assert status.state == "failed" and status.can_retry is False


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


def _picture(name="a.heic", ctype="image/heic", size=900_000):
    return OutboundAttachment(filename=name, content_type=ctype, data=b"\x00" * size)


def _patch_send_env(monkeypatch, tmp_path, rows, files):
    for name, data in files.items():
        (tmp_path / name).write_bytes(data)
    _patch_attachments(monkeypatch, rows, tmp_path)
    calls, updated, created, warnings = [], [], [], []

    async def fake_send(**kwargs):
        calls.append(kwargs)
        return SendResult("queued", "g1", [1], None)

    async def update_status(message_id, **kwargs):
        updated.append((message_id, kwargs))

    async def create_message(**kwargs):
        created.append(kwargs)
        return 100 + len(created)

    monkeypatch.setattr(tr, "send_message", fake_send)
    monkeypatch.setattr(tr.sms_messages, "update_status", update_status)
    monkeypatch.setattr(tr.sms_messages, "create_message", create_message)
    monkeypatch.setattr(tr.logger, "warning", lambda msg, **kw: warnings.append((msg, kw)))
    return calls, updated, created, warnings


def test_shrink_report_lists_dropped_content_types():
    kept, dropped = tr.shrink_pictures_report(
        [_picture("a.heic"), _picture("b.heif", "image/heif")], budget=1_000_000
    )
    assert kept == [] and dropped == ["image/heic", "image/heif"]


@pytest.mark.asyncio
async def test_dropped_picture_with_text_sends_text_with_note_and_logs(monkeypatch, tmp_path):
    rows = {
        1: {"id": 1, "ticket_id": 5, "filename": "a.heic", "mime_type": "image/heic"},
        2: {"id": 2, "ticket_id": 5, "filename": "b.png", "mime_type": "image/png"},
    }
    calls, updated, created, warnings = _patch_send_env(
        monkeypatch, tmp_path, rows, {"a.heic": b"\x00" * 900_000, "b.png": _png(300)}
    )
    result = await tr.send_reply_sms(
        ticket_id=5, reply_id=81, text="secret text",
        phone_numbers=["0400111222"], attachment_ids=[1, 2], sent_by_user_id=3,
        pending_log_ids=[7],
    )
    assert result.status == "queued"
    (call,) = calls
    assert [a.filename for a in call["attachments"]] == ["b.png"]
    assert call["note"] == tr.PICTURE_NOTE and call["existing_log_ids"] == [7]
    assert warnings == [
        ("Ticket reply picture left out",
         {"ticket_id": 5, "reply_id": 81, "content_type": "image/heic", "count": 1})
    ]


@pytest.mark.asyncio
async def test_only_picture_dropped_and_no_text_fails_without_sending(monkeypatch, tmp_path):
    rows = {1: {"id": 1, "ticket_id": 5, "filename": "a.heic", "mime_type": "image/heic"}}
    calls, updated, created, warnings = _patch_send_env(
        monkeypatch, tmp_path, rows, {"a.heic": b"\x00" * 1_500_000}
    )
    result = await tr.send_reply_sms(
        ticket_id=5, reply_id=81, text="  ",
        phone_numbers=["0400111222"], attachment_ids=[1], sent_by_user_id=3,
        pending_log_ids=[7],
    )
    assert calls == []
    assert result.status == "failed" and result.error == tr.PICTURE_DROPPED_ERROR
    assert updated == [(7, {"status": "failed", "error": tr.PICTURE_DROPPED_ERROR})]
    assert created == []
    assert len(warnings) == 1


@pytest.mark.asyncio
async def test_only_picture_dropped_without_pending_rows_creates_failed_rows(monkeypatch, tmp_path):
    rows = {1: {"id": 1, "ticket_id": 5, "filename": "a.heic", "mime_type": "image/heic"}}
    calls, updated, created, _ = _patch_send_env(
        monkeypatch, tmp_path, rows, {"a.heic": b"\x00" * 1_500_000}
    )
    result = await tr.send_reply_sms(
        ticket_id=5, reply_id=81, text="",
        phone_numbers=["0400111222"], attachment_ids=[1], sent_by_user_id=3,
    )
    assert calls == [] and result.status == "failed"
    assert [c["status"] for c in created] == ["failed"] and created[0]["media_count"] == 0


@pytest.mark.asyncio
async def test_queue_reply_sms_creates_queued_rows(monkeypatch):
    created = []

    async def create_message(**kwargs):
        created.append(kwargs)
        return len(created)

    monkeypatch.setattr(tr.sms_messages, "create_message", create_message)
    ids = await tr.queue_reply_sms(
        ticket_id=5, reply_id=81, text="hi",
        phone_numbers=["0400111222", "0400 111 222", "0400333444"], sent_by_user_id=3,
    )
    assert ids == [1, 2]
    assert [c["status"] for c in created] == ["queued", "queued"]
    assert all(c["ticket_reply_id"] == 81 and c["source"] == "ticket_reply" for c in created)


@pytest.mark.asyncio
async def test_queued_row_gives_sending_status_immediately(monkeypatch):
    _patch_rows(monkeypatch, [_row(1, 9, "a", "queued")])
    status = (await tr.reply_sms_statuses(1))[9]
    assert status.state == "sending" and status.label == "SMS sending"


@pytest.mark.asyncio
async def test_picture_note_shows_in_sent_label(monkeypatch):
    _patch_rows(monkeypatch, [_row(1, 9, "a", "sent", error=tr.PICTURE_NOTE)])
    status = (await tr.reply_sms_statuses(1))[9]
    assert status.state == "sent" and status.error is None
    assert status.label == "SMS sent, picture left out" and status.note == tr.PICTURE_NOTE


@pytest.mark.asyncio
async def test_send_logged_marks_pending_rows_failed_on_unexpected_error(monkeypatch):
    async def boom(**kwargs):
        raise RuntimeError("secret 0400111222")

    updated = []

    async def update_status(message_id, **kwargs):
        updated.append((message_id, kwargs))

    monkeypatch.setattr(tr, "send_reply_sms", boom)
    monkeypatch.setattr(tr.sms_messages, "update_status", update_status)
    monkeypatch.setattr(tr.logger, "error", lambda *a, **k: None)
    await tr._send_logged(ticket_id=1, reply_id=9, pending_log_ids=[4, 5])
    assert [u[0] for u in updated] == [4, 5]
    assert all(u[1]["status"] == "failed" for u in updated)
