"""Persistence for personal and company dashboard layouts."""

from __future__ import annotations

import json
from typing import Any

from app.core.database import db

PERSONAL_KEY = "dashboard:layout:v2"


async def get_personal(user_id: int) -> Any:
    from app.repositories import user_preferences

    return await user_preferences.get_preference(user_id, PERSONAL_KEY)


async def set_personal(user_id: int, layout: dict[str, Any]) -> None:
    from app.repositories import user_preferences

    await user_preferences.set_preference(user_id, PERSONAL_KEY, layout)


async def delete_personal(user_id: int) -> None:
    from app.repositories import user_preferences

    await user_preferences.delete_preference(user_id, PERSONAL_KEY)


async def get_company(company_id: int) -> Any:
    row = await db.fetch_one(
        "SELECT layout_json FROM company_dashboard_layouts WHERE company_id = ?",
        (int(company_id),),
    )
    if not row:
        return None
    value = row.get("layout_json")
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return None
    return value


async def set_company(company_id: int, layout: dict[str, Any], updated_by: int) -> None:
    payload = json.dumps(layout, separators=(",", ":"), ensure_ascii=False)
    if db.is_sqlite():
        sql = """INSERT INTO company_dashboard_layouts(company_id, layout_json, updated_by)
                 VALUES (?, ?, ?) ON CONFLICT(company_id) DO UPDATE SET
                 layout_json=excluded.layout_json, updated_by=excluded.updated_by,
                 updated_at=datetime('now')"""
    else:
        sql = """INSERT INTO company_dashboard_layouts(company_id, layout_json, updated_by)
                 VALUES (%s, %s, %s) ON DUPLICATE KEY UPDATE
                 layout_json=VALUES(layout_json), updated_by=VALUES(updated_by),
                 updated_at=CURRENT_TIMESTAMP"""
    await db.execute(sql, (int(company_id), payload, int(updated_by)))


def _decode_layout(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8")
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return None
    return value


def _library_row(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if not row:
        return None
    item = dict(row)
    item["id"] = int(item["id"])
    item["is_default"] = bool(item.get("is_default"))
    if "assigned_count" in item:
        item["assigned_count"] = int(item.get("assigned_count") or 0)
    if "layout_json" in item:
        item["layout"] = _decode_layout(item.pop("layout_json"))
    for key in ("created_at", "updated_at"):
        value = item.get(key)
        if value is not None and not isinstance(value, str):
            item[key] = value.isoformat()
    return item


async def list_library() -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        """SELECT l.id, l.name, l.description, l.layout_json, l.is_default,
                  l.created_at, l.updated_at,
                  (SELECT COUNT(*) FROM company_dashboard_assignments a
                    WHERE a.layout_id = l.id) AS assigned_count
           FROM dashboard_layout_library l
           ORDER BY l.is_default DESC, l.name ASC, l.id ASC"""
    )
    return [_library_row(row) for row in rows or []]


async def get_library(layout_id: int) -> dict[str, Any] | None:
    row = await db.fetch_one(
        """SELECT id, name, description, layout_json, is_default, created_at, updated_at
           FROM dashboard_layout_library WHERE id = ?""",
        (int(layout_id),),
    )
    return _library_row(row)


async def get_default_library() -> dict[str, Any] | None:
    row = await db.fetch_one(
        """SELECT id, name, description, layout_json, is_default, created_at, updated_at
           FROM dashboard_layout_library WHERE is_default = 1
           ORDER BY id ASC LIMIT 1"""
    )
    return _library_row(row)


async def create_library(
    name: str, description: str | None, layout: dict[str, Any], user_id: int
) -> int:
    payload = json.dumps(layout, separators=(",", ":"), ensure_ascii=False)
    return int(
        await db.execute_returning_lastrowid(
            """INSERT INTO dashboard_layout_library
               (name, description, layout_json, is_default, created_by, updated_by)
               VALUES (?, ?, ?, 0, ?, ?)""",
            (name, description, payload, int(user_id), int(user_id)),
        )
    )


async def update_library(
    layout_id: int,
    name: str,
    description: str | None,
    layout: dict[str, Any],
    user_id: int,
) -> None:
    payload = json.dumps(layout, separators=(",", ":"), ensure_ascii=False)
    await db.execute(
        """UPDATE dashboard_layout_library
           SET name = ?, description = ?, layout_json = ?, updated_by = ?,
               updated_at = CURRENT_TIMESTAMP
           WHERE id = ?""",
        (name, description, payload, int(user_id), int(layout_id)),
    )


async def delete_library(layout_id: int) -> None:
    await db.execute(
        "DELETE FROM company_dashboard_assignments WHERE layout_id = ?",
        (int(layout_id),),
    )
    await db.execute(
        "DELETE FROM dashboard_layout_library WHERE id = ?", (int(layout_id),)
    )


async def set_default_library(layout_id: int | None) -> None:
    """Flag one library layout as the default, clearing every other flag.

    A single statement keeps exactly one (or no) default at all times.
    """
    if layout_id is None:
        await db.execute(
            "UPDATE dashboard_layout_library SET is_default = 0 WHERE is_default = 1"
        )
        return
    await db.execute(
        """UPDATE dashboard_layout_library
           SET is_default = CASE WHEN id = ? THEN 1 ELSE 0 END""",
        (int(layout_id),),
    )


async def get_company_assignment(company_id: int) -> dict[str, Any] | None:
    row = await db.fetch_one(
        """SELECT l.id, l.name, l.description, l.layout_json, l.is_default,
                  l.created_at, l.updated_at
           FROM company_dashboard_assignments a
           JOIN dashboard_layout_library l ON l.id = a.layout_id
           WHERE a.company_id = ?""",
        (int(company_id),),
    )
    return _library_row(row)


async def list_assigned_company_ids(layout_id: int) -> list[int]:
    rows = await db.fetch_all(
        "SELECT company_id FROM company_dashboard_assignments WHERE layout_id = ?",
        (int(layout_id),),
    )
    return sorted(int(row["company_id"]) for row in rows or [])


async def list_assignments() -> dict[int, int]:
    rows = await db.fetch_all(
        "SELECT company_id, layout_id FROM company_dashboard_assignments"
    )
    return {int(row["company_id"]): int(row["layout_id"]) for row in rows or []}


async def assign_companies(
    layout_id: int, company_ids: list[int], user_id: int
) -> None:
    """Make ``company_ids`` exactly the companies using ``layout_id``.

    Companies listed here move from any other layout to this one; companies
    previously on this layout but not listed fall back to the default.
    """
    wanted = sorted({int(company_id) for company_id in company_ids})
    if wanted:
        placeholders = ", ".join(["?"] * len(wanted))
        await db.execute(
            "DELETE FROM company_dashboard_assignments WHERE layout_id = ?"
            " AND company_id NOT IN (" + placeholders + ")",
            (int(layout_id), *wanted),
        )
        await db.execute(
            "DELETE FROM company_dashboard_assignments WHERE company_id IN ("
            + placeholders
            + ") AND layout_id <> ?",
            (*wanted, int(layout_id)),
        )
        existing = set(await list_assigned_company_ids(layout_id))
        for company_id in wanted:
            if company_id in existing:
                continue
            await db.execute(
                """INSERT INTO company_dashboard_assignments
                   (company_id, layout_id, assigned_by) VALUES (?, ?, ?)""",
                (company_id, int(layout_id), int(user_id)),
            )
    else:
        await db.execute(
            "DELETE FROM company_dashboard_assignments WHERE layout_id = ?",
            (int(layout_id),),
        )
