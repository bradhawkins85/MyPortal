"""Technicians can redact part of a transcript line and teach MyPortal."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import aiosqlite
import pytest
from fastapi import HTTPException

from app.core.database import Database
from app.services import rag_outbox
from app.services import transcript_redaction as redaction
from app.services import transcript_redaction_backfill as backfill
from app.services import transcript_redaction_learning as learning

pytestmark = pytest.mark.anyio("asyncio")

ROOT = Path(__file__).resolve().parents[1]
KEY = b"test-key"

SCHEMA = """
CREATE TABLE call_recordings (
    id INTEGER PRIMARY KEY, transcription TEXT, ai_summary TEXT,
    ai_match_reason TEXT, ai_should_create_ticket_reason TEXT,
    transcription_redacted INTEGER NOT NULL DEFAULT 0,
    linked_ticket_id INTEGER, ai_matched_ticket_id INTEGER,
    call_date TEXT, file_name TEXT, phone_number TEXT
);
CREATE TABLE tickets (
    id INTEGER PRIMARY KEY, module_slug TEXT, description TEXT, ai_summary TEXT, resolution_steps TEXT
);
CREATE TABLE ticket_replies (
    id INTEGER PRIMARY KEY, ticket_id INTEGER, body TEXT, external_reference TEXT
);
CREATE TABLE users (id INTEGER PRIMARY KEY, first_name TEXT, last_name TEXT, email TEXT);
"""

LINE0 = "[00:01] **Caller:** Hi, my wifi password is Blue Fish 77 thanks."
LINE1 = "[00:05] **Callee:** And your customer number? **Caller:** customer number is ZX-88123."
TRANSCRIPT = f"{LINE0}\n{LINE1}\n[00:09] **Callee:** Blue Fish 77, got it."


@pytest.fixture(autouse=True)
def _reset_learned_rules():
    redaction.set_learned_rules([], key=b"")
    yield
    redaction.set_learned_rules([], key=b"")


@pytest.fixture
async def sqlite_db(monkeypatch):
    database = Database()
    database._use_sqlite = True
    conn = await aiosqlite.connect(":memory:")
    conn.row_factory = aiosqlite.Row
    database._sqlite_conn = conn
    await conn.executescript(SCHEMA)
    migration = (ROOT / "migrations/625_transcript_redaction_rules.sql").read_text(encoding="utf-8")
    await conn.executescript(database._adapt_sql_for_sqlite(migration))
    await conn.execute(
        "INSERT INTO call_recordings (id, transcription, ai_summary, linked_ticket_id) VALUES (?, ?, ?, ?)",
        (1, TRANSCRIPT, '{"overview": "Password is Blue Fish 77"}', 31),
    )
    await conn.execute(
        "INSERT INTO call_recordings (id, transcription) VALUES (?, ?)",
        (2, "**Caller:** customer number is QQ-12345 please"),
    )
    await conn.execute(
        "INSERT INTO tickets (id, description, ai_summary) VALUES (?, ?, ?)",
        (31, "<p>Password is Blue Fish 77</p>", None),
    )
    await conn.execute(
        "INSERT INTO ticket_replies (id, ticket_id, body) VALUES (?, ?, ?)",
        (40, 31, "**Full Call Transcription:**\n\n" + TRANSCRIPT),
    )
    await conn.commit()
    monkeypatch.setattr(learning, "db", database)
    monkeypatch.setattr(learning, "_phrase_key", lambda: KEY)
    async def no_apply(user_id=None):
        return None

    monkeypatch.setattr(learning, "start_apply", no_apply)
    queued: list[int] = []

    async def fake_enqueue(source_type, source_id, **kwargs):
        queued.append(source_id)

    monkeypatch.setattr(rag_outbox, "enqueue", fake_enqueue)
    yield SimpleNamespace(db=database, conn=conn, queued=queued)
    await conn.close()


def _span(line: str, text: str) -> dict:
    start = line.index(text)
    return {"start": start, "end": start + len(text), "text": text}


# --- Engine --------------------------------------------------------------


def test_text_shape_describes_letters_digits_and_separators():
    assert redaction.text_shape("AB-1234") == "AA-9999"
    assert redaction.text_shape("hunter2") == "AAAAAA9"
    assert redaction.text_shape("12  34 ") == "99 99"


def test_learned_phrase_context_and_shape_rules_apply_and_are_idempotent():
    redaction.set_learned_rules(
        [
            redaction.LearnedRule("phrase", "[REDACTED PASSWORD]", redaction.phrase_hash("Blue Fish", KEY), 2),
            redaction.LearnedRule("context", "[REDACTED CUSTOMER NUMBER]", keyword="customer number", shape="AA-9999"),
            redaction.LearnedRule("shape", "[REDACTED ID NUMBER]", shape="AAA-99999999"),
        ],
        key=KEY,
    )
    text = (
        "[00:01] **Caller:** password is blue  FISH. customer number is ZX-88123, "
        "ref ABC-12345678 at 10:30 for 2 people"
    )
    redacted = redaction.redact_sensitive_text(text)
    assert redacted == (
        "[00:01] **Caller:** password is [REDACTED PASSWORD]. customer number is [REDACTED CUSTOMER NUMBER], "
        "ref [REDACTED ID NUMBER] at 10:30 for 2 people"
    )
    assert redaction.redact_sensitive_text(redacted) == redacted


def test_learned_rules_never_rewrite_existing_markers():
    redaction.set_learned_rules(
        [redaction.LearnedRule("phrase", "[REDACTED PASSWORD]", redaction.phrase_hash("password", KEY), 1)],
        key=KEY,
    )
    text = "the password: [REDACTED PASSWORD]"
    assert redaction.redact_sensitive_text(text) == "the [REDACTED PASSWORD]: [REDACTED PASSWORD]"
    assert redaction.redact_sensitive_text(redaction.redact_sensitive_text(text)) == (
        "the [REDACTED PASSWORD]: [REDACTED PASSWORD]"
    )


def test_common_shapes_are_not_redacted_everywhere():
    assert not redaction.shape_is_distinctive("9999")
    assert not redaction.shape_is_distinctive("AAAAAAAA")
    assert redaction.shape_is_distinctive("AA-99999999")
    redaction.set_learned_rules([redaction.LearnedRule("shape", "[REDACTED X]", shape="9999")], key=KEY)
    assert redaction.redact_sensitive_text("call me on 1234") == "call me on 1234"


# --- Service ---------------------------------------------------------------


async def test_redact_once_changes_this_call_and_its_ticket_without_learning(sqlite_db):
    result = await learning.redact_selection(
        1, line_index=0, category="password", learn="once", user_id=7, **_span(LINE0, "Blue Fish 77")
    )
    assert result["rule_id"] is None
    row = await sqlite_db.db.fetch_one("SELECT * FROM call_recordings WHERE id = 1")
    assert row["transcription"].split("\n")[0] == (
        "[00:01] **Caller:** Hi, my wifi password is [REDACTED PASSWORD] thanks."
    )
    # Other copies of the exact text in this call are scrubbed too.
    assert "Blue Fish 77" not in row["transcription"]
    assert "Blue Fish 77" not in row["ai_summary"]
    assert row["transcription_redacted"] == 1
    ticket = await sqlite_db.db.fetch_one("SELECT description FROM tickets WHERE id = 31")
    assert ticket["description"] == "<p>Password is [REDACTED PASSWORD]</p>"
    reply = await sqlite_db.db.fetch_one("SELECT body FROM ticket_replies WHERE id = 40")
    assert "Blue Fish 77" not in reply["body"]
    assert sqlite_db.queued == [31]
    assert await sqlite_db.db.fetch_all("SELECT * FROM transcript_redaction_rules") == []
    assert redaction.learned_rule_count() == 0


async def test_learning_a_phrase_stores_only_a_fingerprint(sqlite_db):
    result = await learning.redact_selection(
        1, line_index=0, category="password", learn="phrase", user_id=7, **_span(LINE0, "Blue Fish 77")
    )
    rules = await sqlite_db.db.fetch_all("SELECT * FROM transcript_redaction_rules")
    assert len(rules) == 1 and rules[0]["id"] == result["rule_id"]
    assert rules[0]["kind"] == "phrase" and rules[0]["phrase_tokens"] == 3
    assert "blue" not in str(dict(rules[0])).lower()
    assert redaction.redact_sensitive_text("new call: blue fish 77!") == "new call: [REDACTED PASSWORD]!"

    # Learning the same thing again reuses the rule.
    await sqlite_db.db.execute("UPDATE call_recordings SET transcription = ? WHERE id = 1", (TRANSCRIPT,))
    redaction.set_learned_rules([], key=b"")
    again = await learning.redact_selection(
        1, line_index=0, category="password", learn="phrase", **_span(LINE0, "Blue Fish 77")
    )
    assert again["rule_id"] == result["rule_id"]


async def test_learning_text_after_keywords_redacts_other_calls(sqlite_db):
    await learning.redact_selection(
        1,
        line_index=1,
        category="other",
        label="Customer number!",
        learn="context",
        keyword="Customer number",
        **_span(LINE1, "ZX-88123"),
    )
    row = await sqlite_db.db.fetch_one("SELECT transcription FROM call_recordings WHERE id = 1")
    assert row["transcription"].split("\n")[1].endswith("customer number is [REDACTED CUSTOMER NUMBER].")
    other = await sqlite_db.db.fetch_one("SELECT transcription FROM call_recordings WHERE id = 2")
    # Stored text is updated by the backfill; reads redact straight away.
    assert redaction.redact_sensitive_text(other["transcription"]) == (
        "**Caller:** customer number is [REDACTED CUSTOMER NUMBER] please"
    )
    rules = await learning.list_rules()
    assert rules[0]["description"] == "Text shaped like AA-99999 after “customer number”"


async def test_rejects_stale_or_unsafe_selections(sqlite_db):
    with pytest.raises(learning.RedactionError, match="changed"):
        await learning.redact_selection(1, line_index=0, start=0, end=4, text="nope", category="password")
    with pytest.raises(learning.RedactionError, match="speaker"):
        await learning.redact_selection(1, line_index=0, category="password", **_span(LINE0, "**Caller:** Hi"))
    with pytest.raises(learning.RedactionError, match="too common"):
        await learning.redact_selection(
            1, line_index=0, category="password", learn="shape", **_span(LINE0, "77")
        )
    with pytest.raises(learning.RedactionError, match="four letters"):
        await learning.redact_selection(
            1, line_index=0, category="password", learn="phrase", **_span(LINE0, "77")
        )
    with pytest.raises(learning.RedactionError, match="words that come just before"):
        await learning.redact_selection(
            1, line_index=0, category="password", learn="context", keyword="is", **_span(LINE0, "Blue Fish 77")
        )
    with pytest.raises(LookupError):
        await learning.redact_selection(99, line_index=0, start=0, end=1, text="x", category="password")
    row = await sqlite_db.db.fetch_one("SELECT transcription FROM call_recordings WHERE id = 1")
    assert row["transcription"] == TRANSCRIPT


async def test_deleting_a_rule_stops_it_applying(sqlite_db):
    result = await learning.redact_selection(
        1, line_index=0, category="password", learn="phrase", **_span(LINE0, "Blue Fish 77")
    )
    assert redaction.learned_rule_count() == 1
    assert await learning.delete_rule(result["rule_id"]) is True
    assert redaction.learned_rule_count() == 0
    assert await learning.delete_rule(result["rule_id"]) is False


def test_backfill_uses_learned_rules():
    # The backfill redacts through redact_sensitive_text, so learned rules
    # reach stored copies as well.
    assert backfill.redact_sensitive_text is redaction.redact_sensitive_text


# --- API -------------------------------------------------------------------


async def test_technicians_can_only_redact_recordings_linked_to_a_ticket(monkeypatch):
    from app.api.routes import call_recordings as api
    from app.schemas.call_recordings import TranscriptRedactionRequest

    async def unlinked(recording_id):
        return {"id": recording_id, "linked_ticket_id": None}

    called = False

    async def fake_redact(*args, **kwargs):
        nonlocal called
        called = True
        return {"rule_id": None, "marker": "[REDACTED PASSWORD]", "ticket_id": None}

    monkeypatch.setattr(api.call_recordings_repo, "get_call_recording_by_id", unlinked)
    monkeypatch.setattr(api.transcript_redaction_learning, "redact_selection", fake_redact)
    payload = TranscriptRedactionRequest.model_validate(
        {"lineIndex": 0, "start": 0, "end": 4, "text": "abcd", "category": "password"}
    )
    with pytest.raises(HTTPException) as excinfo:
        await api.redact_transcript_selection(
            1, payload, request=None, _=None, current_user={"id": 5, "is_super_admin": False}
        )
    assert excinfo.value.status_code == 404
    assert called is False


async def test_redaction_errors_are_returned_as_422(monkeypatch):
    from app.api.routes import call_recordings as api
    from app.schemas.call_recordings import TranscriptRedactionRequest

    async def linked(recording_id):
        return {"id": recording_id, "linked_ticket_id": 3}

    async def failing(*args, **kwargs):
        raise learning.RedactionError("This line has changed")

    monkeypatch.setattr(api.call_recordings_repo, "get_call_recording_by_id", linked)
    monkeypatch.setattr(api.transcript_redaction_learning, "redact_selection", failing)
    payload = TranscriptRedactionRequest.model_validate(
        {"lineIndex": 0, "start": 0, "end": 4, "text": "abcd", "category": "id", "learn": "phrase"}
    )
    with pytest.raises(HTTPException) as excinfo:
        await api.redact_transcript_selection(
            1, payload, request=None, _=None, current_user={"id": 5, "is_super_admin": False}
        )
    assert excinfo.value.status_code == 422
    assert excinfo.value.detail == "This line has changed"


def test_redaction_rule_routes_are_declared_before_recording_id_route():
    from app.api.routes import call_recordings as api

    paths = [route.path for route in api.router.routes]
    for path in ("/api/call-recordings/redaction-rules", "/api/call-recordings/redaction-rules/runs/latest"):
        assert paths.index(path) < paths.index("/api/call-recordings/{recording_id}")


# --- Templates -------------------------------------------------------------


def test_redaction_modal_follows_modal_conventions_and_is_on_both_transcript_views():
    partial = (ROOT / "app/templates/partials/transcript_redaction_modal.html").read_text(encoding="utf-8")
    assert '<div\n  class="modal trx-modal"' in partial
    assert 'role="dialog"' in partial and 'aria-modal="true"' in partial and "hidden" in partial
    assert "<dialog" not in partial
    recordings = (ROOT / "app/templates/admin/call_recordings.html").read_text(encoding="utf-8")
    ticket = (ROOT / "app/templates/admin/ticket_detail.html").read_text(encoding="utf-8")
    for page in (recordings, ticket):
        assert 'include "partials/transcript_redaction_modal.html"' in page
        assert "call_transcript_redaction.js" in page
    # The redaction modal must follow the transcript modal so it stacks above it.
    assert recordings.index('id="transcript-modal"') < recordings.index("transcript_redaction_modal.html")
    assert ticket.index('id="call-transcript-modal"') < ticket.index("transcript_redaction_modal.html")
    assert "<dialog" not in recordings and "showModal" not in recordings


# --- Rules added by admins ------------------------------------------------


async def test_admin_rule_preview_shows_matches_without_changing_anything(sqlite_db):
    rule, _definition, marker = learning.rule_from_definition(
        kind="context", category="other", label="Customer number", text="AB-12345", keyword="customer number"
    )
    preview = await learning.preview_rule(rule)
    assert marker == "[REDACTED CUSTOMER NUMBER]"
    assert preview["scanned"] == 2 and preview["recordings"] == 2 and preview["matches"] == 2
    # Newest calls first; each snippet shows what goes and what replaces it.
    assert [result["recording_id"] for result in preview["results"]] == [2, 1]
    snippet = preview["results"][0]["snippets"][0]
    assert snippet == {
        "before": "**Caller:** customer number is ",
        "match": "QQ-12345",
        "after": " please",
        "marker": "[REDACTED CUSTOMER NUMBER]",
    }
    assert await sqlite_db.db.fetch_all("SELECT id FROM transcript_redaction_rules") == []
    row = await sqlite_db.db.fetch_one("SELECT transcription FROM call_recordings WHERE id = 2")
    assert "QQ-12345" in row["transcription"]


async def test_preview_snippets_keep_other_sensitive_text_hidden(sqlite_db):
    await sqlite_db.db.execute(
        "UPDATE call_recordings SET transcription = ? WHERE id = 2",
        ("card 4111 1111 1111 1111 and secret code ORANGE-TREE please",),
    )
    rule, _definition, _marker = learning.rule_from_definition(
        kind="phrase", category="password", label=None, text="orange-tree", keyword=None
    )
    preview = await learning.preview_rule(rule)
    snippet = preview["results"][0]["snippets"][0]
    assert snippet["match"] == "ORANGE-TREE"
    assert "4111" not in snippet["before"] and "[REDACTED CARD NUMBER]" in snippet["before"]


async def test_admin_can_create_turn_off_and_turn_on_rules(sqlite_db):
    rule_id = await learning.create_rule(
        kind="shape", category="id", label=None, text="ABC-12345678", keyword=None, user_id=1
    )
    assert redaction.redact_sensitive_text("ref XYZ-87654321 ok") == "ref [REDACTED ID NUMBER] ok"
    rules = await learning.list_rules()
    assert rules[0]["enabled"] is True and rules[0]["source_recording_id"] is None
    assert rules[0]["description"] == "Anything shaped like AAA-99999999"

    assert await learning.set_rule_enabled(rule_id, False) is True
    assert redaction.redact_sensitive_text("ref XYZ-87654321 ok") == "ref XYZ-87654321 ok"
    assert (await learning.list_rules())[0]["enabled"] is False
    # Previewing a rule that is off still shows what it would remove.
    saved = await learning.get_rule(rule_id)
    assert saved is not None and saved.shape == "AAA-99999999"

    # Adding the same rule again turns it back on rather than duplicating it.
    again = await learning.create_rule(
        kind="shape", category="id", label=None, text="QQQ-11112222", keyword=None, user_id=1
    )
    assert again == rule_id
    assert redaction.redact_sensitive_text("ref XYZ-87654321 ok") == "ref [REDACTED ID NUMBER] ok"
    assert await learning.set_rule_enabled(999, True) is False


async def test_admin_rule_definitions_are_validated(sqlite_db):
    with pytest.raises(learning.RedactionError, match="Enter the exact words"):
        learning.rule_from_definition(kind="phrase", category="password", label=None, text="  ", keyword=None)
    with pytest.raises(learning.RedactionError, match="too common"):
        learning.rule_from_definition(kind="shape", category="id", label=None, text="1234", keyword=None)
    with pytest.raises(learning.RedactionError, match="kind of rule"):
        learning.rule_from_definition(kind="once", category="id", label=None, text="1234", keyword=None)


async def test_applying_rules_records_a_run(sqlite_db, monkeypatch):
    calls: list[bool] = []

    async def fake_backfill(*, force=False, batch_size=200):
        calls.append(force)
        return {"skipped": False, "call_recordings": 2, "tickets": 1, "tickets_reindexed": 1}

    monkeypatch.setattr(backfill, "redact_existing_transcriptions", fake_backfill)
    run = await real_start_apply(user_id=4)
    assert run["status"] == "running" and run["requested_by_user_id"] == 4
    await learning._apply_state.task
    finished = await learning.latest_run()
    assert finished["status"] == "completed"
    assert finished["rows_changed"] == 3
    assert calls == [True]


async def test_failed_tables_mark_the_run_failed(sqlite_db, monkeypatch):
    async def fake_backfill(*, force=False, batch_size=200):
        return {"skipped": False, "call_recordings": 1, "tickets": "failed", "tickets_reindexed": 0}

    monkeypatch.setattr(backfill, "redact_existing_transcriptions", fake_backfill)
    await real_start_apply(user_id=None)
    await learning._apply_state.task
    finished = await learning.latest_run()
    assert finished["status"] == "failed"
    assert "tickets" in finished["error"]


real_start_apply = learning.start_apply


def test_rules_manager_is_on_the_call_recordings_page():
    page = (ROOT / "app/templates/admin/call_recordings.html").read_text(encoding="utf-8")
    modals = (ROOT / "app/templates/admin/_call_redaction_rule_modals.html").read_text(encoding="utf-8")
    assert "data-trx-rule-add" in page and "data-trx-rules-apply" in page
    assert 'include "admin/_call_redaction_rule_modals.html"' in page
    assert "call_redaction_rules.js" in page
    for modal_id in ("trx-rule-modal", "trx-matches-modal"):
        assert f'id="{modal_id}"' in modals
    assert modals.count('role="dialog"') == 2 and modals.count('aria-modal="true"') == 2
    assert "data-trx-rule-preview" in modals and "<dialog" not in modals
