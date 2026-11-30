"""Service catalog request types (:mod:`app.services.service_catalog`)."""

from __future__ import annotations

import json
from typing import Any

from app.core.database import db

_SELECT = (
    "SELECT i.id, i.name, i.description, i.category, i.priority, i.assigned_user_id, i.fields_json, i.tasks_json, "
    "i.requires_approval, i.is_enabled, i.sort_order, i.created_at, i.updated_at, u.email AS assigned_email "
    "FROM service_catalog_items i LEFT JOIN users u ON u.id = i.assigned_user_id"
)


def _list(value: Any) -> list[Any]:
    try:
        parsed = json.loads(value) if value else []
    except (TypeError, ValueError):
        return []
    return parsed if isinstance(parsed, list) else []


def _item(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if not row:
        return None
    record = dict(row)
    record["id"] = int(record["id"])
    record["fields"] = [field for field in _list(record.pop("fields_json", None)) if isinstance(field, dict)]
    record["tasks"] = [str(task) for task in _list(record.pop("tasks_json", None)) if str(task).strip()]
    record["requires_approval"] = bool(record.get("requires_approval"))
    record["is_enabled"] = bool(record.get("is_enabled"))
    if record.get("assigned_user_id") is not None:
        record["assigned_user_id"] = int(record["assigned_user_id"])
    return record


async def list_items(*, enabled_only: bool = False) -> list[dict[str, Any]]:
    sql = _SELECT + (" WHERE i.is_enabled = 1" if enabled_only else "") + " ORDER BY i.sort_order, i.name, i.id"
    rows = await db.fetch_all(sql)
    return [record for record in (_item(row) for row in rows or []) if record]


async def get_item(item_id: int) -> dict[str, Any] | None:
    return _item(await db.fetch_one(_SELECT + " WHERE i.id = %s", (item_id,)))


async def save_item(item_id: int | None, values: dict[str, Any]) -> int:
    params = (values["name"], values["description"], values["category"], values["priority"],
              values["assigned_user_id"], json.dumps(values["fields"]), json.dumps(values["tasks"]),
              1 if values["requires_approval"] else 0, 1 if values["is_enabled"] else 0, values["sort_order"])
    if item_id is None:
        return await db.execute_returning_lastrowid(
            "INSERT INTO service_catalog_items (name, description, category, priority, assigned_user_id, fields_json, "
            "tasks_json, requires_approval, is_enabled, sort_order) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            params,
        )
    await db.execute(
        "UPDATE service_catalog_items SET name = %s, description = %s, category = %s, priority = %s, "
        "assigned_user_id = %s, fields_json = %s, tasks_json = %s, requires_approval = %s, is_enabled = %s, "
        "sort_order = %s WHERE id = %s",
        (*params, item_id),
    )
    return item_id


async def delete_item(item_id: int) -> None:
    await db.execute("DELETE FROM service_catalog_items WHERE id = %s", (item_id,))
