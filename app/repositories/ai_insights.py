"""Stored AI reports (:mod:`app.services.ai_insights`)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

from app.core.database import db

KEEP_DAYS = 180


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def _decode(row: Any) -> dict[str, Any] | None:
    if not row:
        return None
    record = dict(row)
    try:
        content = json.loads(record.pop("content_json", None) or "{}")
    except ValueError:
        content = {}
    record["content"] = content if isinstance(content, dict) else {}
    for key in ("id", "subject_id", "company_id", "for_user_id", "created_by"):
        if record.get(key) is not None:
            record[key] = int(record[key])
    return record


async def create(
    *, report_key: str, title: str, subject_id: int | None, company_id: int | None, for_user_id: int | None,
    request_text: str | None, user_id: int | None,
) -> int:
    return int(await db.execute_returning_lastrowid(
        "INSERT INTO ai_insights (report_key, subject_id, company_id, for_user_id, title, request_text, status, "
        "created_by, created_at) VALUES (%s, %s, %s, %s, %s, %s, 'working', %s, %s)",
        (report_key, subject_id, company_id, for_user_id, title[:255], request_text, user_id, _now()),
    ))


async def finish(
    insight_id: int, *, status: str, content: dict[str, Any], error: str | None = None, model: str | None = None
) -> None:
    await db.execute(
        "UPDATE ai_insights SET status = %s, content_json = %s, error = %s, model = %s, finished_at = %s WHERE id = %s",
        (status, json.dumps(content, default=str), (error or "")[:255] or None, (model or "")[:191] or None, _now(),
         insight_id),
    )


async def save_content(insight_id: int, content: dict[str, Any]) -> None:
    await db.execute(
        "UPDATE ai_insights SET content_json = %s WHERE id = %s", (json.dumps(content, default=str), insight_id)
    )


async def get(insight_id: int) -> dict[str, Any] | None:
    return _decode(await db.fetch_one("SELECT * FROM ai_insights WHERE id = %s", (insight_id,)))


async def recent(*, limit: int = 100) -> list[dict[str, Any]]:
    """The newest reports, without their content."""

    rows = await db.fetch_all(
        "SELECT id, report_key, subject_id, company_id, for_user_id, title, status, error, created_by, created_at, "
        "finished_at FROM ai_insights ORDER BY created_at DESC, id DESC LIMIT %s",
        (int(limit),),
    )
    return [record for record in (_decode(row) for row in rows) if record]


async def latest(report_key: str, *, for_user_id: int | None = None) -> dict[str, Any] | None:
    if for_user_id is None:
        row = await db.fetch_one(
            "SELECT * FROM ai_insights WHERE report_key = %s AND for_user_id IS NULL "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (report_key,),
        )
    else:
        row = await db.fetch_one(
            "SELECT * FROM ai_insights WHERE report_key = %s AND for_user_id = %s "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (report_key, for_user_id),
        )
    return _decode(row)


async def delete(insight_id: int) -> None:
    await db.execute("DELETE FROM ai_insights WHERE id = %s", (insight_id,))


async def delete_old() -> None:
    await db.execute("DELETE FROM ai_insights WHERE created_at < %s", (_now() - timedelta(days=KEEP_DAYS),))
