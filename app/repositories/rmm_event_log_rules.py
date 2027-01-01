"""Storage for event log rules (:mod:`app.services.rmm_event_log_rules`)."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Mapping

from app.core.database import db
from app.repositories import rmm_rule_outcomes as outcomes

_SELECT = (
    "SELECT r.id, r.name, r.company_id, r.asset_id, r.action, r.target_rules_json, r.conditions_json, r.script_id, "
    "r.entries_encrypted, r.inputs_json, r.timeout_seconds, r.cooldown_minutes, r.is_enabled, r.match_count, "
    "r.last_matched_at, r.last_run_summary, r.created_by_user_id, r.updated_by_user_id, r.created_at, "
    "r.updated_at, r.schedule_mode, r.delay_minutes, r.run_time, r.schedule_timezone, r.actions_json, "
    "r.platforms, s.name AS script_name, s.path AS script_path, s.is_active AS script_active, "
    "a.name AS asset_name, c.name AS company_name "
    "FROM rmm_event_log_rules r "
    "LEFT JOIN rmm_scripts s ON s.id = r.script_id "
    "LEFT JOIN assets a ON a.id = r.asset_id "
    "LEFT JOIN companies c ON c.id = r.company_id "
)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _decode_json(value: Any, default: Any) -> Any:
    if value is None or value == "":
        return default
    if isinstance(value, (list, dict)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError, RecursionError):
        return default


def _rule_row(row: dict[str, Any] | None, *, with_secrets: bool = False) -> dict[str, Any] | None:
    if not row:
        return None
    rule = dict(row)
    rule["conditions"] = _decode_json(rule.pop("conditions_json", None), [])
    rule["inputs"] = _decode_json(rule.pop("inputs_json", None), [])
    raw_rules = rule.pop("target_rules_json", None)
    rule["target_rules"] = None if raw_rules is None else (_decode_json(raw_rules, {}) or {})
    rule["is_enabled"] = bool(rule.get("is_enabled"))
    rule["platforms"] = [name for name in str(rule.get("platforms") or "windows").split(",") if name]
    # The ordered actions (app.services.rmm_action_steps); None keeps the older single action.
    raw_actions = rule.pop("actions_json", None)
    actions = None if raw_actions is None else _decode_json(raw_actions, [])
    rule["actions"] = actions if isinstance(actions, list) or actions is None else []
    if not with_secrets:
        rule.pop("entries_encrypted", None)
        if rule["actions"]:
            rule["actions"] = [{key: value for key, value in step.items() if key != "entries_encrypted"}
                               if isinstance(step, dict) else step for step in rule["actions"]]
    return rule


async def get_rule(rule_id: int, *, with_secrets: bool = False) -> dict[str, Any] | None:
    row = await db.fetch_one(_SELECT + "WHERE r.id = %s", (rule_id,))
    return _rule_row(row, with_secrets=with_secrets)


async def list_rules_for_company(company_id: int) -> list[dict[str, Any]]:
    """Every-company rules, then the company's own and its devices' rules, each
    with what it last did for this company only."""

    rows = await db.fetch_all(
        _SELECT + "WHERE r.company_id IS NULL OR r.company_id = %s "
        "ORDER BY CASE WHEN r.company_id IS NULL THEN 0 WHEN r.asset_id IS NULL THEN 1 ELSE 2 END, r.name, r.id",
        (company_id,),
    )
    return await outcomes.for_company(outcomes.EVENT_LOG_RULE, [_rule_row(row) for row in rows or []], company_id)


async def list_rules_for_device(company_id: int | None, asset_id: int | None, *, enabled_only: bool = False,
                                with_secrets: bool = False) -> list[dict[str, Any]]:
    """Rules that apply to one device: every-company, its company's and its own.

    What they last did is left out, as it may have been on another device; use
    :func:`app.repositories.rmm_rule_outcomes.for_device` to show it."""

    clauses = ["(r.company_id IS NULL AND r.asset_id IS NULL)"]
    params: list[Any] = []
    if company_id is not None:
        clauses.append("(r.company_id = %s AND r.asset_id IS NULL)")
        params.append(company_id)
    if asset_id is not None:
        clauses.append("r.asset_id = %s")
        params.append(asset_id)
    sql = _SELECT + "WHERE (" + " OR ".join(clauses) + ")"  # nosec B608 - fixed clauses, bound values
    if enabled_only:
        sql += " AND r.is_enabled = 1"
    sql += " ORDER BY r.id"
    rows = await db.fetch_all(sql, tuple(params))
    return outcomes.without(outcomes.EVENT_LOG_RULE,
                            [_rule_row(row, with_secrets=with_secrets) for row in rows or []])


def _schedule_values(values: dict[str, Any]) -> tuple[Any, Any, Any, Any, Any]:
    return (values.get("schedule_mode"), values.get("delay_minutes"), values.get("run_time"),
            values.get("schedule_timezone"),
            json.dumps(values["actions"]) if values.get("actions") is not None else None)


async def create_rule(values: dict[str, Any]) -> int:
    now = _utcnow()
    return await db.execute_returning_lastrowid(
        "INSERT INTO rmm_event_log_rules (name, company_id, asset_id, action, target_rules_json, conditions_json, script_id, "
        "entries_encrypted, inputs_json, timeout_seconds, cooldown_minutes, is_enabled, schedule_mode, delay_minutes, "
        "run_time, schedule_timezone, actions_json, platforms, created_by_user_id, updated_by_user_id, created_at, updated_at) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (
            values["name"], values["company_id"], values["asset_id"], values["action"],
            json.dumps(values["target_rules"]) if values.get("target_rules") is not None else None,
            json.dumps(values["conditions"]), values["script_id"], values["entries_encrypted"],
            json.dumps(values["inputs"]), values["timeout_seconds"], values["cooldown_minutes"],
            1 if values["is_enabled"] else 0, *_schedule_values(values), ",".join(values["platforms"]),
            values["user_id"], values["user_id"], now, now,
        ),
    )


async def update_rule(rule_id: int, values: dict[str, Any]) -> None:
    await db.execute(
        "UPDATE rmm_event_log_rules SET name = %s, company_id = %s, asset_id = %s, action = %s, "
        "target_rules_json = %s, conditions_json = %s, script_id = %s, entries_encrypted = %s, inputs_json = %s, timeout_seconds = %s, "
        "cooldown_minutes = %s, is_enabled = %s, schedule_mode = %s, delay_minutes = %s, run_time = %s, "
        "schedule_timezone = %s, actions_json = %s, platforms = %s, updated_by_user_id = %s, updated_at = %s WHERE id = %s",
        (
            values["name"], values["company_id"], values["asset_id"], values["action"],
            json.dumps(values["target_rules"]) if values.get("target_rules") is not None else None,
            json.dumps(values["conditions"]), values["script_id"], values["entries_encrypted"],
            json.dumps(values["inputs"]), values["timeout_seconds"], values["cooldown_minutes"],
            1 if values["is_enabled"] else 0, *_schedule_values(values), ",".join(values["platforms"]),
            values["user_id"], _utcnow(), rule_id,
        ),
    )


async def set_rule_enabled(rule_id: int, enabled: bool, user_id: int | None) -> None:
    await db.execute(
        "UPDATE rmm_event_log_rules SET is_enabled = %s, updated_by_user_id = %s, updated_at = %s WHERE id = %s",
        (1 if enabled else 0, user_id, _utcnow(), rule_id),
    )


async def delete_rule(rule_id: int) -> None:
    await db.execute("DELETE FROM rmm_event_log_rule_triggers WHERE rule_id = %s", (rule_id,))
    await db.execute("DELETE FROM rmm_event_log_rule_tickets WHERE rule_id = %s", (rule_id,))
    await db.execute("DELETE FROM rmm_event_log_rule_pending WHERE rule_id = %s", (rule_id,))
    await db.execute("DELETE FROM rmm_event_log_rule_action_schedules WHERE rule_id = %s", (rule_id,))
    await outcomes.delete_rule(outcomes.EVENT_LOG_RULE, rule_id)
    await db.execute("DELETE FROM rmm_event_log_rules WHERE id = %s", (rule_id,))


async def record_matches(rule_id: int, count: int, *, agent: Mapping[str, Any] | None,
                         summary: str | None = None) -> None:
    """Count matches and keep what the rule did, for ``agent``'s company and device
    and on the rule itself (every company together). ``agent`` is None when the
    caller records each company's share itself."""

    now = _utcnow()
    if agent is not None:
        await outcomes.record(outcomes.EVENT_LOG_RULE, rule_id, agent, count=count, matched=True, summary=summary)
    if summary is None:
        await db.execute(
            "UPDATE rmm_event_log_rules SET match_count = match_count + %s, last_matched_at = %s WHERE id = %s",
            (count, now, rule_id),
        )
        return
    await db.execute(
        "UPDATE rmm_event_log_rules SET match_count = match_count + %s, last_matched_at = %s, "
        "last_run_summary = %s WHERE id = %s",
        (count, now, summary[:512], rule_id),
    )


async def last_triggered(rule_id: int, agent_id: int) -> datetime | None:
    row = await db.fetch_one(
        "SELECT last_triggered_at FROM rmm_event_log_rule_triggers WHERE rule_id = %s AND agent_id = %s",
        (rule_id, agent_id),
    )
    value = row.get("last_triggered_at") if row else None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    return value


async def record_trigger(rule_id: int, agent_id: int, run_id: int | None) -> None:
    now = _utcnow()
    existing = await db.fetch_one(
        "SELECT rule_id FROM rmm_event_log_rule_triggers WHERE rule_id = %s AND agent_id = %s", (rule_id, agent_id)
    )
    if existing:
        await db.execute(
            "UPDATE rmm_event_log_rule_triggers SET last_run_id = %s, last_triggered_at = %s "
            "WHERE rule_id = %s AND agent_id = %s",
            (run_id, now, rule_id, agent_id),
        )
        return
    await db.execute(
        "INSERT INTO rmm_event_log_rule_triggers (rule_id, agent_id, last_run_id, last_triggered_at) "
        "VALUES (%s, %s, %s, %s)",
        (rule_id, agent_id, run_id, now),
    )


async def get_rule_ticket(rule_id: int, agent_id: int) -> int | None:
    """The ticket a create-ticket rule last raised for a device."""

    row = await db.fetch_one(
        "SELECT ticket_id FROM rmm_event_log_rule_tickets WHERE rule_id = %s AND agent_id = %s", (rule_id, agent_id)
    )
    return int(row["ticket_id"]) if row and row.get("ticket_id") is not None else None


async def set_rule_ticket(rule_id: int, agent_id: int, ticket_id: int) -> None:
    now = _utcnow()
    existing = await get_rule_ticket(rule_id, agent_id)
    if existing is not None:
        await db.execute(
            "UPDATE rmm_event_log_rule_tickets SET ticket_id = %s, updated_at = %s WHERE rule_id = %s AND agent_id = %s",
            (ticket_id, now, rule_id, agent_id),
        )
        return
    await db.execute(
        "INSERT INTO rmm_event_log_rule_tickets (rule_id, agent_id, ticket_id, created_at, updated_at) "
        "VALUES (%s, %s, %s, %s, %s)",
        (rule_id, agent_id, ticket_id, now, now),
    )


async def get_pending(rule_id: int, agent_id: int, action_key: str | None = None) -> dict[str, Any] | None:
    """The scheduled run waiting for one of a rule's scripts on a device.

    ``action_key`` names the action; None reads the single run an earlier
    release scheduled for the rule."""

    if action_key is None:
        return await db.fetch_one(
            "SELECT rule_id, agent_id, run_at, event_encrypted, created_at FROM rmm_event_log_rule_pending "
            "WHERE rule_id = %s AND agent_id = %s",
            (rule_id, agent_id),
        )
    return await db.fetch_one(
        "SELECT rule_id, agent_id, action_key, run_at, event_encrypted, created_at "
        "FROM rmm_event_log_rule_action_schedules WHERE rule_id = %s AND agent_id = %s AND action_key = %s",
        (rule_id, agent_id, action_key),
    )


async def add_pending(rule_id: int, agent_id: int, run_at: datetime, event_encrypted: str | None,
                      action_key: str | None = None) -> None:
    if action_key is None:
        await db.execute(
            "INSERT INTO rmm_event_log_rule_pending (rule_id, agent_id, run_at, event_encrypted, created_at) "
            "VALUES (%s, %s, %s, %s, %s)",
            (rule_id, agent_id, run_at, event_encrypted, _utcnow()),
        )
        return
    await db.execute(
        "INSERT INTO rmm_event_log_rule_action_schedules (rule_id, agent_id, action_key, run_at, event_encrypted, "
        "created_at) VALUES (%s, %s, %s, %s, %s, %s)",
        (rule_id, agent_id, action_key, run_at, event_encrypted, _utcnow()),
    )


async def due_pending(now: datetime, limit: int = 100) -> list[dict[str, Any]]:
    """Scheduled runs due by ``now``; ``action_key`` is None for those an earlier release scheduled."""

    legacy = await db.fetch_all(
        "SELECT rule_id, agent_id, run_at, event_encrypted FROM rmm_event_log_rule_pending "
        "WHERE run_at <= %s ORDER BY run_at LIMIT %s",
        (now, int(limit)),
    )
    listed = await db.fetch_all(
        "SELECT rule_id, agent_id, action_key, run_at, event_encrypted FROM rmm_event_log_rule_action_schedules "
        "WHERE run_at <= %s ORDER BY run_at LIMIT %s",
        (now, int(limit)),
    )
    due = [{**dict(row), "action_key": None} for row in legacy or []] + [dict(row) for row in listed or []]
    due.sort(key=lambda row: str(row.get("run_at") or ""))
    return due[: int(limit)]


async def claim_pending(rule_id: int, agent_id: int, action_key: str | None = None) -> bool:
    """Remove a pending run; only the instance that removes it runs it."""

    if action_key is None:
        count = await db.execute_rowcount(
            "DELETE FROM rmm_event_log_rule_pending WHERE rule_id = %s AND agent_id = %s", (rule_id, agent_id)
        )
    else:
        count = await db.execute_rowcount(
            "DELETE FROM rmm_event_log_rule_action_schedules WHERE rule_id = %s AND agent_id = %s AND action_key = %s",
            (rule_id, agent_id, action_key),
        )
    return count > 0


async def list_pending_for_rules(rule_ids: list[int], *, company_id: int) -> dict[int, list[dict[str, Any]]]:
    """The runs waiting on the company's devices for each rule."""

    if not rule_ids:
        return {}
    placeholders = ", ".join(["%s"] * len(rule_ids))
    params = (*(int(rule_id) for rule_id in rule_ids), int(company_id))
    # Only "%s" placeholders are interpolated; the ids are bound parameters.
    rows = await db.fetch_all(
        "SELECT p.rule_id, p.agent_id, p.run_at FROM rmm_event_log_rule_pending p "  # nosec B608
        "JOIN rmm_agents g ON g.id = p.agent_id WHERE p.rule_id IN (" + placeholders + ") AND g.company_id = %s "
        "UNION ALL SELECT x.rule_id, x.agent_id, x.run_at FROM rmm_event_log_rule_action_schedules x "
        "JOIN rmm_agents g ON g.id = x.agent_id WHERE x.rule_id IN (" + placeholders + ") AND g.company_id = %s",
        params + params,
    )
    pending: dict[int, list[dict[str, Any]]] = {}
    for row in sorted(rows or [], key=lambda item: str(item.get("run_at") or "")):
        pending.setdefault(int(row["rule_id"]), []).append(dict(row))
    return pending


async def set_summary(rule_id: int, summary: str, *, agent: Mapping[str, Any]) -> None:
    await outcomes.record(outcomes.EVENT_LOG_RULE, rule_id, agent, summary=summary)
    await db.execute(
        "UPDATE rmm_event_log_rules SET last_run_summary = %s WHERE id = %s", (summary[:512], rule_id)
    )
