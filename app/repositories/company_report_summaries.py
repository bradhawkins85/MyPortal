"""Stored AI executive summaries for the company overview report."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from app.core.database import db


def _list(value: Any) -> list[str]:
    try:
        items = json.loads(value or "[]")
    except (TypeError, ValueError):
        return []
    return [str(item) for item in items if isinstance(item, str)]


async def get(company_id: int) -> dict[str, Any] | None:
    row = await db.fetch_one("SELECT * FROM company_report_summaries WHERE company_id = ?", (company_id,))
    if not row:
        return None
    record = dict(row)
    record["highlights"] = _list(record.pop("highlights_json", None))
    record["recommendations"] = _list(record.pop("recommendations_json", None))
    created = record.get("created_at")
    if isinstance(created, datetime):
        record["created_at"] = (
            created.replace(tzinfo=timezone.utc) if created.tzinfo is None else created.astimezone(timezone.utc)
        ).isoformat()
    return record


async def save(company_id: int, *, summary: str, highlights: list[str], recommendations: list[str],
               model: str | None, user_id: int | None) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    params = (summary, json.dumps(highlights), json.dumps(recommendations), model, user_id, stamp, company_id)
    if await db.fetch_one("SELECT company_id FROM company_report_summaries WHERE company_id = ?", (company_id,)):
        await db.execute(
            "UPDATE company_report_summaries SET summary = ?, highlights_json = ?, recommendations_json = ?, "
            "model = ?, created_by = ?, created_at = ? WHERE company_id = ?",
            params,
        )
    else:
        await db.execute(
            "INSERT INTO company_report_summaries (summary, highlights_json, recommendations_json, model, "
            "created_by, created_at, company_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
            params,
        )


async def delete(company_id: int) -> None:
    await db.execute("DELETE FROM company_report_summaries WHERE company_id = ?", (company_id,))
