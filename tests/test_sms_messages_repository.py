from __future__ import annotations

import base64
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.core.config import get_settings
from app.core.database import Database, db
from app.repositories import sms_messages
from app.security.sms_crypto import phone_fingerprint


def _key(byte: bytes) -> str:
    return base64.b64encode(byte * 32).decode()


@pytest.fixture
def sms_settings(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "sms_encryption_keys", f"k1:{_key(b'a')}")
    monkeypatch.setattr(settings, "sms_encryption_active_key_id", "k1")
    monkeypatch.setattr(settings, "sms_fingerprint_key", _key(b"c"))
    return settings


@pytest.fixture
def captured(monkeypatch):
    calls: list[tuple[str, str, tuple]] = []
    state: dict = {"row": None}

    async def fake_insert(query, params=()):
        calls.append(("insert", query, tuple(params)))
        return 1

    async def fake_execute(query, params=()):
        calls.append(("execute", query, tuple(params)))

    async def fake_fetch_one(query, params=()):
        calls.append(("fetch_one", query, tuple(params)))
        return state["row"]

    async def fake_fetch_all(query, params=()):
        calls.append(("fetch_all", query, tuple(params)))
        return state.get("rows", [])

    monkeypatch.setattr(db, "execute_returning_lastrowid", fake_insert)
    monkeypatch.setattr(db, "execute", fake_execute)
    monkeypatch.setattr(db, "fetch_one", fake_fetch_one)
    monkeypatch.setattr(db, "fetch_all", fake_fetch_all)
    return calls, state


def _flatten(params: tuple) -> str:
    return " ".join(str(p) for p in params)


_COLUMNS = (
    "id", "public_id", "direction", "phone_fingerprint", "phone_number_enc",
    "contact_name_enc", "body_enc", "media_count", "status", "error_enc",
    "source", "gateway_message_id", "ticket_id", "ticket_reply_id",
    "sent_by_user_id", "occurred_at", "status_at", "created_at", "updated_at",
)


def _row_from_insert(query: str, params: tuple) -> dict:
    cols_part = query.split("(", 1)[1].split(")", 1)[0]
    cols = [c.strip() for c in cols_part.split(",")]
    assert len(cols) == len(params)
    row = {c: None for c in _COLUMNS}
    row.update(dict(zip(cols, params)))
    row["id"] = 1
    return row


@pytest.mark.asyncio
async def test_create_message_stores_no_plaintext(sms_settings, captured):
    calls, _ = captured
    message_id = await sms_messages.create_message(
        direction="inbound",
        phone_number="+61400123456",
        body="secret PIN 1234",
        status="received",
        source="sms_gate",
        contact_name="Alice Example",
    )
    assert message_id == 1
    kind, query, params = calls[0]
    assert kind == "insert"
    assert "1234" not in _flatten(params)
    assert "400123456" not in _flatten(params)
    assert "Alice" not in _flatten(params)
    assert phone_fingerprint("+61400123456") in params


@pytest.mark.asyncio
async def test_create_message_rejects_number_without_digits(sms_settings, captured):
    with pytest.raises(ValueError):
        await sms_messages.create_message(
            direction="inbound", phone_number=" -() ", body="x",
            status="received", source="sms_gate",
        )
    assert not captured[0]


@pytest.mark.asyncio
async def test_get_message_decrypts(sms_settings, captured):
    calls, state = captured
    await sms_messages.create_message(
        direction="inbound", phone_number="+61400123456", body="secret PIN 1234",
        status="received", source="sms_gate", contact_name="Alice",
    )
    _, query, params = calls[0]
    state["row"] = _row_from_insert(query, params)
    message = await sms_messages.get_message(1)
    assert message["body"] == "secret PIN 1234"
    assert message["phone_number"] == "+61400123456"
    assert message["contact_name"] == "Alice"
    assert message["error"] is None
    assert "decrypt_error" not in message or not message["decrypt_error"]
    assert "body_enc" not in message


@pytest.mark.asyncio
async def test_get_message_missing_returns_none(sms_settings, captured):
    assert await sms_messages.get_message(99) is None


@pytest.mark.asyncio
async def test_get_message_tolerates_undecryptable_field(sms_settings, captured):
    calls, state = captured
    await sms_messages.create_message(
        direction="inbound", phone_number="+61400123456", body="hello",
        status="received", source="sms_gate",
    )
    row = _row_from_insert(calls[0][1], calls[0][2])
    row["body_enc"] = "v1:k1:AAAA:BBBB"
    state["row"] = row
    message = await sms_messages.get_message(1)
    assert message["body"] is None
    assert message["decrypt_error"] is True
    assert message["phone_number"] == "+61400123456"


@pytest.mark.asyncio
async def test_get_message_tolerates_missing_keys(sms_settings, captured, monkeypatch):
    calls, state = captured
    await sms_messages.create_message(
        direction="inbound", phone_number="+61400123456", body="hello",
        status="received", source="sms_gate",
    )
    state["row"] = _row_from_insert(calls[0][1], calls[0][2])
    monkeypatch.setattr(sms_settings, "sms_encryption_keys", "")
    message = await sms_messages.get_message(1)
    assert message["body"] is None
    assert message["phone_number"] is None
    assert message["decrypt_error"] is True


@pytest.mark.asyncio
async def test_update_status_sql_is_parameterised(sms_settings, captured):
    calls, state = captured
    state["row"] = {"public_id": "abc123"}
    await sms_messages.update_status(
        7, status="failed", error="carrier said 'no'; DROP TABLE x",
        gateway_message_id="gw-1",
        at=datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc),
    )
    kind, query, params = [c for c in calls if c[0] == "execute"][0]
    assert "DROP TABLE" not in query and "carrier" not in query
    assert query.count("?") == len(params)
    assert "failed" in params and "gw-1" in params
    assert "carrier" not in _flatten(params)
    assert params[-1] == 7


@pytest.mark.asyncio
async def test_update_status_without_error_clears_nothing_extra(sms_settings, captured):
    calls, state = captured
    await sms_messages.update_status(7, status="sent")
    kind, query, params = [c for c in calls if c[0] == "execute"][0]
    assert query.count("?") == len(params)
    assert "error_enc" not in query


@pytest.mark.asyncio
async def test_link_ticket_parameterised(sms_settings, captured):
    calls, _ = captured
    await sms_messages.link_ticket(3, ticket_id=10, ticket_reply_id=None)
    kind, query, params = calls[0]
    assert query.count("?") == len(params)
    assert params[-3:] == (10, None, 3)


@pytest.mark.asyncio
async def test_find_by_gateway_message_filters(sms_settings, captured):
    calls, state = captured
    state["rows"] = [{"id": 1}]
    rows = await sms_messages.find_by_gateway_message("inbound", "gw-1")
    assert rows == [{"id": 1}]
    _, query, params = calls[0]
    assert params == ("inbound", "gw-1")
    await sms_messages.find_by_gateway_message("inbound", "gw-1", "f" * 64)
    _, query, params = calls[1]
    assert query.count("?") == len(params) == 3


def test_migration_defines_table():
    path = Path("migrations/630_sms_messages.sql")
    text = path.read_text(encoding="utf-8")
    assert text.startswith("-- phase: expand")
    assert "CREATE TABLE IF NOT EXISTS sms_messages" in text
    assert "public_id CHAR(32) NOT NULL" in text
    Database()._migration_metadata(path)


@pytest.mark.asyncio
async def test_list_ticket_reply_messages_decrypts_and_binds(sms_settings, captured):
    calls, state = captured
    await sms_messages.create_message(
        direction="outbound", phone_number="+61400123456", body="reply text",
        status="queued", source="ticket_reply", ticket_id=12, ticket_reply_id=7,
    )
    state["rows"] = [_row_from_insert(calls[0][1], calls[0][2])]
    rows = await sms_messages.list_ticket_reply_messages(12)
    _, query, params = calls[-1]
    assert "ticket_id = ?" in query and "ticket_reply_id IS NOT NULL" in query
    assert query.rstrip().endswith("ORDER BY id ASC")
    assert params == ("outbound", 12)
    assert rows[0]["body"] == "reply text"
    assert rows[0]["phone_number"] == "+61400123456"
