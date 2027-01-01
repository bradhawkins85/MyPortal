"""What each RMM rule last did, kept apart per company and device.

Event log rules, script result rules, checks and health check remediations can
apply to every company. Their own rows hold one count and one summary for all
of them ("Raised ticket #12 for PC-01"), so only code working across companies
may show those. Pages for a company or a device read this table instead, through
:func:`for_company` and :func:`for_device`.

``agent_id`` 0 (:data:`COMPANY_ROW`) holds the company's own total and latest
summary; the other rows hold one device's.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

from app.core.database import db

EVENT_LOG_RULE = "event_log"
SCRIPT_RESULT_RULE = "script_result"
CHECK = "check"
REMEDIATION = "remediation"
COMPANY_ROW = 0
SUMMARY_LENGTH = 512

# The fields of each kind's rows that hold (count, last time, summary).
_FIELDS: dict[str, tuple[str | None, str, str]] = {
    EVENT_LOG_RULE: ("match_count", "last_matched_at", "last_run_summary"),
    SCRIPT_RESULT_RULE: ("match_count", "last_matched_at", "last_run_summary"),
    CHECK: (None, "last_failed_at", "last_summary"),
    REMEDIATION: ("run_count", "last_run_at", "last_summary"),
}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def record(kind: str, rule_id: int, agent: Mapping[str, Any], *, count: int = 0, matched: bool = False,
                 summary: str | None = None) -> None:
    """Add what a rule did on ``agent`` to its company's row and its own.

    ``matched`` moves the last time on. ``agent`` only needs a ``company_id``;
    without an ``id`` just the company's row is kept."""

    if agent.get("company_id") is None:
        return
    if db.is_sqlite():
        sql = (
            "INSERT INTO rmm_rule_outcomes (rule_kind, company_id, agent_id, rule_id, match_count, last_matched_at, "
            "summary) VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(rule_kind, company_id, agent_id, rule_id) DO UPDATE SET "
            "match_count = match_count + excluded.match_count, "
            "last_matched_at = COALESCE(excluded.last_matched_at, last_matched_at), "
            "summary = COALESCE(excluded.summary, summary)"
        )
    else:
        sql = (
            "INSERT INTO rmm_rule_outcomes (rule_kind, company_id, agent_id, rule_id, match_count, last_matched_at, "
            "summary) VALUES (%s, %s, %s, %s, %s, %s, %s) "
            "ON DUPLICATE KEY UPDATE "
            "match_count = match_count + VALUES(match_count), "
            "last_matched_at = COALESCE(VALUES(last_matched_at), last_matched_at), "
            "summary = COALESCE(VALUES(summary), summary)"
        )
    company_id = int(agent["company_id"])
    values = (int(rule_id), int(count), _utcnow() if matched else None,
              summary[:SUMMARY_LENGTH] if summary is not None else None)
    await db.execute(sql, (kind, company_id, COMPANY_ROW, *values))
    if agent.get("id") is not None:
        await db.execute(sql, (kind, company_id, int(agent["id"]), *values))


async def _rows(kind: str, company_id: int, agent_id: int) -> dict[int, dict[str, Any]]:
    rows = await db.fetch_all(
        "SELECT rule_id, match_count, last_matched_at, summary FROM rmm_rule_outcomes "
        "WHERE rule_kind = %s AND company_id = %s AND agent_id = %s",
        (kind, int(company_id), int(agent_id)),
    )
    return {int(row["rule_id"]): dict(row) for row in rows or []}


def _with(kind: str, rule: dict[str, Any], row: Mapping[str, Any] | None) -> dict[str, Any]:
    count_field, time_field, summary_field = _FIELDS[kind]
    row = row or {}
    shown = {**rule, time_field: row.get("last_matched_at"), summary_field: row.get("summary")}
    if count_field:
        shown[count_field] = int(row.get("match_count") or 0)
    return shown


def without(kind: str, rules: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """The rules with the outcome every company shares taken out."""

    return [_with(kind, rule, None) for rule in rules]


async def for_company(kind: str, rules: list[dict[str, Any]], company_id: int) -> list[dict[str, Any]]:
    """The rules with what each last did for one company."""

    if not rules:
        return []
    rows = await _rows(kind, company_id, COMPANY_ROW)
    return [_with(kind, rule, rows.get(int(rule["id"]))) for rule in rules]


async def for_device(kind: str, rules: list[dict[str, Any]], company_id: int,
                     agent_id: int | None) -> list[dict[str, Any]]:
    """The rules reaching one device with what each last did on it.

    A rule for just that device needs no agent: its company's row is the device's."""

    if not rules:
        return []
    device = await _rows(kind, company_id, agent_id) if agent_id else {}
    company = (await _rows(kind, company_id, COMPANY_ROW)
               if any(rule.get("asset_id") is not None for rule in rules) else {})
    return [_with(kind, rule, (company if rule.get("asset_id") is not None else device).get(int(rule["id"])))
            for rule in rules]


async def delete_rule(kind: str, rule_id: int) -> None:
    await db.execute("DELETE FROM rmm_rule_outcomes WHERE rule_kind = %s AND rule_id = %s", (kind, int(rule_id)))
