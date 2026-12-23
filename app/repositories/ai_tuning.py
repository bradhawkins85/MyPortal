"""Versions of administrators' AI instructions, and trials of another model or wording."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from app.core.database import db


def now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


# --- instructions ---


async def live_instructions() -> dict[str, str]:
    rows = await db.fetch_all(
        "SELECT v.feature, v.body FROM ai_instruction_versions AS v INNER JOIN (SELECT feature, MAX(version) AS version "
        "FROM ai_instruction_versions GROUP BY feature) AS latest ON latest.feature = v.feature AND latest.version = v.version"
    )
    return {str(row["feature"]): str(row["body"]) for row in rows if str(row["body"]).strip()}


async def versions(feature: str) -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        "SELECT version, body, note, created_by, created_at FROM ai_instruction_versions WHERE feature = %s "
        "ORDER BY version DESC",
        (feature,),
    )
    return [{**dict(row), "version": int(row["version"])} for row in rows]


async def add_version(feature: str, version: int, body: str, note: str | None, user_id: int | None) -> None:
    await db.execute(
        "INSERT INTO ai_instruction_versions (feature, version, body, note, created_by, created_at) "
        "VALUES (%s, %s, %s, %s, %s, %s)",
        (feature, version, body, note, user_id, now()),
    )


async def ratings_between(feature: str, start: Any, end: Any) -> tuple[int, int]:
    """Technicians' helpful and unhelpful ratings of what ``feature`` wrote in a period."""

    row = await db.fetch_one(
        "SELECT SUM(CASE WHEN f.rating = 'up' THEN 1 ELSE 0 END) AS helpful, "
        "SUM(CASE WHEN f.rating = 'down' THEN 1 ELSE 0 END) AS unhelpful FROM ai_output_feedback AS f "
        "INNER JOIN ai_outputs AS o ON o.id = f.response_id WHERE o.feature = %s AND f.is_technician = 1 "
        "AND (%s IS NULL OR o.created_at >= %s) AND (%s IS NULL OR o.created_at < %s)",
        (feature, start, start, end, end),
    )
    return int((row or {}).get("helpful") or 0), int((row or {}).get("unhelpful") or 0)


# --- trials ---


def _trial(row: Any) -> dict[str, Any] | None:
    if not row:
        return None
    record = dict(row)
    record["use_fallback"], record["keep_requests"] = bool(record["use_fallback"]), bool(record["keep_requests"])
    return record


async def add_trial(
    *, feature: str, use_fallback: bool, model: str | None, instructions: str | None, sample_percent: int,
    sample_limit: int, keep_requests: bool, user_id: int | None,
) -> int:
    return int(await db.execute_returning_lastrowid(
        "INSERT INTO ai_trials (feature, use_fallback, model, instructions, sample_percent, sample_limit, "
        "keep_requests, status, created_by, created_at) VALUES (%s, %s, %s, %s, %s, %s, %s, 'running', %s, %s)",
        (feature, int(use_fallback), model, instructions, sample_percent, sample_limit, int(keep_requests), user_id, now()),
    ))


async def trials(limit: int = 50) -> list[dict[str, Any]]:
    rows = await db.fetch_all("SELECT * FROM ai_trials ORDER BY id DESC LIMIT %s", (int(limit),))
    return [trial for row in rows if (trial := _trial(row))]


async def running_trials() -> list[dict[str, Any]]:
    rows = await db.fetch_all("SELECT * FROM ai_trials WHERE status = 'running' ORDER BY id")
    return [trial for row in rows if (trial := _trial(row))]


async def trial(trial_id: int) -> dict[str, Any] | None:
    return _trial(await db.fetch_one("SELECT * FROM ai_trials WHERE id = %s", (trial_id,)))


async def finish_trial(trial_id: int) -> None:
    await db.execute(
        "UPDATE ai_trials SET status = 'finished', ended_at = %s WHERE id = %s AND status = 'running'", (now(), trial_id)
    )


async def finish_trials_from_before(cutoff: datetime) -> None:
    await db.execute(
        "UPDATE ai_trials SET status = 'finished', ended_at = %s WHERE status = 'running' AND created_at < %s", (now(), cutoff)
    )


async def add_sample(
    trial_id: int, *, request_text: str | None, current_model: str, current_text: str | None, current_ms: int | None,
    trial_model: str, trial_text: str | None, trial_ms: int | None, trial_ok: bool, trial_first: bool,
) -> None:
    await db.execute(
        "INSERT INTO ai_trial_samples (trial_id, request_text, current_model, current_text, current_ms, trial_model, "
        "trial_text, trial_ms, trial_ok, trial_first, created_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (trial_id, request_text, current_model[:160], current_text, current_ms, trial_model[:160], trial_text, trial_ms,
         int(trial_ok), int(trial_first), now()),
    )


async def samples(trial_id: int) -> list[dict[str, Any]]:
    rows = await db.fetch_all("SELECT * FROM ai_trial_samples WHERE trial_id = %s ORDER BY id", (trial_id,))
    return [dict(row) for row in rows]


async def sample_count(trial_id: int) -> int:
    row = await db.fetch_one("SELECT COUNT(*) AS total FROM ai_trial_samples WHERE trial_id = %s", (trial_id,))
    return int((row or {}).get("total") or 0)


async def next_sample(trial_id: int) -> dict[str, Any] | None:
    row = await db.fetch_one(
        "SELECT * FROM ai_trial_samples WHERE trial_id = %s AND verdict IS NULL AND trial_ok = 1 "
        "AND current_text IS NOT NULL AND trial_text IS NOT NULL ORDER BY id LIMIT 1",
        (trial_id,),
    )
    return dict(row) if row else None


async def sample(trial_id: int, sample_id: int) -> dict[str, Any] | None:
    row = await db.fetch_one("SELECT * FROM ai_trial_samples WHERE id = %s AND trial_id = %s", (sample_id, trial_id))
    return dict(row) if row else None


async def set_verdict(sample_id: int, verdict: str, user_id: int) -> None:
    await db.execute(
        "UPDATE ai_trial_samples SET verdict = %s, reviewed_by = %s WHERE id = %s AND verdict IS NULL",
        (verdict, user_id, sample_id),
    )


async def forget_text(cutoff: datetime | None = None) -> None:
    """Remove the words from samples, all of them or those older than ``cutoff``; the counts stay."""

    await db.execute(
        "UPDATE ai_trial_samples SET request_text = NULL, current_text = NULL, trial_text = NULL "
        "WHERE (%s IS NULL OR created_at < %s)",
        (cutoff, cutoff),
    )
