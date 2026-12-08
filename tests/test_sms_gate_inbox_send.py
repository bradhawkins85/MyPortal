from __future__ import annotations

import base64
import os
from io import BytesIO
from typing import Any

import pytest
from PIL import Image

from app.core.config import get_settings
from app.services.sms_gate import inbox, media, ticket_replies
from app.services.sms_gate.client import OutboundAttachment
from app.services.sms_gate.config import SMSGateNotConfigured
from app.services.sms_gate.sending import SendResult


def _image_bytes(fmt: str, size: int = 32, noise: bool = False) -> bytes:
    if noise:
        image = Image.frombytes("RGB", (size, size), os.urandom(size * size * 3))
    else:
        image = Image.new("RGB", (size, size), (200, 30, 30))
    buffer = BytesIO()
    image.save(buffer, format=fmt)
    return buffer.getvalue()


def _jpeg(name: str = "photo.jpg", **kwargs: Any) -> OutboundAttachment:
    return OutboundAttachment(name, "image/jpeg", _image_bytes("JPEG", **kwargs))


@pytest.fixture
def sms_keys(monkeypatch):
    settings = get_settings()
    key = base64.b64encode(b"a" * 32).decode()
    monkeypatch.setattr(settings, "sms_encryption_keys", f"k1:{key}")
    monkeypatch.setattr(settings, "sms_encryption_active_key_id", "k1")
    return settings


class _Spies:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.stored: list[tuple[Any, Any]] = []
        self.result = SendResult("queued", "g1", [7, 8], None)
        self.store_error: Exception | None = None


@pytest.fixture
def spies(monkeypatch):
    s = _Spies()

    async def fake_send(**kwargs):
        s.sent.append(kwargs)
        return s.result

    async def fake_store(message_ids, pictures):
        if s.store_error:
            raise s.store_error
        s.stored.append((list(message_ids), list(pictures)))
        return len(pictures)

    async def fake_module(slug):
        return {"enabled": True}

    monkeypatch.setattr(inbox, "send_message", fake_send)
    monkeypatch.setattr(inbox, "store_pictures", fake_store)
    monkeypatch.setattr(inbox, "is_enabled", lambda: True)
    monkeypatch.setattr(inbox.modules_service, "get_module", fake_module)
    return s


async def _send(numbers=("+61400111222",), text="Hi", pictures=()):
    return await inbox.send_inbox_message(
        numbers=list(numbers), text=text, pictures=list(pictures), sent_by_user_id=5
    )


@pytest.mark.asyncio
async def test_sends_with_inbox_source(spies):
    result = await _send(
        numbers=[" +61400111222 ", "+61400111222", "+61400333444"], text="Hi"
    )
    assert result is spies.result
    assert spies.sent == [
        {
            "phone_numbers": ["+61400111222", "+61400333444"],
            "text": "Hi",
            "source": "inbox",
            "attachments": [],
            "sent_by_user_id": 5,
        }
    ]
    assert spies.stored == []


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["not_enabled", "module_disabled"])
async def test_not_configured_fails_closed(monkeypatch, spies, case):
    if case == "not_enabled":
        monkeypatch.setattr(inbox, "is_enabled", lambda: False)
    else:
        async def disabled(slug):
            return {"enabled": False}

        monkeypatch.setattr(inbox.modules_service, "get_module", disabled)
    with pytest.raises(SMSGateNotConfigured):
        await _send()
    assert spies.sent == [] and spies.stored == []


_PDF = OutboundAttachment("a.pdf", "application/pdf", b"%PDF-1.4")
_JUNK = OutboundAttachment("a.jpg", "image/jpeg", b"not a picture")
_BIG = OutboundAttachment(
    "big.jpg", "image/jpeg", b"\xff\xd8" + b"0" * (inbox.MAX_PICTURE_BYTES + 1)
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("numbers", "text", "pictures", "error"),
    [
        ([], "Hi", [], inbox.ERR_NO_NUMBERS),
        (["  "], "Hi", [], inbox.ERR_NO_NUMBERS),
        (["12"], "Hi", [], inbox.ERR_BAD_NUMBER),
        (["0400 111 222 0400 333 444"], "Hi", [], inbox.ERR_BAD_NUMBER),
        ([f"+614001{i:05d}" for i in range(21)], "Hi", [], inbox.ERR_TOO_MANY_NUMBERS),
        (["+61400111222"], "", [], inbox.ERR_EMPTY),
        (["+61400111222"], "   ", [], inbox.ERR_EMPTY),
        (["+61400111222"], "x" * 1601, [], inbox.ERR_TEXT_TOO_LONG),
        (["+61400111222"], "Hi", [_jpeg()] * 6, inbox.ERR_TOO_MANY_PICTURES),
        (["+61400111222"], "Hi", [_PDF], inbox.ERR_NOT_A_PICTURE),
        (["+61400111222"], "Hi", [_JUNK], inbox.ERR_NOT_A_PICTURE),
        (["+61400111222"], "Hi", [_BIG], inbox.ERR_PICTURE_TOO_BIG),
    ],
)
async def test_rejects_invalid_input(spies, numbers, text, pictures, error):
    with pytest.raises(inbox.InboxSendError) as excinfo:
        await _send(numbers=numbers, text=text, pictures=pictures)
    assert str(excinfo.value) == error
    assert spies.sent == [] and spies.stored == []


@pytest.mark.asyncio
async def test_crlf_is_normalised_before_length_check_and_send(spies):
    posted = "a\r\n" * 799 + "a"
    assert len(posted) > inbox.MAX_TEXT_CHARS
    await _send(text=posted)
    assert spies.sent[0]["text"] == "a\n" * 799 + "a"
    assert len(spies.sent[0]["text"]) == 1599
    await _send(text="one\rtwo\r\nthree")
    assert spies.sent[1]["text"] == "one\ntwo\nthree"


@pytest.mark.asyncio
async def test_accepts_fifteen_digit_number(spies):
    await _send(numbers=["+123456789012345"])
    assert spies.sent[0]["phone_numbers"] == ["+123456789012345"]


@pytest.mark.asyncio
async def test_picture_only_message_is_allowed(spies):
    await _send(text="", pictures=[_jpeg()])
    assert spies.sent[0]["text"] == ""
    assert len(spies.sent[0]["attachments"]) == 1


def test_looks_like_picture():
    assert inbox.looks_like_picture(_jpeg())
    assert inbox.looks_like_picture(
        OutboundAttachment("a.png", "image/png", _image_bytes("PNG"))
    )
    assert inbox.looks_like_picture(
        OutboundAttachment("a.heic", "image/heic", b"\x00\x00\x00\x18ftypheic")
    )
    assert inbox.looks_like_picture(
        OutboundAttachment("a.png", "image/png", _image_bytes("JPEG"))
    )
    assert not inbox.looks_like_picture(
        OutboundAttachment("a.gif", "image/gif", b"just some text")
    )
    assert not inbox.looks_like_picture(
        OutboundAttachment("a.mp4", "image/heic", b"\x00\x00\x00\x18ftypisom")
    )


@pytest.mark.asyncio
async def test_pictures_shrunk_to_budget(monkeypatch, spies):
    calls: list[int] = []
    real = ticket_replies.shrink_pictures_report

    def spy(pictures, **kwargs):
        calls.append(len(pictures))
        return real(pictures, **kwargs)

    monkeypatch.setattr(ticket_replies, "shrink_pictures_report", spy)
    pictures = [_jpeg(f"p{i}.jpg", size=1100, noise=True) for i in range(2)]
    for picture in pictures:
        assert len(picture.data) > 600_000
    await _send(pictures=pictures)
    sent = spies.sent[0]["attachments"]
    assert len(calls) == 1
    assert sum(len(p.data) for p in sent) <= ticket_replies.MMS_MAX_TOTAL_BYTES


@pytest.mark.asyncio
async def test_unshrinkable_pictures_raise_before_send(monkeypatch, spies):
    def too_large(pictures, **kwargs):
        raise ticket_replies.MMSTooLarge("x")

    monkeypatch.setattr(ticket_replies, "shrink_pictures_report", too_large)
    with pytest.raises(inbox.InboxSendError) as excinfo:
        await _send(pictures=[_jpeg()])
    assert str(excinfo.value) == ticket_replies.TOO_LARGE_ERROR

    monkeypatch.setattr(
        ticket_replies, "shrink_pictures_report", lambda pictures, **kw: ([], ["image/jpeg"])
    )
    with pytest.raises(inbox.InboxSendError) as excinfo:
        await _send(pictures=[_jpeg()])
    assert str(excinfo.value) == ticket_replies.PICTURE_DROPPED_ERROR
    assert spies.sent == []


@pytest.mark.asyncio
async def test_stored_picture_is_encrypted_on_disk(monkeypatch, tmp_path, sms_keys):
    monkeypatch.setattr(media, "_storage_dir", lambda: tmp_path)
    rows: dict[int, dict[str, Any]] = {}

    async def fake_create(*, message_id, storage_name, filename, content_type, size_bytes):
        row_id = len(rows) + 1
        rows[row_id] = {
            "id": row_id, "message_id": message_id, "storage_name": storage_name,
            "filename": filename, "content_type": content_type, "size_bytes": size_bytes,
        }
        return row_id

    async def fake_get(message_id, attachment_id):
        row = rows.get(attachment_id)
        return dict(row) if row and row["message_id"] == message_id else None

    monkeypatch.setattr(media.sms_message_attachments, "create_attachment", fake_create)
    monkeypatch.setattr(media.sms_message_attachments, "get_attachment", fake_get)

    picture = _jpeg("passport.jpg")
    assert await media.store_pictures([7, 8], [picture]) == 1
    files = list(tmp_path.iterdir())
    assert len(files) == 1 and files[0].suffix == ".bin"
    raw = files[0].read_bytes()
    assert b"\xff\xd8" not in raw and b"passport" not in raw
    assert len({r["storage_name"] for r in rows.values()}) == 1 and len(rows) == 2

    row, data = await media.load_picture(7, 1)
    assert data == picture.data and row["filename"] == "passport.jpg"
    assert await media.load_picture(9, 1) is None
    assert await media.load_picture(7, 99) is None

    files[0].write_bytes(raw + b"A")
    assert await media.load_picture(7, 1) is None
    files[0].unlink()
    assert await media.load_picture(7, 1) is None


@pytest.mark.asyncio
async def test_load_picture_rejects_unsafe_storage_name(monkeypatch, tmp_path, sms_keys):
    monkeypatch.setattr(media, "_storage_dir", lambda: tmp_path)

    async def fake_get(message_id, attachment_id):
        return {"storage_name": "../../etc/passwd", "filename": "x"}

    monkeypatch.setattr(media.sms_message_attachments, "get_attachment", fake_get)
    assert await media.load_picture(1, 1) is None


@pytest.mark.asyncio
async def test_send_stores_pictures_after_send(spies):
    picture = _jpeg()
    await _send(pictures=[picture])
    assert spies.stored == [([7, 8], [picture])]

    spies.stored.clear()
    spies.result = SendResult("failed", None, [9], "SMS Gate unreachable")
    result = await _send(pictures=[picture])
    assert result.status == "failed"
    assert spies.stored == [([9], [picture])]


@pytest.mark.asyncio
async def test_storage_failure_does_not_fail_send(monkeypatch, spies):
    spies.store_error = OSError("disk full: passport.jpg")
    warnings: list[tuple[tuple, dict]] = []
    monkeypatch.setattr(
        inbox.logger, "warning", lambda *a, **k: warnings.append((a, k))
    )
    result = await _send(pictures=[_jpeg("passport.jpg")])
    assert result is spies.result
    assert len(warnings) == 1
    args, kwargs = warnings[0]
    assert kwargs == {"error": "OSError", "log_ids": [7, 8]}
    assert "passport" not in repr(warnings)


def _other_format(fmt: str) -> bytes:
    if fmt == "EPS":
        return b"%!PS-Adobe-3.0 EPSF-3.0\n%%BoundingBox: 0 0 10 10\nshowpage\n"
    return _image_bytes(fmt)


@pytest.mark.asyncio
@pytest.mark.parametrize("fmt", ["BMP", "TIFF", "EPS"])
async def test_non_web_formats_labelled_jpeg_are_refused(spies, fmt):
    picture = OutboundAttachment("a.jpg", "image/jpeg", _other_format(fmt))
    assert not inbox.looks_like_picture(picture)
    with pytest.raises(inbox.InboxSendError) as excinfo:
        await _send(pictures=[picture])
    assert str(excinfo.value) == inbox.ERR_NOT_A_PICTURE
    assert spies.sent == [] and spies.stored == []


@pytest.mark.parametrize("fmt", ["BMP", "TIFF", "EPS"])
def test_shrink_refuses_non_web_formats(fmt):
    picture = OutboundAttachment("a.jpg", "image/jpeg", _other_format(fmt))
    kept, dropped = ticket_replies.shrink_pictures_report([picture], budget=1)
    assert kept == [] and dropped == ["image/jpeg"]


@pytest.mark.asyncio
async def test_store_failure_cleans_up_files(monkeypatch, tmp_path, sms_keys):
    monkeypatch.setattr(media, "_storage_dir", lambda: tmp_path)

    async def failing_create(**kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(media.sms_message_attachments, "create_attachment", failing_create)
    with pytest.raises(RuntimeError):
        await media.store_pictures([7], [_jpeg()])
    assert list(tmp_path.iterdir()) == []
