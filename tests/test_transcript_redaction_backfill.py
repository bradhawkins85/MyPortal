"""Existing call transcriptions, and copies of them, are redacted once."""
from __future__ import annotations

from pathlib import Path

import aiosqlite
import pytest

from app.core.database import Database
from app.services import rag_outbox
from app.services import transcript_redaction_backfill as backfill
from app.services.transcript_redaction import CARD, PASSPORT

CARD_TEXT = "card is 4111 1111 1111 1111 thanks"
PASSPORT_TEXT = "my passport is PA1234567"

SCHEMA = """
CREATE TABLE call_recordings (
    id INTEGER PRIMARY KEY, transcription TEXT, ai_summary TEXT,
    ai_match_reason TEXT, ai_should_create_ticket_reason TEXT,
    transcription_redacted INTEGER NOT NULL DEFAULT 0,
    linked_ticket_id INTEGER, ai_matched_ticket_id INTEGER
);
CREATE TABLE voice_monitor_contents (attempt_id INTEGER PRIMARY KEY, transcript_text TEXT);
CREATE TABLE webhook_events (id INTEGER PRIMARY KEY, name TEXT, response_body TEXT, last_error TEXT);
CREATE TABLE webhook_event_attempts (
    id INTEGER PRIMARY KEY, event_id INTEGER, response_body TEXT, error_message TEXT
);
CREATE TABLE tickets (
    id INTEGER PRIMARY KEY, module_slug TEXT, description TEXT, ai_summary TEXT, resolution_steps TEXT
);
CREATE TABLE ticket_replies (
    id INTEGER PRIMARY KEY, ticket_id INTEGER, body TEXT, external_reference TEXT
);
"""


@pytest.fixture
async def sqlite_db(monkeypatch):
    database = Database()
    database._use_sqlite = True
    conn = await aiosqlite.connect(":memory:")
    conn.row_factory = aiosqlite.Row
    database._sqlite_conn = conn
    await conn.executescript(SCHEMA)
    migration = Path("migrations/623_transcript_redaction_state.sql").read_text(encoding="utf-8")
    await conn.executescript(database._adapt_sql_for_sqlite(migration))
    await conn.executescript(
        f"""
        INSERT INTO call_recordings VALUES
            (1, '{CARD_TEXT}', 'Caller gave {CARD_TEXT}', NULL, NULL, 0, 31, NULL),
            (2, 'Printer is jammed, call 0412 345 678', 'Printer jam', NULL, NULL, 0, NULL, 33),
            (3, 'card is [REDACTED CARD NUMBER] thanks', NULL, NULL, NULL, 0, NULL, NULL),
            (4, 'No numbers here', NULL, NULL, NULL, 1, NULL, NULL);
        INSERT INTO voice_monitor_contents VALUES (5, '{PASSPORT_TEXT}'), (6, NULL);
        INSERT INTO webhook_events VALUES
            (10, 'whisperx_transcription_1', '{{"text": "{CARD_TEXT}"}}', NULL),
            (11, 'xero.invoice', 'Order 4111 1111 1111 1111', NULL);
        INSERT INTO webhook_event_attempts VALUES
            (20, 10, '{{"text": "{CARD_TEXT}"}}', NULL),
            (21, 11, 'Order 4111 1111 1111 1111', NULL);
        INSERT INTO tickets VALUES
            (30, 'call-recordings', '<p>{PASSPORT_TEXT}</p>', 'Summary: {CARD_TEXT}', NULL),
            (31, NULL, 'Customer said {PASSPORT_TEXT}', 'Caller read {CARD_TEXT}', 'Took {PASSPORT_TEXT}'),
            (32, NULL, 'Order {CARD_TEXT}', 'Order {CARD_TEXT}', NULL),
            (33, NULL, 'Printer', 'Paid with {CARD_TEXT}', NULL);
        INSERT INTO ticket_replies VALUES
            (40, 31, '**Full Call Transcription:**\n\n{CARD_TEXT}', NULL),
            (41, 31, '**Transcription of vm.wav:**\n\n{CARD_TEXT}', NULL),
            (42, 31, 'AI notes: {CARD_TEXT}', 'call-recording:1'),
            (43, 31, 'Tech note {CARD_TEXT}', NULL),
            (44, 30, '<p><strong>Voicemail</strong></p><p><strong>Transcript</strong></p><p>{CARD_TEXT}</p>', NULL);
        """
    )
    await conn.commit()
    monkeypatch.setattr(backfill, "db", database)
    queued: list[int] = []

    async def fake_enqueue(source_type, source_id, **kwargs):
        queued.append(source_id)

    monkeypatch.setattr(rag_outbox, "enqueue", fake_enqueue)
    database.queued = queued
    try:
        yield database
    finally:
        await conn.close()


async def _value(database: Database, sql: str):
    row = await database.fetch_one(sql)
    return next(iter(row.values()))


@pytest.mark.anyio("asyncio")
async def test_backfill_redacts_transcripts_and_their_copies(sqlite_db):
    summary = await backfill.redact_existing_transcriptions(batch_size=1)

    assert summary["call_recordings"] == 3
    flags = await sqlite_db.fetch_all(
        "SELECT id, transcription_redacted FROM call_recordings ORDER BY id"
    )
    assert [(r["id"], r["transcription_redacted"]) for r in flags] == [
        (1, 1), (2, 0), (3, 1), (4, 0)
    ]
    assert await _value(sqlite_db, "SELECT transcription FROM call_recordings WHERE id = 1") == (
        f"card is {CARD} thanks"
    )
    assert CARD in await _value(sqlite_db, "SELECT ai_summary FROM call_recordings WHERE id = 1")
    assert await _value(sqlite_db, "SELECT transcription FROM call_recordings WHERE id = 2") == (
        "Printer is jammed, call 0412 345 678"
    )
    assert await _value(
        sqlite_db, "SELECT transcript_text FROM voice_monitor_contents WHERE attempt_id = 5"
    ) == f"my passport is {PASSPORT}"
    assert CARD in await _value(sqlite_db, "SELECT response_body FROM webhook_events WHERE id = 10")
    assert CARD in await _value(
        sqlite_db, "SELECT response_body FROM webhook_event_attempts WHERE id = 20"
    )
    assert PASSPORT in await _value(sqlite_db, "SELECT description FROM tickets WHERE id = 30")
    assert CARD in await _value(sqlite_db, "SELECT ai_summary FROM tickets WHERE id = 30")
    # Tickets a call was linked or AI-matched to: AI-written text is redacted.
    assert CARD in await _value(sqlite_db, "SELECT ai_summary FROM tickets WHERE id = 31")
    assert PASSPORT in await _value(sqlite_db, "SELECT resolution_steps FROM tickets WHERE id = 31")
    assert CARD in await _value(sqlite_db, "SELECT ai_summary FROM tickets WHERE id = 33")
    assert summary["linked_tickets"] == 2
    for reply_id in (40, 41, 42, 44):
        body = await _value(sqlite_db, f"SELECT body FROM ticket_replies WHERE id = {reply_id}")
        assert CARD in body and "4111" not in body

    # Data that did not come from a call transcription is left alone.
    assert "4111" in await _value(sqlite_db, "SELECT response_body FROM webhook_events WHERE id = 11")
    assert "4111" in await _value(
        sqlite_db, "SELECT response_body FROM webhook_event_attempts WHERE id = 21"
    )
    assert "PA1234567" in await _value(sqlite_db, "SELECT description FROM tickets WHERE id = 31")
    assert "4111" in await _value(sqlite_db, "SELECT body FROM ticket_replies WHERE id = 43")
    assert "4111" in await _value(sqlite_db, "SELECT description FROM tickets WHERE id = 32")
    assert "4111" in await _value(sqlite_db, "SELECT ai_summary FROM tickets WHERE id = 32")

    assert sorted(sqlite_db.queued) == [30, 31, 33]


@pytest.mark.anyio("asyncio")
async def test_backfill_runs_once_per_rules_version(sqlite_db, monkeypatch):
    await backfill.redact_existing_transcriptions()
    assert await _value(
        sqlite_db, "SELECT rules_version FROM transcript_redaction_state"
    ) == backfill.REDACTION_RULES_VERSION

    assert await backfill.redact_existing_transcriptions() == {"skipped": True}

    monkeypatch.setattr(backfill, "REDACTION_RULES_VERSION", backfill.REDACTION_RULES_VERSION + 1)
    summary = await backfill.redact_existing_transcriptions()
    assert summary["skipped"] is False
    assert summary["call_recordings"] == 0
    assert await _value(sqlite_db, "SELECT COUNT(*) FROM transcript_redaction_state") == 1


@pytest.mark.anyio("asyncio")
async def test_backfill_does_not_record_completion_when_a_table_fails(sqlite_db):
    await sqlite_db._sqlite_conn.execute("DROP TABLE voice_monitor_contents")
    summary = await backfill.redact_existing_transcriptions()
    assert summary["voice_monitor_contents"] == "failed"
    assert summary["call_recordings"] == 3
    assert await _value(sqlite_db, "SELECT COUNT(*) FROM transcript_redaction_state") == 0


@pytest.mark.anyio("asyncio")
async def test_backfill_skipped_without_database(monkeypatch):
    monkeypatch.setattr(backfill, "db", Database())
    assert await backfill.redact_existing_transcriptions() == {"skipped": True}


def test_migration_adds_redacted_flag_column():
    sql = Path("migrations/624_call_recordings_transcription_redacted.sql").read_text(encoding="utf-8")
    assert sql.startswith("-- phase: expand")
    assert "ADD COLUMN IF NOT EXISTS transcription_redacted TINYINT(1) NOT NULL DEFAULT 0" in sql


def test_migration_creates_state_table():
    sql = Path("migrations/623_transcript_redaction_state.sql").read_text(encoding="utf-8")
    assert sql.startswith("-- phase: expand")
    assert "CREATE TABLE IF NOT EXISTS transcript_redaction_state" in sql
