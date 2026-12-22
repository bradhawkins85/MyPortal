"""Stored AI triage suggestions (``ticket_triage_suggestions``) and the
ticket history used to suggest an assignee."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from app.core.database import db


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _decode(row: Any) -> dict[str, Any] | None:
    if not row:
        return None
    record = dict(row)
    try:
        questions = json.loads(record.get("missing_info_json") or "[]")
    except (TypeError, ValueError):
        questions = []
    record["missing_info"] = [str(item) for item in questions if isinstance(item, str)]
    for key in ("ticket_id", "duplicate_of", "assignee_user_id", "decided_by"):
        if record.get(key) is not None:
            record[key] = int(record[key])
    return record


async def get(ticket_id: int) -> dict[str, Any] | None:
    row = await db.fetch_one("SELECT * FROM ticket_triage_suggestions WHERE ticket_id = ?", (ticket_id,))
    return _decode(row)


async def save(ticket_id: int, values: dict[str, Any]) -> None:
    """Store a fresh suggestion for the ticket, replacing an earlier one."""

    params = (
        values.get("status") or "pending",
        values.get("category"),
        values.get("priority"),
        values.get("duplicate_of"),
        values.get("assignee_user_id"),
        values.get("assignee_reason"),
        json.dumps(list(values.get("missing_info") or [])),
        values.get("model"),
        values.get("error"),
        values.get("confidence"),
        _now(),
    )
    if await db.fetch_one("SELECT ticket_id FROM ticket_triage_suggestions WHERE ticket_id = ?", (ticket_id,)):
        await db.execute(
            "UPDATE ticket_triage_suggestions SET status = ?, category = ?, priority = ?, duplicate_of = ?, "
            "assignee_user_id = ?, assignee_reason = ?, missing_info_json = ?, model = ?, error = ?, "
            "confidence = ?, auto_applied = NULL, created_at = ?, decided_at = NULL, decided_by = NULL WHERE ticket_id = ?",
            params + (ticket_id,),
        )
    else:
        await db.execute(
            "INSERT INTO ticket_triage_suggestions (status, category, priority, duplicate_of, assignee_user_id, "
            "assignee_reason, missing_info_json, model, error, confidence, created_at, ticket_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            params + (ticket_id,),
        )


async def set_auto_applied(ticket_id: int, fields: list[str]) -> None:
    await db.execute(
        "UPDATE ticket_triage_suggestions SET auto_applied = ? WHERE ticket_id = ?", (",".join(fields), ticket_id)
    )


async def decide(ticket_id: int, status: str, *, user_id: int) -> None:
    await db.execute(
        "UPDATE ticket_triage_suggestions SET status = ?, decided_at = ?, decided_by = ? WHERE ticket_id = ?",
        (status, _now(), user_id, ticket_id),
    )


async def resolvers_for_category(category: str, *, since: datetime, exclude_ticket_id: int) -> list[dict[str, Any]]:
    """Technicians who closed tickets in this category since ``since``, busiest first."""

    rows = await db.fetch_all(
        "SELECT assigned_user_id AS user_id, COUNT(*) AS resolved FROM tickets "
        "WHERE assigned_user_id IS NOT NULL AND category = ? AND closed_at IS NOT NULL "
        "AND closed_at >= ? AND id <> ? GROUP BY assigned_user_id ORDER BY resolved DESC LIMIT 5",
        (category, since.strftime("%Y-%m-%d %H:%M:%S"), exclude_ticket_id),
    )
    return [{"user_id": int(row["user_id"]), "resolved": int(row["resolved"] or 0)} for row in rows]


async def resolvers_for_company(company_id: int, *, since: datetime, exclude_ticket_id: int) -> list[dict[str, Any]]:
    """Technicians who closed this company's tickets since ``since``, busiest first."""

    rows = await db.fetch_all(
        "SELECT assigned_user_id AS user_id, COUNT(*) AS resolved FROM tickets "
        "WHERE assigned_user_id IS NOT NULL AND company_id = ? AND closed_at IS NOT NULL "
        "AND closed_at >= ? AND id <> ? GROUP BY assigned_user_id ORDER BY resolved DESC LIMIT 5",
        (company_id, since.strftime("%Y-%m-%d %H:%M:%S"), exclude_ticket_id),
    )
    return [{"user_id": int(row["user_id"]), "resolved": int(row["resolved"] or 0)} for row in rows]


async def open_ticket_count(user_id: int) -> int:
    row = await db.fetch_one(
        "SELECT COUNT(*) AS open_count FROM tickets WHERE assigned_user_id = ? AND closed_at IS NULL",
        (user_id,),
    )
    return int((row or {}).get("open_count") or 0)
