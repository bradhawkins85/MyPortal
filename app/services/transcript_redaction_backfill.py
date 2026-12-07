"""Apply sensitive-data redaction to call transcriptions already stored.

New transcriptions are redacted as they are saved. This one-off pass brings
existing data into line: the transcript itself and every place its text was
copied (AI summaries and reasons, voice monitor content, transcription
webhook logs, and ticket notes and descriptions created from calls).

It runs in the background at startup, once per ``REDACTION_RULES_VERSION``;
bump that constant when the redaction rules change so stored data is
re-checked. Rows are read in small batches by key and only rows whose text
actually changes are written, so the pass is idempotent and safe to repeat.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from app.core.database import db
from app.core.logging import log_error, log_info
from app.services.transcript_redaction import contains_redactions, redact_sensitive_text

REDACTION_RULES_VERSION = 3
STATE_NAME = "call_transcriptions"
BATCH_SIZE = 200


@dataclass(frozen=True)
class _Target:
    """A table holding transcript text. All SQL fragments are fixed literals."""

    label: str
    select_sql: str
    update_sql: str
    columns: tuple[str, ...]
    key: str
    filters: tuple[Any, ...] = ()
    rag_ticket_column: str | None = None
    # Column flagging that the first text column holds redaction markers.
    redacted_flag_column: str | None = None


_TARGETS: tuple[_Target, ...] = (
    _Target(
        label="call_recordings",
        select_sql=(
            "SELECT id, transcription, ai_summary, ai_match_reason, ai_should_create_ticket_reason, "
            "transcription_redacted FROM call_recordings WHERE id > ? ORDER BY id LIMIT ?"
        ),
        update_sql=(
            "UPDATE call_recordings SET transcription = ?, ai_summary = ?, "
            "ai_match_reason = ?, ai_should_create_ticket_reason = ?, transcription_redacted = ? "
            "WHERE id = ?"
        ),
        columns=("transcription", "ai_summary", "ai_match_reason", "ai_should_create_ticket_reason"),
        key="id",
        redacted_flag_column="transcription_redacted",
    ),
    _Target(
        label="voice_monitor_contents",
        select_sql=(
            "SELECT attempt_id, transcript_text FROM voice_monitor_contents "
            "WHERE attempt_id > ? AND transcript_text IS NOT NULL ORDER BY attempt_id LIMIT ?"
        ),
        update_sql="UPDATE voice_monitor_contents SET transcript_text = ? WHERE attempt_id = ?",
        columns=("transcript_text",),
        key="attempt_id",
    ),
    _Target(
        label="webhook_events",
        select_sql=(
            "SELECT id, response_body, last_error FROM webhook_events "
            "WHERE id > ? AND (name LIKE ? OR name = ?) ORDER BY id LIMIT ?"
        ),
        update_sql="UPDATE webhook_events SET response_body = ?, last_error = ? WHERE id = ?",
        columns=("response_body", "last_error"),
        key="id",
        filters=("%transcription%", "module.whisperx.transcribe"),
    ),
    _Target(
        label="webhook_event_attempts",
        select_sql=(
            "SELECT a.id, a.response_body, a.error_message FROM webhook_event_attempts a "
            "JOIN webhook_events e ON e.id = a.event_id "
            "WHERE a.id > ? AND (e.name LIKE ? OR e.name = ?) ORDER BY a.id LIMIT ?"
        ),
        update_sql="UPDATE webhook_event_attempts SET response_body = ?, error_message = ? WHERE id = ?",
        columns=("response_body", "error_message"),
        key="id",
        filters=("%transcription%", "module.whisperx.transcribe"),
    ),
    _Target(
        label="ticket_replies",
        select_sql=(
            "SELECT id, ticket_id, body FROM ticket_replies WHERE id > ? AND "
            "(body LIKE ? OR body LIKE ? OR body LIKE ? OR external_reference LIKE ?) ORDER BY id LIMIT ?"
        ),
        update_sql="UPDATE ticket_replies SET body = ? WHERE id = ?",
        columns=("body",),
        key="id",
        filters=(
            "%**Full Call Transcription:**%",
            "%**Transcription of %",
            # Voicemail tickets copy their description, transcript included, into the first reply.
            "%<p><strong>Transcript</strong></p>%",
            "call-recording:%",
        ),
        rag_ticket_column="ticket_id",
    ),
    _Target(
        label="tickets",
        select_sql=(
            "SELECT id, description, ai_summary, resolution_steps FROM tickets "
            "WHERE id > ? AND module_slug = ? ORDER BY id LIMIT ?"
        ),
        update_sql="UPDATE tickets SET description = ?, ai_summary = ?, resolution_steps = ? WHERE id = ?",
        columns=("description", "ai_summary", "resolution_steps"),
        key="id",
        filters=("call-recordings",),
        rag_ticket_column="id",
    ),
    # Tickets a call was filed into keep their own description, but their AI
    # summary and resolution steps may have been written from the transcript.
    _Target(
        label="linked_tickets",
        select_sql=(
            "SELECT id, ai_summary, resolution_steps FROM tickets WHERE id > ? AND ("
            "id IN (SELECT linked_ticket_id FROM call_recordings WHERE linked_ticket_id IS NOT NULL) "
            "OR id IN (SELECT ai_matched_ticket_id FROM call_recordings WHERE ai_matched_ticket_id IS NOT NULL)"
            ") ORDER BY id LIMIT ?"
        ),
        update_sql="UPDATE tickets SET ai_summary = ?, resolution_steps = ? WHERE id = ?",
        columns=("ai_summary", "resolution_steps"),
        key="id",
        rag_ticket_column="id",
    ),
)


async def _redact_target(target: _Target, *, batch_size: int) -> tuple[int, set[int]]:
    """Redact one table; return rows changed and ticket ids needing reindex."""
    changed = 0
    tickets: set[int] = set()
    last_key: Any = 0
    while True:
        rows = await db.fetch_all(target.select_sql, (last_key, *target.filters, batch_size))
        if not rows:
            break
        for row in rows:
            last_key = row[target.key]
            original = [row.get(column) for column in target.columns]
            redacted = [
                redact_sensitive_text(value) if isinstance(value, str) else value
                for value in original
            ]
            flag: tuple[int, ...] = ()
            flag_changed = False
            if target.redacted_flag_column:
                flag = (1 if contains_redactions(redacted[0]) else 0,)
                flag_changed = flag[0] != int(row.get(target.redacted_flag_column) or 0)
            if redacted == original and not flag_changed:
                continue
            await db.execute(target.update_sql, (*redacted, *flag, last_key))
            changed += 1
            if target.rag_ticket_column and row.get(target.rag_ticket_column) is not None:
                tickets.add(int(row[target.rag_ticket_column]))
        if len(rows) < batch_size:
            break
        await asyncio.sleep(0)
    return changed, tickets


async def _applied_version() -> int:
    row = await db.fetch_one(
        "SELECT rules_version FROM transcript_redaction_state WHERE name = ?",
        (STATE_NAME,),
    )
    return int(row["rules_version"]) if row and row.get("rules_version") is not None else 0


async def _record_version() -> None:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    await db.execute("DELETE FROM transcript_redaction_state WHERE name = ?", (STATE_NAME,))
    await db.execute(
        "INSERT INTO transcript_redaction_state (name, rules_version, completed_at) VALUES (?, ?, ?)",
        (STATE_NAME, REDACTION_RULES_VERSION, now),
    )


async def redact_existing_transcriptions(
    *, force: bool = False, batch_size: int = BATCH_SIZE
) -> dict[str, Any]:
    """Redact sensitive identifiers in stored transcripts and their copies."""
    if not db.is_connected():
        return {"skipped": True}
    if not force and await _applied_version() >= REDACTION_RULES_VERSION:
        return {"skipped": True}

    summary: dict[str, Any] = {"skipped": False}
    tickets_to_reindex: set[int] = set()
    failed = False
    for target in _TARGETS:
        try:
            changed, tickets = await _redact_target(target, batch_size=batch_size)
        except Exception as exc:  # A missing optional table must not block the rest.
            failed = True
            log_error(
                "Transcript redaction backfill failed for table",
                table=target.label,
                error=type(exc).__name__,
            )
            summary[target.label] = "failed"
            continue
        summary[target.label] = changed
        tickets_to_reindex.update(tickets)

    if tickets_to_reindex:
        from app.services import rag_outbox

        for ticket_id in sorted(tickets_to_reindex):
            try:
                await rag_outbox.enqueue("tickets", ticket_id, priority=rag_outbox.BACKFILL_PRIORITY)
            except Exception as exc:
                log_error("Unable to queue redacted ticket for reindex", error=type(exc).__name__)

    if not failed:
        await _record_version()
    summary["tickets_reindexed"] = len(tickets_to_reindex)
    log_info("Transcript redaction backfill complete", **summary)
    return summary
