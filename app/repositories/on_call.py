"""On-call rotas, overrides, escalation policies and pages (:mod:`app.services.on_call`)."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Sequence

from app.core.database import db


def _json_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    try:
        parsed = json.loads(value) if value else []
    except (TypeError, ValueError):
        return []
    return parsed if isinstance(parsed, list) else []


def _rota(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if not row:
        return None
    record = dict(row)
    record["id"] = int(record["id"])
    record["shift_days"] = int(record.get("shift_days") or 7)
    record["member_ids"] = [int(value) for value in _json_list(record.pop("member_ids_json", None))
                            if str(value).isdigit()]
    return record


async def list_rotas() -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        "SELECT id, name, timezone, handover_time, shift_days, starts_on, member_ids_json, created_at, updated_at "
        "FROM on_call_rotas ORDER BY name, id"
    )
    return [record for record in (_rota(row) for row in rows or []) if record]


async def get_rota(rota_id: int) -> dict[str, Any] | None:
    return _rota(await db.fetch_one(
        "SELECT id, name, timezone, handover_time, shift_days, starts_on, member_ids_json, created_at, updated_at "
        "FROM on_call_rotas WHERE id = %s",
        (rota_id,),
    ))


async def save_rota(rota_id: int | None, values: dict[str, Any]) -> int:
    params = (values["name"], values["timezone"], values["handover_time"], values["shift_days"], values["starts_on"],
              json.dumps(values["member_ids"]))
    if rota_id is None:
        return await db.execute_returning_lastrowid(
            "INSERT INTO on_call_rotas (name, timezone, handover_time, shift_days, starts_on, member_ids_json) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            params,
        )
    await db.execute(
        "UPDATE on_call_rotas SET name = %s, timezone = %s, handover_time = %s, shift_days = %s, starts_on = %s, "
        "member_ids_json = %s WHERE id = %s",
        (*params, rota_id),
    )
    return rota_id


async def delete_rota(rota_id: int) -> None:
    await db.execute("DELETE FROM on_call_rotas WHERE id = %s", (rota_id,))


async def list_overrides(rota_ids: Sequence[int], *, ending_after: datetime) -> list[dict[str, Any]]:
    ids = sorted({int(value) for value in rota_ids})
    if not ids:
        return []
    rows = await db.fetch_all(
        "SELECT o.id, o.rota_id, o.user_id, o.starts_at, o.ends_at, o.reason, u.email AS user_email, "
        "u.first_name, u.last_name FROM on_call_overrides o LEFT JOIN users u ON u.id = o.user_id "
        "WHERE o.ends_at > %s AND o.rota_id IN (" + ", ".join(["%s"] * len(ids)) + ") "  # nosec B608 - placeholders only
        "ORDER BY o.starts_at",
        (ending_after, *ids),
    )
    return [dict(row) for row in rows or []]


async def add_override(*, rota_id: int, user_id: int, starts_at: datetime, ends_at: datetime, reason: str | None,
                       created_by_user_id: int | None) -> int:
    return await db.execute_returning_lastrowid(
        "INSERT INTO on_call_overrides (rota_id, user_id, starts_at, ends_at, reason, created_by_user_id) "
        "VALUES (%s, %s, %s, %s, %s, %s)",
        (rota_id, user_id, starts_at, ends_at, reason, created_by_user_id),
    )


async def get_override(override_id: int) -> dict[str, Any] | None:
    row = await db.fetch_one("SELECT id, rota_id, user_id, starts_at, ends_at FROM on_call_overrides WHERE id = %s",
                             (override_id,))
    return dict(row) if row else None


async def delete_override(override_id: int) -> None:
    await db.execute("DELETE FROM on_call_overrides WHERE id = %s", (override_id,))


def _policy(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if not row:
        return None
    record = dict(row)
    record["id"] = int(record["id"])
    record["rota_id"] = int(record["rota_id"]) if record.get("rota_id") is not None else None
    record["company_id"] = int(record["company_id"]) if record.get("company_id") is not None else None
    record["priorities"] = [item for item in str(record.get("priorities") or "").split(",") if item]
    record["outside_hours_only"] = bool(record.get("outside_hours_only"))
    record["is_enabled"] = bool(record.get("is_enabled"))
    record["steps"] = [step for step in _json_list(record.pop("steps_json", None)) if isinstance(step, dict)]
    return record


_POLICY_SELECT = (
    "SELECT p.id, p.name, p.rota_id, p.company_id, p.priorities, p.outside_hours_only, p.steps_json, p.is_enabled, "
    "p.created_at, r.name AS rota_name, c.name AS company_name FROM on_call_policies p "
    "LEFT JOIN on_call_rotas r ON r.id = p.rota_id LEFT JOIN companies c ON c.id = p.company_id"
)


async def list_policies(*, enabled_only: bool = False) -> list[dict[str, Any]]:
    sql = _POLICY_SELECT + (" WHERE p.is_enabled = 1" if enabled_only else "") + " ORDER BY p.name, p.id"
    rows = await db.fetch_all(sql)
    return [record for record in (_policy(row) for row in rows or []) if record]


async def get_policy(policy_id: int) -> dict[str, Any] | None:
    return _policy(await db.fetch_one(_POLICY_SELECT + " WHERE p.id = %s", (policy_id,)))


async def save_policy(policy_id: int | None, values: dict[str, Any]) -> int:
    params = (values["name"], values["rota_id"], values["company_id"], ",".join(values["priorities"]) or None,
              1 if values["outside_hours_only"] else 0, json.dumps(values["steps"]), 1 if values["is_enabled"] else 0)
    if policy_id is None:
        return await db.execute_returning_lastrowid(
            "INSERT INTO on_call_policies (name, rota_id, company_id, priorities, outside_hours_only, steps_json, "
            "is_enabled) VALUES (%s, %s, %s, %s, %s, %s, %s)",
            params,
        )
    await db.execute(
        "UPDATE on_call_policies SET name = %s, rota_id = %s, company_id = %s, priorities = %s, "
        "outside_hours_only = %s, steps_json = %s, is_enabled = %s WHERE id = %s",
        (*params, policy_id),
    )
    return policy_id


async def delete_policy(policy_id: int) -> None:
    await db.execute("DELETE FROM on_call_policies WHERE id = %s", (policy_id,))


async def candidate_tickets(created_after: datetime) -> list[dict[str, Any]]:
    """Open tickets raised since ``created_after`` that could need paging."""

    rows = await db.fetch_all(
        "SELECT t.id, t.ticket_number, t.subject, t.company_id, t.priority, t.status, t.created_at, "
        "c.name AS company_name FROM tickets t LEFT JOIN companies c ON c.id = t.company_id "
        "WHERE t.created_at >= %s AND LOWER(COALESCE(t.status, '')) NOT IN ('closed', 'resolved') "
        "ORDER BY t.created_at",
        (created_after,),
    )
    return [dict(row) for row in rows or []]


async def page_ticket_ids(policy_id: int) -> set[int]:
    rows = await db.fetch_all("SELECT ticket_id FROM on_call_pages WHERE policy_id = %s", (policy_id,))
    return {int(row["ticket_id"]) for row in rows or []}


async def create_page(*, policy_id: int, ticket_id: int, now: datetime, paged_user_ids: list[int]) -> int:
    return await db.execute_returning_lastrowid(
        "INSERT INTO on_call_pages (policy_id, ticket_id, step_index, started_at, last_paged_at, paged_user_ids) "
        "VALUES (%s, %s, 0, %s, %s, %s)",
        (policy_id, ticket_id, now, now, json.dumps(paged_user_ids)),
    )


async def list_open_pages() -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        "SELECT g.id, g.policy_id, g.ticket_id, g.step_index, g.started_at, g.last_paged_at, g.paged_user_ids, "
        "g.status, t.ticket_number, t.subject, t.status AS ticket_status, t.company_id, c.name AS company_name, "
        "p.name AS policy_name FROM on_call_pages g JOIN tickets t ON t.id = g.ticket_id "
        "JOIN on_call_policies p ON p.id = g.policy_id LEFT JOIN companies c ON c.id = t.company_id "
        "WHERE g.status = 'open' ORDER BY g.started_at"
    )
    pages = []
    for row in rows or []:
        page = dict(row)
        page["paged_user_ids"] = [int(value) for value in _json_list(page.get("paged_user_ids")) if str(value).isdigit()]
        pages.append(page)
    return pages


async def get_page(page_id: int) -> dict[str, Any] | None:
    row = await db.fetch_one("SELECT id, policy_id, ticket_id, status FROM on_call_pages WHERE id = %s", (page_id,))
    return dict(row) if row else None


async def advance_page(page_id: int, *, step_index: int, now: datetime, paged_user_ids: list[int]) -> None:
    await db.execute(
        "UPDATE on_call_pages SET step_index = %s, last_paged_at = %s, paged_user_ids = %s "
        "WHERE id = %s AND status = 'open'",
        (step_index, now, json.dumps(paged_user_ids), page_id),
    )


async def close_page(page_id: int, *, status: str, now: datetime, user_id: int | None = None) -> None:
    await db.execute(
        "UPDATE on_call_pages SET status = %s, acknowledged_at = %s, acknowledged_by_user_id = %s "
        "WHERE id = %s AND status = 'open'",
        (status, now, user_id, page_id),
    )


async def responders_since(ticket_id: int, since: datetime) -> list[int]:
    """Users who replied to or noted on the ticket since ``since``."""

    rows = await db.fetch_all(
        "SELECT DISTINCT author_id FROM ticket_replies WHERE ticket_id = %s AND created_at >= %s "
        "AND author_id IS NOT NULL",
        (ticket_id, since),
    )
    return [int(row["author_id"]) for row in rows or []]
