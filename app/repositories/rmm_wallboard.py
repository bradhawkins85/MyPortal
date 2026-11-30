"""RMM NOC wallboard data and kiosk links (:mod:`app.services.rmm_wallboard`)."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Sequence

from app.core.database import db

_LIMIT = 100
# The only columns the company filter is applied to.
_COMPANY_COLUMNS = {"agent": " AND g.company_id IN (", "ticket": " AND t.company_id IN ("}


def _company_filter(column: str, company_ids: Sequence[int] | None) -> tuple[str, tuple[Any, ...]]:
    """`` AND <column> IN (...)`` for the companies shown, or nothing for every company."""

    prefix = _COMPANY_COLUMNS[column]
    if company_ids is None:
        return "", ()
    ids = tuple(sorted({int(value) for value in company_ids})) or (0,)
    return prefix + ", ".join(["%s"] * len(ids)) + ")", ids


async def failing_checks(company_ids: Sequence[int] | None) -> list[dict[str, Any]]:
    where, params = _company_filter("agent", company_ids)
    rows = await db.fetch_all(
        "SELECT s.check_id, s.agent_id, s.value_text, s.problem_since, s.changed_at, s.ticket_id, "
        "c.name AS check_name, c.check_type, g.hostname, g.company_id, a.id AS asset_id, a.name AS asset_name, "
        "co.name AS company_name FROM rmm_check_states s "
        "JOIN rmm_checks c ON c.id = s.check_id JOIN rmm_agents g ON g.id = s.agent_id "
        "LEFT JOIN assets a ON a.id = g.asset_id LEFT JOIN companies co ON co.id = g.company_id "
        "WHERE s.status = 'failing' AND g.status = 'active'" + where  # nosec B608 - placeholders only
        + " ORDER BY s.changed_at DESC LIMIT %s",
        (*params, _LIMIT),
    )
    return [dict(row) for row in rows or []]


async def recently_offline(company_ids: Sequence[int] | None, *, offline_before: datetime,
                           seen_after: datetime) -> list[dict[str, Any]]:
    where, params = _company_filter("agent", company_ids)
    rows = await db.fetch_all(
        "SELECT g.id AS agent_id, g.hostname, g.os, g.last_seen_utc, g.company_id, a.id AS asset_id, "
        "a.name AS asset_name, co.name AS company_name FROM rmm_agents g "
        "LEFT JOIN assets a ON a.id = g.asset_id LEFT JOIN companies co ON co.id = g.company_id "
        "WHERE g.status = 'active' AND g.last_seen_utc < %s AND g.last_seen_utc >= %s" + where  # nosec B608
        + " ORDER BY g.last_seen_utc DESC LIMIT %s",
        (offline_before, seen_after, *params, _LIMIT),
    )
    return [dict(row) for row in rows or []]


async def agent_counts(company_ids: Sequence[int] | None, *, online_after: datetime) -> dict[str, int]:
    where, params = _company_filter("agent", company_ids)
    row = await db.fetch_one(
        "SELECT COUNT(*) AS total, SUM(CASE WHEN g.last_seen_utc >= %s THEN 1 ELSE 0 END) AS online "
        "FROM rmm_agents g WHERE g.status = 'active'" + where,  # nosec B608 - placeholders only
        (online_after, *params),
    )
    return {"total": int((row or {}).get("total") or 0), "online": int((row or {}).get("online") or 0)}


async def open_sla_ticket_ids(company_ids: Sequence[int] | None) -> list[int]:
    where, params = _company_filter("ticket", company_ids)
    rows = await db.fetch_all(
        "SELECT DISTINCT t.id FROM tickets t JOIN company_sla_templates cst ON cst.company_id = t.company_id "
        "JOIN sla_templates s ON s.id = cst.template_id AND s.enabled = 1 "
        "JOIN sla_template_targets target ON target.template_id = s.id "
        "AND LOWER(target.priority) = LOWER(COALESCE(t.priority, 'normal')) "
        "WHERE LOWER(COALESCE(t.status, '')) NOT IN ('closed', 'resolved')" + where,  # nosec B608
        params,
    )
    return [int(row["id"]) for row in rows or []]


async def tickets(ticket_ids: Sequence[int]) -> dict[int, dict[str, Any]]:
    ids = sorted({int(value) for value in ticket_ids})
    if not ids:
        return {}
    rows = await db.fetch_all(
        "SELECT t.id, t.ticket_number, t.subject, t.priority, t.status, t.company_id, co.name AS company_name, "
        "u.email AS assigned_email FROM tickets t LEFT JOIN companies co ON co.id = t.company_id "
        "LEFT JOIN users u ON u.id = t.assigned_user_id "
        "WHERE t.id IN (" + ", ".join(["%s"] * len(ids)) + ")",  # nosec B608 - placeholders only
        tuple(ids),
    )
    return {int(row["id"]): dict(row) for row in rows or []}


# --------------------------------------------------------------------------- #
# Kiosk links
# --------------------------------------------------------------------------- #

_LINK_SELECT = (
    "SELECT l.id, l.name, l.company_id, l.created_by_user_id, l.created_at, l.last_used_at, l.revoked_at, "
    "co.name AS company_name FROM rmm_wallboard_links l LEFT JOIN companies co ON co.id = l.company_id"
)


async def list_links() -> list[dict[str, Any]]:
    rows = await db.fetch_all(_LINK_SELECT + " ORDER BY l.revoked_at IS NOT NULL, l.created_at DESC, l.id DESC")
    return [dict(row) for row in rows or []]


async def get_link(link_id: int) -> dict[str, Any] | None:
    row = await db.fetch_one(_LINK_SELECT + " WHERE l.id = %s", (link_id,))
    return dict(row) if row else None


async def find_link(token_hash: str) -> dict[str, Any] | None:
    row = await db.fetch_one(_LINK_SELECT + " WHERE l.token_hash = %s AND l.revoked_at IS NULL", (token_hash,))
    return dict(row) if row else None


async def create_link(*, name: str, company_id: int | None, token_hash: str, user_id: int | None) -> int:
    return await db.execute_returning_lastrowid(
        "INSERT INTO rmm_wallboard_links (name, company_id, token_hash, created_by_user_id) VALUES (%s, %s, %s, %s)",
        (name, company_id, token_hash, user_id),
    )


async def revoke_link(link_id: int, when: datetime) -> None:
    await db.execute("UPDATE rmm_wallboard_links SET revoked_at = %s WHERE id = %s AND revoked_at IS NULL",
                     (when, link_id))


async def touch_link(link_id: int, when: datetime) -> None:
    await db.execute("UPDATE rmm_wallboard_links SET last_used_at = %s WHERE id = %s", (when, link_id))
