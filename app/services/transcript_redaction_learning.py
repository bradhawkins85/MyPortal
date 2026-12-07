"""Technician-taught redaction for call transcriptions.

A technician redacts part of one transcript line and, optionally, teaches
MyPortal to redact similar text in future:

* ``phrase``: the exact words anywhere (stored as a keyed fingerprint only);
* ``context``: text shaped like the selection after a keyword such as
  "customer number";
* ``shape``: anything with the same distinctive shape (letters/digits).

Learned rules are kept in ``transcript_redaction_rules`` and installed in the
in-memory snapshot that :func:`app.services.transcript_redaction.redact_sensitive_text`
uses, so they apply on save, on read and in the stored-data backfill.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from app.core.config import get_settings
from app.core.database import db
from app.core.logging import log_error, log_info
from app.services import transcript_redaction as redaction
from app.services.transcript_redaction import (
    BANK_ACCOUNT,
    CARD,
    MARKER_PATTERN,
    LearnedRule,
    contains_redactions,
    normalise_phrase,
    redact_sensitive_text,
    shape_is_distinctive,
    text_shape,
)

LEARN_MODES = ("once", "phrase", "context", "shape")
REFRESH_SECONDS = 60
MAX_SELECTION = 200
MAX_PHRASE_WORDS = 12
MAX_KEYWORD_WORDS = 6
MAX_SHAPE = 64


@dataclass(frozen=True)
class Category:
    slug: str
    label: str
    marker: str


CATEGORIES: dict[str, Category] = {
    category.slug: category
    for category in (
        Category("card", "Card number", CARD),
        Category("bank", "Bank account", BANK_ACCOUNT),
        Category("id", "ID number", "[REDACTED ID NUMBER]"),
        Category("password", "Password or PIN", "[REDACTED PASSWORD]"),
        Category("personal", "Personal details", "[REDACTED PERSONAL DETAILS]"),
        Category("other", "Something else", "[REDACTED INFORMATION]"),
    )
}

_LABEL_CLEAN = re.compile(r"[^A-Za-z ]+")
_SPEAKER = re.compile(r"\*\*(?:Caller|Callee):\*\*", re.IGNORECASE)


class RedactionError(ValueError):
    """A redaction request that cannot be applied; the message is user-facing."""


def _phrase_key() -> bytes:
    secret = (get_settings().secret_key or "").encode("utf-8")
    return hmac.new(secret, b"myportal:transcript-redaction-phrases", hashlib.sha256).digest()


def marker_for(category: str, label: str | None = None) -> str:
    """Marker text for *category*; "other" uses the technician's label."""
    if category not in CATEGORIES:
        raise RedactionError("Choose what kind of information this is.")
    if category == "other":
        cleaned = " ".join(_LABEL_CLEAN.sub(" ", label or "").split()).upper()[:40].strip()
        if cleaned:
            return f"[REDACTED {cleaned}]"
    return CATEGORIES[category].marker


def describe_rule(rule: dict[str, Any]) -> str:
    """Plain-English summary of what a learned rule redacts."""
    kind = rule.get("kind")
    if kind == "phrase":
        words = int(rule.get("phrase_tokens") or 0)
        return f"An exact {words}-word phrase" if words > 1 else "An exact word"
    if kind == "context":
        return f"Text shaped like {rule.get('shape')} after “{rule.get('keyword')}”"
    if kind == "shape":
        return f"Anything shaped like {rule.get('shape')}"
    return "Unknown rule"


def _to_learned(row: dict[str, Any]) -> LearnedRule:
    return LearnedRule(
        kind=str(row.get("kind") or ""),
        marker=str(row.get("marker") or "[REDACTED INFORMATION]"),
        phrase_hash=row.get("phrase_hash"),
        phrase_tokens=int(row["phrase_tokens"]) if row.get("phrase_tokens") is not None else None,
        keyword=row.get("keyword"),
        shape=row.get("shape"),
    )


async def load_rules() -> int:
    """Refresh the in-memory snapshot from the database; return the rule count."""
    if not db.is_connected():
        return 0
    rows = await db.fetch_all(
        "SELECT id, kind, marker, phrase_hash, phrase_tokens, keyword, shape "
        "FROM transcript_redaction_rules WHERE enabled = 1 ORDER BY id"
    )
    redaction.set_learned_rules([_to_learned(dict(row)) for row in rows or []], key=_phrase_key())
    return len(rows or [])


async def refresh_loop(interval: float = REFRESH_SECONDS) -> None:
    """Keep every worker's snapshot current with rules taught elsewhere."""
    while True:
        try:
            await load_rules()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # A missing table before migrations must not crash the loop.
            log_error("Unable to load learned transcript redaction rules", error=type(exc).__name__)
        await asyncio.sleep(interval)


async def list_rules() -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        "SELECT r.id, r.kind, r.category, r.label, r.marker, r.phrase_tokens, r.keyword, r.shape, "
        "r.source_recording_id, r.created_by_user_id, r.enabled, r.created_at, u.first_name, u.last_name, u.email "
        "FROM transcript_redaction_rules r LEFT JOIN users u ON u.id = r.created_by_user_id "
        "ORDER BY r.id DESC"
    )
    rules: list[dict[str, Any]] = []
    for row in rows or []:
        item = dict(row)
        name = " ".join(part for part in (item.pop("first_name", None), item.pop("last_name", None)) if part)
        email = item.pop("email", None)
        item["created_by_name"] = name or email or None
        item["enabled"] = bool(item.get("enabled"))
        item["description"] = describe_rule(item)
        rules.append(item)
    return rules


async def get_rule(rule_id: int) -> LearnedRule | None:
    row = await db.fetch_one(
        "SELECT id, kind, marker, phrase_hash, phrase_tokens, keyword, shape FROM transcript_redaction_rules WHERE id = ?",
        (rule_id,),
    )
    return _to_learned(dict(row)) if row else None


async def set_rule_enabled(rule_id: int, enabled: bool) -> bool:
    row = await db.fetch_one("SELECT id FROM transcript_redaction_rules WHERE id = ?", (rule_id,))
    if not row:
        return False
    await db.execute("UPDATE transcript_redaction_rules SET enabled = ? WHERE id = ?", (1 if enabled else 0, rule_id))
    await load_rules()
    return True


async def delete_rule(rule_id: int) -> bool:
    row = await db.fetch_one("SELECT id FROM transcript_redaction_rules WHERE id = ?", (rule_id,))
    if not row:
        return False
    await db.execute("DELETE FROM transcript_redaction_rules WHERE id = ?", (rule_id,))
    await load_rules()
    return True


def _validate_selection(line: str, start: int, end: int, text: str) -> None:
    if not text or not text.strip():
        raise RedactionError("Select the words to redact.")
    if len(text) > MAX_SELECTION:
        raise RedactionError(f"Select at most {MAX_SELECTION} characters at a time.")
    if start < 0 or end > len(line) or start >= end or line[start:end] != text:
        raise RedactionError("This line has changed since it was opened. Reload the transcript and try again.")
    if _SPEAKER.search(text) or any(
        start < match.end() and match.start() < end for match in MARKER_PATTERN.finditer(line)
    ):
        raise RedactionError("The selection includes a speaker name or text that is already redacted.")


def _build_rule(learn: str, text: str, keyword: str | None) -> dict[str, Any] | None:
    """Validate and describe the rule to learn, or ``None`` for this call only."""
    if learn == "once":
        return None
    if learn == "phrase":
        phrase = normalise_phrase(text)
        words = phrase.split()
        if sum(char.isalnum() for char in phrase) < 4:
            raise RedactionError("Exact text needs at least four letters or digits, or it would hide ordinary words.")
        if len(words) > MAX_PHRASE_WORDS:
            raise RedactionError(f"Exact text can be at most {MAX_PHRASE_WORDS} words.")
        return {"kind": "phrase", "phrase_hash": redaction.phrase_hash(phrase, _phrase_key()), "phrase_tokens": len(words)}
    shape = text_shape(text)
    if len(shape) > MAX_SHAPE:
        raise RedactionError("This is too long to learn its shape. Use exact words instead.")
    if learn == "context":
        cleaned = normalise_phrase(keyword or "")
        if sum(char.isalpha() for char in cleaned) < 3 or len(cleaned.split()) > MAX_KEYWORD_WORDS or len(cleaned) > 120:
            raise RedactionError("Enter the words that come just before this information, such as “customer number”.")
        if sum(char in "9A" for char in shape) < 2:
            raise RedactionError("The example needs at least two letters or digits to learn its shape.")
        return {"kind": "context", "keyword": cleaned, "shape": shape}
    if learn == "shape":
        if not shape_is_distinctive(shape):
            raise RedactionError(
                "This shape is too common to hide everywhere. It needs at least four digits and eight letters or digits; "
                "choose “Similar text after these words” instead."
            )
        return {"kind": "shape", "shape": shape}
    raise RedactionError("Choose how MyPortal should learn from this.")


async def _save_rule(
    rule: dict[str, Any],
    *,
    category: str,
    label: str,
    marker: str,
    recording_id: int | None,
    user_id: int | None,
) -> int:
    existing = await db.fetch_one(
        "SELECT id FROM transcript_redaction_rules WHERE kind = ? AND marker = ? "
        "AND COALESCE(phrase_hash, '') = ? AND COALESCE(keyword, '') = ? AND COALESCE(shape, '') = ?",
        (rule["kind"], marker, rule.get("phrase_hash") or "", rule.get("keyword") or "", rule.get("shape") or ""),
    )
    if existing:
        # Teaching a rule again turns it back on.
        await db.execute("UPDATE transcript_redaction_rules SET enabled = 1 WHERE id = ?", (existing["id"],))
        return int(existing["id"])
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    rule_id = await db.execute_returning_lastrowid(
        "INSERT INTO transcript_redaction_rules (kind, category, label, marker, phrase_hash, phrase_tokens, "
        "keyword, shape, source_recording_id, created_by_user_id, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            rule["kind"],
            category,
            label,
            marker,
            rule.get("phrase_hash"),
            rule.get("phrase_tokens"),
            rule.get("keyword"),
            rule.get("shape"),
            recording_id,
            user_id,
            now,
        ),
    )
    return int(rule_id)


def _scrub(value: Any, text: str, marker: str) -> Any:
    """Replace *text* (plain, JSON-escaped or HTML-escaped) in a stored copy."""
    if not isinstance(value, str) or not value:
        return value
    for form in dict.fromkeys((text, json.dumps(text)[1:-1], html.escape(text, quote=False), html.escape(text))):
        if form:
            # Whole words only, so "77" never clips "1977".
            value = re.sub(rf"(?<![^\W_]){re.escape(form)}(?![^\W_])", lambda _m: marker, value)
    return redact_sensitive_text(value)


async def _scrub_linked_ticket(ticket_id: int, text: str, marker: str) -> None:
    ticket = await db.fetch_one(
        "SELECT id, description, ai_summary, resolution_steps FROM tickets WHERE id = ?", (ticket_id,)
    )
    changed = False
    if ticket:
        original = [ticket.get("description"), ticket.get("ai_summary"), ticket.get("resolution_steps")]
        scrubbed = [_scrub(value, text, marker) for value in original]
        if scrubbed != original:
            await db.execute(
                "UPDATE tickets SET description = ?, ai_summary = ?, resolution_steps = ? WHERE id = ?",
                (*scrubbed, ticket_id),
            )
            changed = True
    replies = await db.fetch_all("SELECT id, body FROM ticket_replies WHERE ticket_id = ?", (ticket_id,))
    for reply in replies or []:
        body = reply.get("body")
        scrubbed_body = _scrub(body, text, marker)
        if scrubbed_body != body:
            await db.execute("UPDATE ticket_replies SET body = ? WHERE id = ?", (scrubbed_body, reply["id"]))
            changed = True
    if changed:
        from app.services import rag_outbox

        try:
            await rag_outbox.enqueue("tickets", ticket_id)
        except Exception as exc:
            log_error("Unable to queue redacted ticket for reindex", error=type(exc).__name__)


async def redact_selection(
    recording_id: int,
    *,
    line_index: int,
    start: int,
    end: int,
    text: str,
    category: str,
    label: str | None = None,
    learn: str = "once",
    keyword: str | None = None,
    user_id: int | None = None,
) -> dict[str, Any]:
    """Redact the selected text of one transcript line and optionally learn from it.

    Returns ``{"rule_id": int | None, "marker": str, "ticket_id": int | None}``.
    Raises :class:`LookupError` for an unknown recording and
    :class:`RedactionError` for a request that cannot be applied.
    """
    if learn not in LEARN_MODES:
        raise RedactionError("Choose how MyPortal should learn from this.")
    marker = marker_for(category, label)
    row = await db.fetch_one(
        "SELECT id, transcription, ai_summary, ai_match_reason, ai_should_create_ticket_reason, linked_ticket_id "
        "FROM call_recordings WHERE id = ?",
        (recording_id,),
    )
    if not row:
        raise LookupError("Call recording not found")
    # The technician sees the transcript as redacted on read, so offsets are
    # measured against that text.
    lines = (redact_sensitive_text(row.get("transcription") or "") or "").split("\n")
    if not 0 <= line_index < len(lines):
        raise RedactionError("This line is no longer in the transcript. Reload the transcript and try again.")
    line = lines[line_index]
    _validate_selection(line, start, end, text)
    rule = _build_rule(learn, text, keyword)

    rule_id: int | None = None
    if rule is not None:
        category_label = CATEGORIES[category].label if category != "other" else (marker[10:-1].title() or "Other")
        rule_id = await _save_rule(
            rule,
            category=category,
            label=category_label[:60],
            marker=marker,
            recording_id=recording_id,
            user_id=user_id,
        )
        await load_rules()

    lines[line_index] = line[:start] + marker + line[end:]
    transcription = _scrub("\n".join(lines), text, marker) or ""
    await db.execute(
        "UPDATE call_recordings SET transcription = ?, transcription_redacted = ?, ai_summary = ?, "
        "ai_match_reason = ?, ai_should_create_ticket_reason = ? WHERE id = ?",
        (
            transcription,
            1 if contains_redactions(transcription) else 0,
            _scrub(row.get("ai_summary"), text, marker),
            _scrub(row.get("ai_match_reason"), text, marker),
            _scrub(row.get("ai_should_create_ticket_reason"), text, marker),
            recording_id,
        ),
    )

    ticket_id = row.get("linked_ticket_id")
    if ticket_id:
        try:
            await _scrub_linked_ticket(int(ticket_id), text, marker)
        except Exception as exc:  # The transcript itself is already safe.
            log_error("Unable to redact linked ticket copy of transcript", error=type(exc).__name__)

    if rule_id is not None:
        await start_apply(user_id)
    log_info("Transcript selection redacted", recording_id=recording_id, learn=learn, rule_id=rule_id)
    return {"rule_id": rule_id, "marker": marker, "ticket_id": int(ticket_id) if ticket_id else None}


# --- Rules added by admins -------------------------------------------------

RULE_KINDS = ("phrase", "context", "shape")
PREVIEW_BATCH = 200
PREVIEW_MAX_RECORDINGS = 50
PREVIEW_MAX_SNIPPETS = 3
SNIPPET_CONTEXT = 60


def _category_label(category: str, marker: str) -> str:
    if category == "other":
        return (marker[len("[REDACTED ") : -1].title() or "Other")[:60]
    return CATEGORIES[category].label


def rule_from_definition(
    *, kind: str, category: str, label: str | None, text: str, keyword: str | None
) -> tuple[LearnedRule, dict[str, Any], str]:
    """Validate an admin's rule definition; return it ready to match and save."""
    if kind not in RULE_KINDS:
        raise RedactionError("Choose what kind of rule this is.")
    if not text or not text.strip():
        raise RedactionError(
            "Enter the exact words to hide." if kind == "phrase" else "Enter an example of the information to hide."
        )
    if len(text) > MAX_SELECTION:
        raise RedactionError(f"Enter at most {MAX_SELECTION} characters.")
    marker = marker_for(category, label)
    definition = _build_rule(kind, text, keyword)
    assert definition is not None
    rule = LearnedRule(
        kind=definition["kind"],
        marker=marker,
        phrase_hash=definition.get("phrase_hash"),
        phrase_tokens=definition.get("phrase_tokens"),
        keyword=definition.get("keyword"),
        shape=definition.get("shape"),
    )
    return rule, definition, marker


async def create_rule(
    *,
    kind: str,
    category: str,
    label: str | None,
    text: str,
    keyword: str | None,
    user_id: int | None,
) -> int:
    """Save an admin's rule; it applies on read straight away."""
    _rule, definition, marker = rule_from_definition(
        kind=kind, category=category, label=label, text=text, keyword=keyword
    )
    rule_id = await _save_rule(
        definition,
        category=category,
        label=_category_label(category, marker),
        marker=marker,
        recording_id=None,
        user_id=user_id,
    )
    await load_rules()
    log_info("Transcript redaction rule added", rule_id=rule_id, kind=kind)
    return rule_id


def _snippet(text: str, start: int, end: int, marker: str) -> dict[str, str]:
    """Context around one match. Other sensitive text nearby stays hidden."""
    before = text[max(0, start - SNIPPET_CONTEXT) : start]
    after = text[end : end + SNIPPET_CONTEXT]
    if start > SNIPPET_CONTEXT and " " in before:
        before = "…" + before[before.index(" ") + 1 :]
    if end + SNIPPET_CONTEXT < len(text) and " " in after:
        after = after[: after.rindex(" ")] + "…"
    return {
        "before": (redact_sensitive_text(before) or "").replace("\n", " "),
        "match": text[start:end],
        "after": (redact_sensitive_text(after) or "").replace("\n", " "),
        "marker": marker,
    }


async def preview_rule(rule: LearnedRule) -> dict[str, Any]:
    """What *rule* would remove from stored transcripts, newest calls first.

    Nothing is changed. Counts cover every transcript; examples are limited to
    the newest matching calls.
    """
    key = _phrase_key()
    scanned = recordings = matches = 0
    results: list[dict[str, Any]] = []
    last_id = 2**31 - 1
    while True:
        rows = await db.fetch_all(
            "SELECT id, transcription, call_date, file_name, phone_number, linked_ticket_id FROM call_recordings "
            "WHERE id < ? AND transcription IS NOT NULL ORDER BY id DESC LIMIT ?",
            (last_id, PREVIEW_BATCH),
        )
        for row in rows or []:
            last_id = int(row["id"])
            scanned += 1
            text = row.get("transcription") or ""
            spans = redaction.find_rule_matches(text, rule, key=key)
            if not spans:
                continue
            recordings += 1
            matches += len(spans)
            if len(results) < PREVIEW_MAX_RECORDINGS:
                call_date = row.get("call_date")
                results.append(
                    {
                        "recording_id": last_id,
                        "call_date": call_date.isoformat() if hasattr(call_date, "isoformat") else call_date,
                        "file_name": row.get("file_name"),
                        "phone_number": row.get("phone_number"),
                        "linked_ticket_id": row.get("linked_ticket_id"),
                        "match_count": len(spans),
                        "snippets": [_snippet(text, *span) for span in spans[:PREVIEW_MAX_SNIPPETS]],
                    }
                )
        if not rows or len(rows) < PREVIEW_BATCH:
            break
        await asyncio.sleep(0)
    return {
        "marker": rule.marker,
        "scanned": scanned,
        "recordings": recordings,
        "matches": matches,
        "results": results,
        "truncated": recordings > len(results),
    }


# --- Applying rules to past transcripts ----------------------------------

RUN_STALE_AFTER_SECONDS = 2 * 60 * 60

@dataclass
class _ApplyState:
    """This worker's background pass applying rules to stored transcripts."""

    task: asyncio.Task[None] | None = None
    again: bool = False


_apply_state = _ApplyState()


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def _run_backfill(run_id: int | None) -> None:
    from app.services import transcript_redaction_backfill

    changed = 0
    failed: list[str] = []
    while True:
        _apply_state.again = False
        try:
            summary = await transcript_redaction_backfill.redact_existing_transcriptions(force=True)
            changed += sum(value for key, value in summary.items() if isinstance(value, int) and key != "tickets_reindexed")
            failed.extend(key for key, value in summary.items() if value == "failed")
        except Exception as exc:
            log_error("Learned redaction backfill failed", error=type(exc).__name__)
            failed.append(type(exc).__name__)
        if not _apply_state.again:
            break
    if run_id is None:
        return
    error = ("Some tables could not be updated: " + ", ".join(sorted(set(failed))))[:255] if failed else None
    try:
        await db.execute(
            "UPDATE transcript_redaction_runs SET status = ?, finished_at = ?, rows_changed = ?, error = ? WHERE id = ?",
            ("failed" if failed else "completed", _now(), changed, error, run_id),
        )
    except Exception as exc:
        log_error("Unable to record transcript redaction run", error=type(exc).__name__)


async def start_apply(user_id: int | None = None) -> dict[str, Any] | None:
    """Apply every active rule to stored transcripts and their copies.

    Runs in the background; the latest run's progress is in
    :func:`latest_run`. A request while this worker is already applying rules
    joins that run, which then makes one more pass.
    """
    if _apply_state.task is not None and not _apply_state.task.done():
        _apply_state.again = True
        return await latest_run()
    run_id: int | None = None
    try:
        run_id = int(
            await db.execute_returning_lastrowid(
                "INSERT INTO transcript_redaction_runs (status, requested_by_user_id, started_at) VALUES (?, ?, ?)",
                ("running", user_id, _now()),
            )
        )
    except Exception as exc:  # Still apply the rules if the run cannot be recorded.
        log_error("Unable to record transcript redaction run", error=type(exc).__name__)
    _apply_state.task = asyncio.create_task(_run_backfill(run_id), name="learned-transcript-redaction-backfill")
    return await latest_run()


async def latest_run() -> dict[str, Any] | None:
    row = await db.fetch_one(
        "SELECT id, status, requested_by_user_id, started_at, finished_at, rows_changed, error "
        "FROM transcript_redaction_runs ORDER BY id DESC LIMIT 1"
    )
    if not row:
        return None
    run = dict(row)
    started = run.get("started_at")
    if (
        run.get("status") == "running"
        and isinstance(started, datetime)
        and (_now() - started.replace(tzinfo=None)).total_seconds() > RUN_STALE_AFTER_SECONDS
    ):
        run["status"] = "interrupted"
    return run
