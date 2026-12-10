from __future__ import annotations

import base64
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.core.config import get_settings
from app.core.database import db
from app.repositories import sms_message_attachments, sms_messages
from app.repositories.sms_messages import MessageFilters, NAME_SCAN_LIMIT
from app.security.sms_crypto import phone_fingerprint

MIGRATION = Path(__file__).resolve().parents[1] / "migrations" / "632_sms_message_attachments.sql"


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
    state: dict = {"rows": [], "row": None, "total": 0}

    async def fake_insert(query, params=()):
        calls.append(("insert", query, tuple(params)))
        return 7

    async def fake_fetch_one(query, params=()):
        calls.append(("fetch_one", query, tuple(params)))
        if "COUNT(*)" in query:
            return {"total": state["total"]}
        return state["row"]

    async def fake_fetch_all(query, params=()):
        calls.append(("fetch_all", query, tuple(params)))
        return state["rows"]

    monkeypatch.setattr(db, "execute_returning_lastrowid", fake_insert)
    monkeypatch.setattr(db, "fetch_one", fake_fetch_one)
    monkeypatch.setattr(db, "fetch_all", fake_fetch_all)
    return calls, state


_COLUMNS = (
    "id", "public_id", "direction", "phone_fingerprint", "phone_number_enc",
    "contact_name_enc", "body_enc", "media_count", "status", "error_enc",
    "source", "gateway_message_id", "ticket_id", "ticket_reply_id",
    "sent_by_user_id", "occurred_at", "status_at", "created_at", "updated_at",
)


async def _encrypted_row(calls, row_id: int, name: str | None, body: str = "hello") -> dict:
    await sms_messages.create_message(
        direction="inbound", phone_number="+61400111222", body=body,
        status="received", source="sms_gate", contact_name=name,
    )
    _, query, params = calls.pop()
    cols = [c.strip() for c in query.split("(", 1)[1].split(")", 1)[0].split(",")]
    row = {c: None for c in _COLUMNS}
    row.update(dict(zip(cols, params)))
    row["id"] = row_id
    return row


def test_migration_creates_attachments_table():
    sql = MIGRATION.read_text()
    assert "-- phase: expand" in sql
    assert "CREATE TABLE IF NOT EXISTS sms_message_attachments" in sql
    assert "filename_enc" in sql
    assert "CREATE INDEX IF NOT EXISTS idx_sms_message_attachments_message" in sql
    assert "CREATE UNIQUE INDEX IF NOT EXISTS uq_sms_message_attachments_public_id" in sql
    assert "FOREIGN KEY" not in sql


@pytest.mark.asyncio
async def test_list_messages_binds_filters(sms_settings, captured):
    calls, _ = captured
    since = datetime(2026, 1, 2, 3, 4, tzinfo=timezone.utc)
    await sms_messages.list_messages(
        MessageFilters(direction="inbound", status="failed", since=since),
        page=2, page_size=50,
    )
    kinds = {kind: (query, params) for kind, query, params in calls}
    query, params = kinds["fetch_all"]
    assert "direction = ? AND status = ? AND occurred_at >= ?" in query
    assert query.endswith("LIMIT ? OFFSET ?")
    assert params == ("inbound", "failed", datetime(2026, 1, 2, 3, 4), 50, 50)
    assert "failed" not in query
    count_query, count_params = kinds["fetch_one"]
    assert "direction = ? AND status = ? AND occurred_at >= ?" in count_query
    assert count_params == params[:3]


@pytest.mark.asyncio
async def test_sort_allowlist_rejects_unknown(sms_settings, captured):
    calls, _ = captured
    await sms_messages.list_messages(
        MessageFilters(direction="x"),  # type: ignore[arg-type]
        sort="id; DROP TABLE sms_messages", page=-3, page_size=10_000,
    )
    _, query, params = next(c for c in calls if c[0] == "fetch_all")
    assert "ORDER BY occurred_at DESC, id DESC" in query
    assert "DROP" not in query
    assert "direction = ?" not in query
    assert params[-2:] == (100, 0)


@pytest.mark.asyncio
async def test_number_search_uses_fingerprint(sms_settings, captured):
    calls, _ = captured
    await sms_messages.list_messages(MessageFilters(query="+61 400 111 222"))
    _, query, params = next(c for c in calls if c[0] == "fetch_all")
    assert "phone_fingerprint IN (" in query
    assert "LIKE" not in query
    assert phone_fingerprint("+61400111222") in params
    assert phone_fingerprint("0400111222") in params
    assert query.count("?") == len(params)


@pytest.mark.asyncio
async def test_name_search_scans_decrypted_window(sms_settings, captured):
    calls, state = captured
    state["rows"] = [
        await _encrypted_row(calls, 1, "Anna Lee"),
        await _encrypted_row(calls, 2, "Bob"),
        await _encrypted_row(calls, 3, None),
    ]
    page = await sms_messages.list_messages(MessageFilters(query="ANN"))
    assert [r["contact_name"] for r in page.rows] == ["Anna Lee"]
    assert page.total == 1
    assert page.name_scan_capped is False
    _, query, params = next(c for c in calls if c[0] == "fetch_all")
    assert "LIKE" not in query
    assert params[-1] == NAME_SCAN_LIMIT

    row = state["rows"][0]
    state["rows"] = [dict(row, id=i) for i in range(NAME_SCAN_LIMIT)]
    capped = await sms_messages.list_messages(MessageFilters(query="ann"), page_size=100)
    assert capped.name_scan_capped is True
    assert capped.total == NAME_SCAN_LIMIT
    assert len(capped.rows) == 100


@pytest.mark.asyncio
async def test_unreadable_row_does_not_fail_listing(sms_settings, captured):
    calls, state = captured
    good = await _encrypted_row(calls, 1, "Anna")
    bad = dict(await _encrypted_row(calls, 2, "Bob"), body_enc="v1:gone:AAAA:AAAA")
    state["rows"] = [bad, good]
    state["total"] = 2
    page = await sms_messages.list_messages(MessageFilters())
    assert page.rows[0]["decrypt_error"] is True
    assert page.rows[0]["body"] is None
    assert page.rows[1]["body"] == "hello"
    assert "decrypt_error" not in page.rows[1]


@pytest.mark.asyncio
async def test_attachment_filename_is_encrypted(sms_settings, captured):
    calls, state = captured
    attachment_id = await sms_message_attachments.create_attachment(
        message_id=4, storage_name="x.bin", filename="secret.jpg",
        content_type="image/jpeg", size_bytes=10,
    )
    assert attachment_id == 7
    _, query, params = calls.pop()
    assert "secret.jpg" not in " ".join(str(p) for p in params)
    columns = [
        c.strip() for c in query.split("(", 1)[1].split(")", 1)[0].split(",")
    ]
    row = dict(zip(columns, params), id=attachment_id)
    state["rows"] = [row]
    listed = await sms_message_attachments.list_for_message(4)
    assert listed[0]["filename"] == "secret.jpg"
    assert "filename_enc" not in listed[0]

    state["row"] = None  # the id/message pair does not match in SQL
    assert await sms_message_attachments.get_attachment(5, attachment_id) is None
    _, get_query, get_params = calls[-1]
    assert "id = ? AND message_id = ?" in get_query
    assert get_params == (attachment_id, 5)


@pytest.mark.asyncio
async def test_name_search_scans_newest_created_then_sorts(sms_settings, captured):
    calls, state = captured
    first = await _encrypted_row(calls, 1, "Anna One")
    second = await _encrypted_row(calls, 2, "Anna Two")
    first["occurred_at"] = datetime(2026, 1, 1)
    second["occurred_at"] = datetime(2026, 1, 2)
    state["rows"] = [second, first]
    page = await sms_messages.list_messages(MessageFilters(query="anna"), sort="oldest")
    _, query, params = next(c for c in calls if c[0] == "fetch_all")
    assert "ORDER BY created_at DESC, id DESC LIMIT ?" in query
    assert params[-1] == NAME_SCAN_LIMIT
    assert [r["id"] for r in page.rows] == [1, 2]


@pytest.mark.asyncio
async def test_name_search_skips_unreadable_rows(sms_settings, captured):
    calls, state = captured
    good = await _encrypted_row(calls, 1, "Anna")
    bad = dict(await _encrypted_row(calls, 2, "Anna"), contact_name_enc="v1:gone:AAAA:AAAA")
    state["rows"] = [bad, good]
    page = await sms_messages.list_messages(MessageFilters(query="anna"))
    assert [r["id"] for r in page.rows] == [1]
    assert page.total == 1


@pytest.mark.asyncio
async def test_name_search_page_past_last_match(sms_settings, captured):
    calls, state = captured
    state["rows"] = [await _encrypted_row(calls, 1, "Anna")]
    page = await sms_messages.list_messages(MessageFilters(query="anna"), page=3)
    assert page.rows == []
    assert page.total == 1


@pytest.mark.asyncio
async def test_number_search_count_query_uses_fingerprint(sms_settings, captured):
    calls, state = captured
    state["total"] = 4
    page = await sms_messages.list_messages(MessageFilters(query="0400 111 222"))
    _, query, params = next(c for c in calls if c[0] == "fetch_one")
    assert "COUNT(*)" in query and "phone_fingerprint IN (" in query
    assert "LIKE" not in query
    assert set(params) == {phone_fingerprint("0400111222"), phone_fingerprint("61400111222")}
    assert query.count("?") == len(params)
    assert page.total == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("stored,searched", [("+61411222333", "0411222333"), ("0411222333", "+61 411 222 333")])
async def test_number_search_matches_either_spelling(sms_settings, monkeypatch, stored, searched):
    row_fp = phone_fingerprint(stored)

    async def fake_count(query, params=()):
        assert query.count("?") == len(params)
        return {"total": 1 if row_fp in params else 0}

    async def fake_all(query, params=()):
        assert query.count("?") == len(params)
        return [{"id": 1}] if row_fp in params else []

    monkeypatch.setattr(db, "fetch_one", fake_count)
    monkeypatch.setattr(db, "fetch_all", fake_all)
    monkeypatch.setattr(sms_messages, "_decrypt_row", lambda r: r)
    page = await sms_messages.list_messages(MessageFilters(query=searched))
    assert page.total == 1 and page.rows == [{"id": 1}]


@pytest.mark.asyncio
async def test_list_conversations_takes_newest_message_per_number(sms_settings, captured):
    calls, state = captured
    state["rows"] = [await _encrypted_row(calls, 9, "Anna Lee")]
    state["total"] = 4
    original_fetch_one = db.fetch_one

    async def count_distinct(query, params=()):
        calls.append(("fetch_one", query, tuple(params)))
        return {"total": 4}

    db.fetch_one = count_distinct
    try:
        page = await sms_messages.list_conversations(page=2, page_size=10)
    finally:
        db.fetch_one = original_fetch_one
    assert page.total == 4 and page.page == 2
    assert page.rows[0]["contact_name"] == "Anna Lee" and page.rows[0]["phone_number"] == "+61400111222"
    _, count_query, count_params = next(c for c in calls if c[0] == "fetch_one")
    assert "COUNT(DISTINCT phone_fingerprint)" in count_query and count_params == ()
    _, query, params = next(c for c in calls if c[0] == "fetch_all")
    assert "MAX(id)" in query and "GROUP BY phone_fingerprint" in query
    assert "ORDER BY m.occurred_at DESC, m.id DESC LIMIT ? OFFSET ?" in query
    assert params == (10, 10)


@pytest.mark.asyncio
async def test_list_conversations_binds_fingerprints(sms_settings, captured):
    calls, _ = captured
    fingerprints = sms_messages.fingerprints_for_numbers(["+61 400 111 222", "12"])
    assert phone_fingerprint("+61400111222") in fingerprints
    assert phone_fingerprint("0400111222") in fingerprints
    await sms_messages.list_conversations(fingerprints=fingerprints)
    for kind, query, params in calls:
        assert query.count("?") == len(params), kind
        assert "phone_fingerprint IN (" in query
        assert params[: len(fingerprints)] == tuple(fingerprints)
    calls.clear()
    empty = await sms_messages.list_conversations(fingerprints=[])
    assert empty.rows == [] and empty.total == 0 and calls == []


@pytest.mark.asyncio
async def test_list_thread_is_oldest_first_and_capped(sms_settings, captured):
    calls, state = captured
    state["rows"] = [await _encrypted_row(calls, 2, None, "newer"), await _encrypted_row(calls, 1, None, "older")]
    rows = await sms_messages.list_thread("fp", limit=10_000)
    assert [row["body"] for row in rows] == ["older", "newer"]
    _, query, params = calls[-1]
    assert "WHERE phone_fingerprint = ? ORDER BY occurred_at DESC, id DESC LIMIT ?" in query
    assert params == ("fp", sms_messages.THREAD_LIMIT)
