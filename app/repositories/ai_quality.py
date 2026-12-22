from __future__ import annotations

import hashlib
import json
import uuid
from importlib import import_module
from datetime import datetime, timedelta, timezone
from typing import Any

from app.core.database import db

PIPELINE_VERSION = "agent-rag-v1"
OUTPUT_PIPELINE_VERSION = "output-v1"
REASONS = {"incorrect", "uncited", "irrelevant", "unrelated", "incomplete", "unsafe", "other"}
_MAX_REDACTION_INPUT_CHARS = 5000
_LOCAL_EMAIL_CHARS = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._+-")
_DOMAIN_EMAIL_CHARS = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-")
_EMAIL_TOKEN_CHARS = _LOCAL_EMAIL_CHARS | {"@"}


def _is_word_char(char: str) -> bool:
    return char.isalnum() or char == "_"


def _is_email_token(token: str) -> bool:
    if token.count("@") != 1:
        return False
    local, domain = token.split("@", 1)
    if not local or not domain:
        return False
    if any(char not in _LOCAL_EMAIL_CHARS for char in local):
        return False
    if any(char not in _DOMAIN_EMAIL_CHARS for char in domain):
        return False
    label, separator, tld = domain.rpartition(".")
    if not separator or not label:
        return False
    return len(tld) >= 2 and tld.isalpha()


def _redact_emails(value: str) -> str:
    parts: list[str] = []
    i = 0
    length = len(value)
    while i < length:
        char = value[i]
        if char not in _EMAIL_TOKEN_CHARS:
            parts.append(char)
            i += 1
            continue
        start = i
        while i < length and value[i] in _EMAIL_TOKEN_CHARS:
            i += 1
        token = value[start:i]
        core = token.rstrip(".")
        trailing = token[len(core):]
        if core and _is_email_token(core):
            parts.append("[email]")
            parts.append(trailing)
        else:
            parts.append(token)
    return "".join(parts)


def _redact_number_sequences(value: str) -> str:
    parts: list[str] = []
    i = 0
    length = len(value)
    while i < length:
        char = value[i]
        prev = value[i - 1] if i > 0 else ""
        if not char.isdigit() or (prev and _is_word_char(prev)):
            parts.append(char)
            i += 1
            continue
        j = i
        digit_count = 0
        last_was_separator = False
        while j < length:
            current = value[j]
            if current.isdigit():
                digit_count += 1
                last_was_separator = False
                j += 1
                continue
            if current in " -" and not last_was_separator:
                last_was_separator = True
                j += 1
                continue
            break
        if last_was_separator:
            j -= 1
        next_char = value[j] if j < length else ""
        if digit_count >= 8 and (not next_char or not _is_word_char(next_char)):
            parts.append("[number]")
            i = j
            continue
        parts.append(char)
        i += 1
    return "".join(parts)


def redact_query(value: str) -> str:
    value = value[:_MAX_REDACTION_INPUT_CHARS]
    value = _redact_emails(value)
    value = _redact_number_sequences(value)
    return value[:500]


def evidence_ids(evidence: dict[str, list[dict[str, Any]]]) -> tuple[list[str], list[str]]:
    identifiers: list[str] = []
    source_types: list[str] = []
    for source_type, items in evidence.items():
        if items:
            source_types.append(source_type)
        for item in items or []:
            source_id = item.get("source_id")
            if source_id is not None:
                identifiers.append(f"{source_type}:{source_id}")
    return identifiers, source_types


async def record_response(*, user_id: int, company_id: int | None, feature: str,
                          query: str, evidence: dict[str, list[dict[str, Any]]],
                          model: str | None, latency_ms: int,
                          confidence_band: str | None, outcome: str) -> int:
    """Record one AI search answer; every answer is its own rateable output."""
    identifiers, source_types = evidence_ids(evidence)
    provider = model.split(":", 1)[0] if model and ":" in model else None
    return await db.execute_returning_lastrowid(
        """INSERT INTO ai_outputs
        (user_id, company_id, feature, output_hash, query_hash, query_redacted,
         evidence_identifiers, source_types, primary_source_type, provider, model, pipeline_version,
         latency_ms, confidence_band, outcome)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (user_id, company_id, feature, hashlib.sha256(uuid.uuid4().bytes).hexdigest(),
         hashlib.sha256(query.encode()).hexdigest(), redact_query(query), json.dumps(identifiers),
         json.dumps(source_types), source_types[0] if source_types else None, provider, model,
         PIPELINE_VERSION, max(0, latency_ms), confidence_band, outcome),
    )


def _identity_part(value: Any) -> str:
    return "" if value is None else str(value).strip()


_FIND_OUTPUT_SQL = """SELECT id FROM ai_outputs
    WHERE feature = ? AND subject_type = ? AND subject_id = ? AND target_type = ? AND target_id = ?
      AND output_hash = ?"""


async def record_output(*, feature: str, user_id: int | None, company_id: int | None,
                        subject_type: str | None = None, subject_id: str | int | None = None,
                        target_type: str | None = None, target_id: str | int | None = None,
                        output_text: str | None = None, model: str | None = None,
                        prompt_version: str | None = None, latency_ms: int = 0,
                        outcome: str = "answered") -> int:
    """Record one AI output so it can be rated; the same output is recorded once."""
    if feature not in import_module("app.services.llm_usage").FEATURES_BY_KEY:
        raise ValueError(f"Unknown AI feature: {feature}")
    identity = (feature, _identity_part(subject_type), _identity_part(subject_id),
                _identity_part(target_type), _identity_part(target_id),
                hashlib.sha256((output_text or "").encode()).hexdigest())
    existing = await db.fetch_one(_FIND_OUTPUT_SQL, identity)
    if existing:
        return int(existing["id"])
    provider = model.split(":", 1)[0] if model and ":" in model else None
    try:
        return await db.execute_returning_lastrowid(
            """INSERT INTO ai_outputs
            (feature, subject_type, subject_id, target_type, target_id, output_hash, user_id, company_id,
             output_text, provider, model, pipeline_version, prompt_version, latency_ms, outcome)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            identity + (user_id, company_id, output_text, provider, model, OUTPUT_PIPELINE_VERSION,
                        prompt_version, max(0, latency_ms), outcome),
        )
    except Exception:
        # Another request recorded the same output between our lookup and
        # insert; the unique identity key rejected ours, so use theirs.
        existing = await db.fetch_one(_FIND_OUTPUT_SQL, identity)
        if existing:
            return int(existing["id"])
        raise


async def get_response(response_id: int) -> dict[str, Any] | None:
    return await db.fetch_one(
        """SELECT id, user_id, company_id, feature, subject_type, subject_id, target_type, target_id,
        output_text, model, prompt_version, created_at FROM ai_outputs WHERE id = ?""",
        (response_id,),
    )


async def save_feedback(*, response_id: int, user_id: int, rating: str | None,
                        reason: str | None, comment: str | None, is_technician: bool = False) -> None:
    """Save a user's vote on one output; ``rating=None`` clears it.

    Callers clear the link-lesson cache (``ai_learning.invalidate_cache``);
    repositories never import services.
    """
    if rating is None:
        await db.execute(
            "DELETE FROM ai_output_feedback WHERE response_id = ? AND user_id = ?",
            (response_id, user_id),
        )
        return
    existing = await db.fetch_one(
        "SELECT id FROM ai_output_feedback WHERE response_id = ? AND user_id = ?",
        (response_id, user_id),
    )
    values = (rating, reason, (comment or "").strip() or None, 1 if is_technician else 0)
    if existing:
        await db.execute(
            "UPDATE ai_output_feedback SET rating = ?, reason = ?, comment = ?, is_technician = ?, "
            "learning_ignored_at = NULL, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            values + (int(existing["id"]),),
        )
    else:
        await db.execute(
            "INSERT INTO ai_output_feedback (response_id, user_id, rating, reason, comment, is_technician) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (response_id, user_id) + values,
        )


async def response_owned_by(response_id: int, user_id: int) -> bool:
    return bool(await db.fetch_one(
        "SELECT id FROM ai_outputs WHERE id = ? AND user_id = ?", (response_id, user_id)
    ))


async def aggregate() -> list[dict[str, Any]]:
    return await db.fetch_all("""SELECT r.feature, r.primary_source_type AS source_type, r.provider, r.confidence_band,
        COUNT(*) AS response_count, SUM(CASE WHEN f.rating = 'up' THEN 1 ELSE 0 END) AS helpful,
        SUM(CASE WHEN f.rating = 'down' THEN 1 ELSE 0 END) AS unhelpful,
        AVG(r.latency_ms) AS average_latency_ms
        FROM ai_outputs r LEFT JOIN ai_output_feedback f ON f.response_id = r.id
        GROUP BY r.feature, r.primary_source_type, r.provider, r.confidence_band
        ORDER BY response_count DESC""")


async def response_counts(response_id: int) -> dict[str, int]:
    row = await db.fetch_one(
        """SELECT SUM(CASE WHEN rating = 'up' THEN 1 ELSE 0 END) AS helpful,
        SUM(CASE WHEN rating = 'down' THEN 1 ELSE 0 END) AS unhelpful
        FROM ai_output_feedback WHERE response_id = ?""",
        (response_id,),
    ) or {}
    return {"helpful": int(row.get("helpful") or 0), "unhelpful": int(row.get("unhelpful") or 0)}


def _utc_iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return value
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat()
    return str(value)


async def aggregate_by_feature() -> list[dict[str, Any]]:
    """Outputs and votes per AI feature, worst-rated first."""
    rows = await db.fetch_all("""SELECT r.feature, COUNT(DISTINCT r.id) AS outputs,
        SUM(CASE WHEN f.rating = 'up' THEN 1 ELSE 0 END) AS helpful,
        SUM(CASE WHEN f.rating = 'down' THEN 1 ELSE 0 END) AS unhelpful,
        SUM(CASE WHEN f.id IS NOT NULL AND f.is_technician = 1 THEN 1 ELSE 0 END) AS technician_votes,
        SUM(CASE WHEN f.id IS NOT NULL AND f.is_technician = 0 THEN 1 ELSE 0 END) AS customer_votes,
        MAX(f.updated_at) AS last_rated_at
        FROM ai_outputs r LEFT JOIN ai_output_feedback f ON f.response_id = r.id
        GROUP BY r.feature""")
    reasons = await db.fetch_all("""SELECT r.feature, f.reason, COUNT(*) AS votes
        FROM ai_output_feedback f JOIN ai_outputs r ON r.id = f.response_id
        WHERE f.rating = 'down' AND f.reason IS NOT NULL
        GROUP BY r.feature, f.reason""")
    top_reason: dict[str, tuple[int, str]] = {}
    for row in reasons:
        candidate = (int(row["votes"]), str(row["reason"]))
        if candidate > top_reason.get(row["feature"], (0, "")):
            top_reason[row["feature"]] = candidate
    groups = []
    for row in rows:
        feature = str(row["feature"])
        groups.append({
            "feature": feature,
            "outputs": int(row["outputs"] or 0),
            "helpful": int(row["helpful"] or 0),
            "unhelpful": int(row["unhelpful"] or 0),
            "technician_votes": int(row["technician_votes"] or 0),
            "customer_votes": int(row["customer_votes"] or 0),
            "top_reason": top_reason[feature][1] if feature in top_reason else None,
            "last_rated_at": _utc_iso(row["last_rated_at"]),
        })
    groups.sort(key=lambda group: (-group["unhelpful"], -group["outputs"], group["feature"]))
    return groups


TREND_MIN_VOTES = 3
TREND_MIN_CHANGE_POINTS = 10


def _pct(helpful: int, votes: int) -> int | None:
    return round(100 * helpful / votes) if votes else None


async def helpful_trend_by_feature(*, now: datetime, days: int = 30) -> dict[str, dict[str, Any]]:
    """Helpful share per feature for the last ``days`` against the ``days`` before.

    ``trend`` is ``up``/``down`` when both periods have at least
    :data:`TREND_MIN_VOTES` votes and the share moved by at least
    :data:`TREND_MIN_CHANGE_POINTS` points, ``steady`` otherwise, and ``None``
    when there are too few votes to tell. A drop usually follows a model or
    prompt change, so admins can spot it here.
    """

    now_utc = now.astimezone(timezone.utc)
    current_start = (now_utc - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    previous_start = (now_utc - timedelta(days=2 * days)).strftime("%Y-%m-%d %H:%M:%S")
    rows = await db.fetch_all(
        """SELECT r.feature,
        SUM(CASE WHEN f.updated_at >= ? AND f.rating = 'up' THEN 1 ELSE 0 END) AS recent_helpful,
        SUM(CASE WHEN f.updated_at >= ? THEN 1 ELSE 0 END) AS recent_votes,
        SUM(CASE WHEN f.updated_at < ? AND f.rating = 'up' THEN 1 ELSE 0 END) AS previous_helpful,
        SUM(CASE WHEN f.updated_at < ? THEN 1 ELSE 0 END) AS previous_votes
        FROM ai_output_feedback f JOIN ai_outputs r ON r.id = f.response_id
        WHERE f.updated_at >= ? AND f.rating IN ('up', 'down')
        GROUP BY r.feature""",
        (current_start, current_start, current_start, current_start, previous_start),
    )
    result: dict[str, dict[str, Any]] = {}
    for row in rows:
        recent_votes = int(row["recent_votes"] or 0)
        previous_votes = int(row["previous_votes"] or 0)
        recent_pct = _pct(int(row["recent_helpful"] or 0), recent_votes)
        previous_pct = _pct(int(row["previous_helpful"] or 0), previous_votes)
        trend = None
        change = None
        if recent_votes >= TREND_MIN_VOTES and previous_votes >= TREND_MIN_VOTES:
            change = int(recent_pct or 0) - int(previous_pct or 0)
            if change >= TREND_MIN_CHANGE_POINTS:
                trend = "up"
            elif change <= -TREND_MIN_CHANGE_POINTS:
                trend = "down"
            else:
                trend = "steady"
        result[str(row["feature"])] = {
            "recent_votes": recent_votes,
            "recent_pct": recent_pct,
            "previous_votes": previous_votes,
            "previous_pct": previous_pct,
            "change": change,
            "trend": trend,
        }
    return result


async def rating_overview(*, since: datetime) -> dict[str, Any]:
    cutoff = since.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    row = await db.fetch_one("""SELECT COUNT(*) AS ratings,
        SUM(CASE WHEN f.rating = 'up' THEN 1 ELSE 0 END) AS helpful,
        COUNT(DISTINCT r.feature) AS features
        FROM ai_output_feedback f JOIN ai_outputs r ON r.id = f.response_id
        WHERE f.updated_at >= ?""", (cutoff,)) or {}
    ratings = int(row.get("ratings") or 0)
    return {
        "ratings_since": ratings,
        "helpful_pct": round(100 * int(row.get("helpful") or 0) / ratings) if ratings else None,
        "features_rated": int(row.get("features") or 0),
    }


LINK_FEATURE = "rag_relationships"


async def list_link_votes(*, since: datetime | None = None) -> list[dict[str, Any]]:
    """Technician votes on linked items that MyPortal may learn from (newest window only)."""
    cutoff = (since or datetime(1970, 1, 1, tzinfo=timezone.utc)).astimezone(timezone.utc)
    rows = await db.fetch_all("""SELECT o.id AS output_id, o.subject_type, o.subject_id, o.target_type,
        o.target_id, o.subject_embedding_json, o.subject_embedding_model, f.rating, f.updated_at AS voted_at
        FROM ai_outputs o JOIN ai_output_feedback f ON f.response_id = o.id
        WHERE o.feature = ? AND o.target_type <> '' AND f.is_technician = 1 AND f.learning_ignored_at IS NULL
          AND f.updated_at >= ?
        ORDER BY f.id""", (LINK_FEATURE, cutoff.strftime("%Y-%m-%d %H:%M:%S")))
    return [dict(row) for row in rows]


async def store_subject_embedding(output_id: int, embedding: list[float], model: str) -> None:
    await db.execute(
        "UPDATE ai_outputs SET subject_embedding_json = ?, subject_embedding_model = ? WHERE id = ?",
        (json.dumps(embedding), model, output_id),
    )


async def set_link_learning_ignored(target_type: str, target_id: str, *, ignored: bool) -> int:
    """Stop (or resume) learning from technician votes on one linked item.

    ``updated_at = updated_at`` keeps each vote's time: MariaDB would otherwise
    stamp it ON UPDATE, restarting the vote's decay.
    """
    if ignored:
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        return await db.execute_rowcount(
            """UPDATE ai_output_feedback SET learning_ignored_at = ?, updated_at = updated_at
            WHERE learning_ignored_at IS NULL AND is_technician = 1 AND response_id IN (
                SELECT id FROM ai_outputs WHERE feature = ? AND target_type = ? AND target_id = ?)""",
            (stamp, LINK_FEATURE, target_type, target_id),
        )
    return await db.execute_rowcount(
        """UPDATE ai_output_feedback SET learning_ignored_at = NULL, updated_at = updated_at
        WHERE learning_ignored_at IS NOT NULL AND is_technician = 1 AND response_id IN (
            SELECT id FROM ai_outputs WHERE feature = ? AND target_type = ? AND target_id = ?)""",
        (LINK_FEATURE, target_type, target_id),
    )


async def learned_links() -> list[dict[str, Any]]:
    """Each linked item technicians voted on, with what MyPortal learned from it."""
    rows = await db.fetch_all("""SELECT o.target_type, o.target_id,
        (SELECT MAX(d.title) FROM rag_documents d
         WHERE d.source_type = o.target_type AND d.source_id = o.target_id) AS title,
        SUM(CASE WHEN f.rating = 'down' THEN 1 ELSE 0 END) AS unhelpful,
        SUM(CASE WHEN f.rating = 'up' THEN 1 ELSE 0 END) AS helpful,
        COUNT(DISTINCT o.subject_id) AS tickets,
        COUNT(*) AS votes,
        SUM(CASE WHEN f.learning_ignored_at IS NOT NULL THEN 1 ELSE 0 END) AS ignored_votes,
        MAX(f.updated_at) AS last_voted_at
        FROM ai_outputs o JOIN ai_output_feedback f ON f.response_id = o.id
        WHERE o.feature = ? AND o.target_type <> '' AND f.is_technician = 1
        GROUP BY o.target_type, o.target_id""", (LINK_FEATURE,))
    links = [{
        "target_type": str(row["target_type"]),
        "target_id": str(row["target_id"]),
        "title": row["title"],
        "unhelpful": int(row["unhelpful"] or 0),
        "helpful": int(row["helpful"] or 0),
        "tickets": int(row["tickets"] or 0),
        "ignored": int(row["ignored_votes"] or 0) == int(row["votes"] or 0),
        "last_voted_at": _utc_iso(row["last_voted_at"]),
    } for row in rows]
    links.sort(key=lambda link: (-link["unhelpful"], -link["helpful"], link["target_type"], link["target_id"]))
    return links


_NO_SUBJECT = "\x00none"
# AI text features that learn from rated examples and lessons. Their outputs
# (and only theirs) are pruned/expired; link-learning votes are kept.
TEXT_LEARNING_FEATURES = ("ticket_ai_summary", "ticket_resolution_steps", "ticket_reply_suggestions")


async def rated_examples(feature: str, company_id: int, *, exclude_subject_id: str | None, rating: str,
                         limit: int, since: datetime) -> list[dict[str, Any]]:
    """A company's own technician-rated outputs, newest first (latest technician vote per output)."""
    # Scoped by the ticket's *current* company: a ticket moved to another
    # company must never feed its old company's prompts.
    rows = await db.fetch_all("""SELECT o.id AS output_id, o.subject_id, o.output_text, f.rating, f.reason
        FROM ai_outputs o JOIN ai_output_feedback f ON f.response_id = o.id
        JOIN tickets t ON t.id = o.subject_id
        WHERE o.feature = ? AND o.subject_type = 'ticket' AND t.company_id = ? AND o.subject_id <> ? AND f.rating = ?
          AND o.output_text IS NOT NULL AND o.output_text <> '' AND f.updated_at >= ?
          AND f.id = (SELECT MAX(latest.id) FROM ai_output_feedback latest
                      WHERE latest.response_id = o.id AND latest.is_technician = 1
                        AND latest.learning_ignored_at IS NULL)
        ORDER BY f.updated_at DESC, f.id DESC
        LIMIT ?""", (feature, company_id, str(exclude_subject_id) if exclude_subject_id is not None else _NO_SUBJECT,
                     rating, since.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"), int(limit)))
    return [dict(row) for row in rows]


async def downvote_reason_counts(since: datetime) -> list[dict[str, Any]]:
    """Technician 👎 per feature and reason (counts only, never text)."""
    cutoff = since.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    totals = {row["feature"]: int(row["votes"] or 0) for row in await db.fetch_all("""SELECT o.feature,
        COUNT(*) AS votes FROM ai_outputs o JOIN ai_output_feedback f ON f.response_id = o.id
        WHERE f.rating = 'down' AND f.is_technician = 1 AND f.learning_ignored_at IS NULL AND f.updated_at >= ?
        GROUP BY o.feature""", (cutoff,))}
    rows = await db.fetch_all("""SELECT o.feature, f.reason, COUNT(*) AS votes
        FROM ai_outputs o JOIN ai_output_feedback f ON f.response_id = o.id
        WHERE f.rating = 'down' AND f.is_technician = 1 AND f.learning_ignored_at IS NULL AND f.updated_at >= ?
          AND f.reason IS NOT NULL AND f.reason <> ''
        GROUP BY o.feature, f.reason""", (cutoff,))
    return [{"feature": row["feature"], "reason": row["reason"], "votes": int(row["votes"] or 0),
             "feature_total": totals.get(row["feature"], 0)} for row in rows]


async def replace_lessons(rows: list[dict[str, Any]]) -> None:
    """Store the current lessons; others become inactive. Admin Undo (ignored_at) is kept."""
    wanted = {(str(row["feature"]), str(row["reason"])): row for row in rows}
    existing = {(str(row["feature"]), str(row["reason"])): int(row["id"]) for row in await db.fetch_all(
        "SELECT id, feature, reason FROM ai_feedback_lessons")}
    for key, row in wanted.items():
        values = (int(row["votes"]), round(float(row["share"]), 4), 1 if row.get("active", True) else 0)
        if key in existing:
            await db.execute("UPDATE ai_feedback_lessons SET votes = ?, share = ?, active = ? WHERE id = ?",
                             values + (existing[key],))
        else:
            await db.execute("INSERT INTO ai_feedback_lessons (feature, reason, votes, share, active) "
                             "VALUES (?, ?, ?, ?, ?)", key + values)
    for key, lesson_id in existing.items():
        if key not in wanted:
            await db.execute("UPDATE ai_feedback_lessons SET active = 0 WHERE id = ?", (lesson_id,))


async def active_lessons(feature: str) -> list[dict[str, Any]]:
    rows = await db.fetch_all("""SELECT reason, votes, share FROM ai_feedback_lessons
        WHERE feature = ? AND active = 1 AND ignored_at IS NULL ORDER BY votes DESC, reason""", (feature,))
    return [dict(row) for row in rows]


async def list_lessons() -> list[dict[str, Any]]:
    rows = await db.fetch_all("""SELECT feature, reason, votes, share, ignored_at FROM ai_feedback_lessons
        WHERE active = 1 ORDER BY feature, votes DESC, reason""")
    return [{"feature": row["feature"], "reason": row["reason"], "votes": int(row["votes"] or 0),
             "share": float(row["share"] or 0), "ignored": row["ignored_at"] is not None} for row in rows]


async def set_lesson_ignored(feature: str, reason: str, *, ignored: bool) -> int:
    if ignored:
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        return await db.execute_rowcount(
            "UPDATE ai_feedback_lessons SET ignored_at = ? WHERE feature = ? AND reason = ? AND ignored_at IS NULL",
            (stamp, feature, reason),
        )
    return await db.execute_rowcount(
        "UPDATE ai_feedback_lessons SET ignored_at = NULL WHERE feature = ? AND reason = ? AND ignored_at IS NOT NULL",
        (feature, reason),
    )


async def prune_orphan_ticket_outputs() -> int:
    """Delete stored AI text (and its votes) for tickets that no longer exist.

    Only text-learning outputs: link-learning votes on Related items are kept.
    """
    removed = 0
    for feature in TEXT_LEARNING_FEATURES:
        removed += await db.execute_rowcount("""DELETE FROM ai_outputs WHERE feature = ? AND subject_type = 'ticket'
            AND NOT EXISTS (SELECT 1 FROM tickets t WHERE t.id = ai_outputs.subject_id)""", (feature,))
    return removed


async def prune_unrated_text_outputs(older_than: datetime) -> int:
    """Delete stored AI text nobody rated once it is older than the cutoff."""
    cutoff = older_than.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    removed = 0
    for feature in TEXT_LEARNING_FEATURES:
        removed += await db.execute_rowcount("""DELETE FROM ai_outputs WHERE feature = ? AND created_at < ?
            AND NOT EXISTS (SELECT 1 FROM ai_output_feedback f WHERE f.response_id = ai_outputs.id)""",
                                             (feature, cutoff))
    return removed


async def clear_old_output_text(older_than: datetime) -> int:
    """Forget the text of rated outputs whose votes are all older than the cutoff; votes stay for reporting."""
    cutoff = older_than.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    cleared = 0
    for feature in TEXT_LEARNING_FEATURES:
        cleared += await db.execute_rowcount("""UPDATE ai_outputs SET output_text = NULL
            WHERE feature = ? AND output_text IS NOT NULL
              AND EXISTS (SELECT 1 FROM ai_output_feedback f WHERE f.response_id = ai_outputs.id)
              AND NOT EXISTS (SELECT 1 FROM ai_output_feedback f WHERE f.response_id = ai_outputs.id
                              AND f.updated_at >= ?)""", (feature, cutoff))
    return cleared



async def record_outcome(feature: str, item: str, outcome: str, *, output_id: int | None = None) -> None:
    await db.execute(
        "INSERT INTO ai_outcomes (feature, item, outcome, output_id, created_at) VALUES (?, ?, ?, ?, ?)",
        (feature, item, outcome, output_id, datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")),
    )


async def latest_uncounted_output(feature: str, subject_type: str, subject_id: str | int, *,
                                  user_id: int, since: datetime) -> dict[str, Any] | None:
    """The newest output a person asked for that has no outcome yet."""
    row = await db.fetch_one("""SELECT o.id, o.output_text FROM ai_outputs o
        WHERE o.feature = ? AND o.subject_type = ? AND o.subject_id = ? AND o.user_id = ?
          AND o.created_at >= ?
          AND NOT EXISTS (SELECT 1 FROM ai_outcomes counted WHERE counted.output_id = o.id)
        ORDER BY o.id DESC LIMIT 1""",
        (feature, subject_type, str(subject_id), user_id, since.strftime("%Y-%m-%d %H:%M:%S")))
    return dict(row) if row else None


async def outcome_counts(*, since: datetime) -> dict[tuple[str, str], dict[str, int]]:
    """Number of each outcome, by feature and item."""
    rows = await db.fetch_all("""SELECT feature, item, outcome, COUNT(*) AS total FROM ai_outcomes
        WHERE created_at >= ? GROUP BY feature, item, outcome""", (since.strftime("%Y-%m-%d %H:%M:%S"),))
    counts: dict[tuple[str, str], dict[str, int]] = {}
    for row in rows:
        counts.setdefault((str(row["feature"]), str(row["item"])), {})[str(row["outcome"])] = int(row["total"])
    return counts


async def user_rating(response_id: int, user_id: int) -> str | None:
    row = await db.fetch_one(
        "SELECT rating FROM ai_output_feedback WHERE response_id = ? AND user_id = ?", (response_id, user_id)
    )
    return str(row["rating"]) if row else None
