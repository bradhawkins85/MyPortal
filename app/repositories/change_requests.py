"""Change requests (:mod:`app.services.change_requests`)."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from app.core.database import db

_SELECT = (
    "SELECT r.id, r.company_id, r.ticket_id, r.title, r.description, r.change_type, r.risk, r.impact, "
    "r.rollback_plan, r.planned_start, r.planned_end, r.asset_ids_json, r.hold_alerts, r.status, "
    "r.maintenance_window_ids_json, r.outcome, r.created_by_user_id, r.created_at, r.updated_at, r.completed_at, "
    "c.name AS company_name, t.ticket_number, u.email AS created_by_email FROM change_requests r "
    "LEFT JOIN companies c ON c.id = r.company_id LEFT JOIN tickets t ON t.id = r.ticket_id "
    "LEFT JOIN users u ON u.id = r.created_by_user_id"
)
_FIELDS = ("company_id", "title", "description", "change_type", "risk", "impact", "rollback_plan", "planned_start",
           "planned_end", "hold_alerts")


def _ints(value: Any) -> list[int]:
    try:
        parsed = json.loads(value) if value else []
    except (TypeError, ValueError):
        return []
    return [int(item) for item in parsed if str(item).isdigit()] if isinstance(parsed, list) else []


def _change(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if not row:
        return None
    record = dict(row)
    record["id"] = int(record["id"])
    record["company_id"] = int(record["company_id"])
    record["asset_ids"] = _ints(record.pop("asset_ids_json", None))
    record["maintenance_window_ids"] = _ints(record.pop("maintenance_window_ids_json", None))
    record["hold_alerts"] = bool(record.get("hold_alerts"))
    return record


async def list_changes(*, company_id: int | None = None) -> list[dict[str, Any]]:
    if company_id is None:
        rows = await db.fetch_all(_SELECT + " ORDER BY r.planned_start IS NULL, r.planned_start DESC, r.id DESC")
    else:
        rows = await db.fetch_all(
            _SELECT + " WHERE r.company_id = %s ORDER BY r.planned_start IS NULL, r.planned_start DESC, r.id DESC",
            (company_id,),
        )
    return [record for record in (_change(row) for row in rows or []) if record]


async def list_pending() -> list[dict[str, Any]]:
    rows = await db.fetch_all(_SELECT + " WHERE r.status = 'pending_approval'")
    return [record for record in (_change(row) for row in rows or []) if record]


async def get_change(change_id: int) -> dict[str, Any] | None:
    return _change(await db.fetch_one(_SELECT + " WHERE r.id = %s", (change_id,)))


async def create_change(values: dict[str, Any], *, user_id: int | None) -> int:
    return await db.execute_returning_lastrowid(
        "INSERT INTO change_requests (company_id, title, description, change_type, risk, impact, rollback_plan, "
        "planned_start, planned_end, hold_alerts, asset_ids_json, created_by_user_id) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (*(values[field] for field in _FIELDS), json.dumps(values["asset_ids"]), user_id),
    )


async def update_change(change_id: int, values: dict[str, Any]) -> None:
    await db.execute(
        "UPDATE change_requests SET company_id = %s, title = %s, description = %s, change_type = %s, risk = %s, "
        "impact = %s, rollback_plan = %s, planned_start = %s, planned_end = %s, hold_alerts = %s, "
        "asset_ids_json = %s WHERE id = %s",
        (*(values[field] for field in _FIELDS), json.dumps(values["asset_ids"]), change_id),
    )


async def set_status(change_id: int, status: str, *, ticket_id: int | None = None,
                     window_ids: list[int] | None = None, outcome: str | None = None,
                     completed_at: datetime | None = None) -> None:
    await db.execute(
        "UPDATE change_requests SET status = %s, ticket_id = COALESCE(%s, ticket_id), "
        "maintenance_window_ids_json = COALESCE(%s, maintenance_window_ids_json), "
        "outcome = COALESCE(%s, outcome), completed_at = COALESCE(%s, completed_at) WHERE id = %s",
        (status, ticket_id, json.dumps(window_ids) if window_ids is not None else None, outcome, completed_at,
         change_id),
    )


async def delete_change(change_id: int) -> None:
    await db.execute("DELETE FROM change_requests WHERE id = %s", (change_id,))


async def company_assets(company_id: int) -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        "SELECT id, name FROM assets WHERE company_id = %s AND archived_at IS NULL ORDER BY name, id", (company_id,))
    return [dict(row) for row in rows or []]
