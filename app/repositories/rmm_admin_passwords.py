"""Storage for local administrator passwords (:mod:`app.services.rmm_admin_passwords`).

No password is stored here: an account names a credential vault secret and the
version of it the device uses."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from app.core.database import db

DEFAULTS = {"is_enabled": False, "account_kind": "managed", "account_name": "MyPortalAdmin", "change_days": 30,
            "after_view_hours": 8, "include_servers": False}


async def any_enabled() -> bool:
    return await db.fetch_one("SELECT company_id FROM rmm_admin_password_settings WHERE is_enabled = 1 LIMIT 1") is not None


async def get_settings(company_id: int) -> dict[str, Any]:
    row = await db.fetch_one("SELECT * FROM rmm_admin_password_settings WHERE company_id = %s", (company_id,))
    settings = {name: row[name] if row else default for name, default in DEFAULTS.items()}
    return {**settings, "is_enabled": bool(settings["is_enabled"]), "include_servers": bool(settings["include_servers"])}


async def save_settings(company_id: int, settings: dict[str, Any], *, user_id: int | None, now: datetime) -> None:
    values = (int(settings["is_enabled"]), settings["account_kind"], settings["account_name"], settings["change_days"],
              settings["after_view_hours"], int(settings["include_servers"]), user_id, now, company_id)
    if await db.fetch_one("SELECT company_id FROM rmm_admin_password_settings WHERE company_id = %s", (company_id,)):
        await db.execute(
            "UPDATE rmm_admin_password_settings SET is_enabled = %s, account_kind = %s, account_name = %s, change_days = %s, "
            "after_view_hours = %s, include_servers = %s, updated_by_user_id = %s, updated_at = %s WHERE company_id = %s", values)
    else:
        await db.execute(
            "INSERT INTO rmm_admin_password_settings (is_enabled, account_kind, account_name, change_days, after_view_hours, "
            "include_servers, updated_by_user_id, updated_at, company_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)", values)
    # Devices with a problem, or that were skipped, try again under the new settings.
    await db.execute("UPDATE rmm_admin_accounts SET next_try_at = NULL WHERE company_id = %s", (company_id,))


# --------------------------------------------------------------------------- #
# Accounts
# --------------------------------------------------------------------------- #


async def list_agents_due(*, run_source: str, now: datetime, seen_after: datetime, limit: int) -> list[dict[str, Any]]:
    """Connected Windows agents whose managed account has no password yet, or one due to change."""

    rows = await db.fetch_all(
        "SELECT g.* FROM rmm_agents g JOIN companies c ON c.id = g.company_id "
        "JOIN rmm_admin_password_settings s ON s.company_id = g.company_id AND s.is_enabled = 1 "
        "LEFT JOIN rmm_admin_accounts a ON a.agent_id = g.id AND a.company_id = g.company_id "
        "AND a.account_key = CASE WHEN s.account_kind = 'builtin' THEN 'builtin' ELSE LOWER(s.account_name) END "
        "WHERE g.status = 'active' AND COALESCE(c.archived, 0) = 0 AND LOWER(g.os) = 'windows' "
        "AND NOT EXISTS (SELECT 1 FROM company_credential_features f WHERE f.company_id = g.company_id AND f.enabled = 0) "
        "AND g.last_seen_utc >= %s "
        "AND (a.change_after IS NULL OR a.change_after <= %s) "
        "AND (a.next_try_at IS NULL OR a.next_try_at <= %s) "
        "AND NOT EXISTS (SELECT 1 FROM rmm_script_runs r WHERE r.agent_id = g.id AND r.run_source = %s "
        "AND r.status IN ('queued', 'dispatched', 'running')) "
        "ORDER BY a.change_after, g.id LIMIT %s",
        (seen_after, now, now, run_source, int(limit)),
    )
    return [dict(row) for row in rows or []]


async def list_devices(company_id: int) -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        "SELECT g.id AS agent_id, g.asset_id, g.hostname, a.name AS asset_name FROM rmm_agents g "
        "LEFT JOIN assets a ON a.id = g.asset_id AND a.company_id = g.company_id "
        "WHERE g.company_id = %s AND g.status = 'active' AND LOWER(g.os) = 'windows' ORDER BY g.id", (company_id,),
    )
    return [dict(row) for row in rows or []]


async def list_accounts(company_id: int) -> list[dict[str, Any]]:
    """Every account, with the asset's current name and who viewed its password last."""

    rows = await db.fetch_all(
        "SELECT k.*, a.name AS asset_name, u.email AS last_viewed_by FROM rmm_admin_accounts k "
        "LEFT JOIN assets a ON a.id = k.asset_id AND a.company_id = k.company_id "
        "LEFT JOIN users u ON u.id = k.last_viewed_by_user_id WHERE k.company_id = %s ORDER BY k.device_name, k.id",
        (company_id,),
    )
    return [dict(row) for row in rows or []]


async def get_account(company_id: int, account_id: int) -> dict[str, Any] | None:
    row = await db.fetch_one(
        "SELECT k.*, a.name AS asset_name FROM rmm_admin_accounts k "
        "LEFT JOIN assets a ON a.id = k.asset_id AND a.company_id = k.company_id "
        "WHERE k.company_id = %s AND k.id = %s", (company_id, account_id),
    )
    return dict(row) if row else None


async def ensure_account(*, company_id: int, agent_id: int, asset_id: int | None, device_name: str, account_key: str,
                         account_name: str) -> dict[str, Any]:
    async def find() -> dict[str, Any] | None:
        row = await db.fetch_one("SELECT id FROM rmm_admin_accounts WHERE company_id = %s AND agent_id = %s AND account_key = %s",
                                 (company_id, agent_id, account_key))
        return await get_account(company_id, int(row["id"])) if row else None

    existing = await find()
    if existing:
        await db.execute("UPDATE rmm_admin_accounts SET asset_id = %s, device_name = %s WHERE id = %s",
                         (asset_id, device_name, int(existing["id"])))
        return existing
    await db.execute(
        "INSERT INTO rmm_admin_accounts (company_id, agent_id, asset_id, device_name, account_key, account_name) "
        "VALUES (%s, %s, %s, %s, %s, %s)", (company_id, agent_id, asset_id, device_name, account_key, account_name))
    created = await find()
    if created is None:
        raise RuntimeError("The account could not be saved")
    return created


async def set_credential(account_id: int, credential_id: int) -> None:
    """Point the account at a new vault secret; versions of the old one no longer apply."""

    await db.execute("DELETE FROM rmm_admin_password_attempts WHERE account_id = %s", (account_id,))
    await db.execute("UPDATE rmm_admin_accounts SET credential_id = %s, confirmed_version = NULL WHERE id = %s",
                     (credential_id, account_id))


async def confirm(account_id: int, *, version: int, account_name: str, disabled: bool, problem: str | None,
                  change_after: datetime, now: datetime) -> None:
    """The device uses this version now, so nothing sent before it can still apply."""

    await db.execute(
        "UPDATE rmm_admin_accounts SET confirmed_version = %s, account_name = %s, is_disabled = %s, problem = %s, "
        "last_result = 'set', changed_at = %s, change_after = %s, next_try_at = NULL WHERE id = %s",
        (version, account_name, int(disabled), problem, now, change_after, account_id))
    await db.execute("DELETE FROM rmm_admin_password_attempts WHERE account_id = %s AND version <= %s", (account_id, version))


async def set_result(account_id: int, *, result: str, problem: str | None, next_try_at: datetime) -> None:
    """How a change that didn't set a new password ended."""

    await db.execute("UPDATE rmm_admin_accounts SET last_result = %s, problem = %s, next_try_at = %s WHERE id = %s",
                     (result, problem, next_try_at, account_id))


async def set_next_try(account_id: int, next_try_at: datetime) -> None:
    await db.execute("UPDATE rmm_admin_accounts SET next_try_at = %s WHERE id = %s", (next_try_at, account_id))


async def list_changed(company_id: int) -> list[dict[str, Any]]:
    rows = await db.fetch_all("SELECT id, changed_at, change_after FROM rmm_admin_accounts WHERE company_id = %s "
                              "AND changed_at IS NOT NULL AND change_after IS NOT NULL", (company_id,))
    return [dict(row) for row in rows or []]


async def set_change_after(account_id: int, change_after: datetime) -> None:
    await db.execute("UPDATE rmm_admin_accounts SET change_after = %s WHERE id = %s", (change_after, account_id))


async def mark_viewed(account_id: int, *, user_id: int, now: datetime, change_after: datetime) -> None:
    await db.execute(
        "UPDATE rmm_admin_accounts SET last_viewed_at = %s, last_viewed_by_user_id = %s, "
        "change_after = CASE WHEN change_after IS NULL OR change_after > %s THEN %s ELSE change_after END WHERE id = %s",
        (now, user_id, change_after, change_after, account_id))


# --------------------------------------------------------------------------- #
# Passwords sent but not confirmed
# --------------------------------------------------------------------------- #


async def newest_unconfirmed(account_id: int) -> dict[str, Any] | None:
    row = await db.fetch_one("SELECT * FROM rmm_admin_password_attempts WHERE account_id = %s ORDER BY version DESC, id LIMIT 1",
                             (account_id,))
    return dict(row) if row else None


async def add_attempt(account_id: int, version: int, created_at: datetime) -> int:
    """``created_at`` is when the password was made, also when it's sent again."""

    return await db.execute_returning_lastrowid(
        "INSERT INTO rmm_admin_password_attempts (account_id, version, created_at) VALUES (%s, %s, %s)", (account_id, version, created_at))


async def set_attempt_run(attempt_id: int, run_id: int) -> None:
    await db.execute("UPDATE rmm_admin_password_attempts SET run_id = %s WHERE id = %s", (run_id, attempt_id))


async def delete_attempt(attempt_id: int) -> None:
    await db.execute("DELETE FROM rmm_admin_password_attempts WHERE id = %s", (attempt_id,))


async def find_attempt(agent_id: int, run_id: int) -> dict[str, Any] | None:
    """The password a run carried."""

    row = await db.fetch_one(
        "SELECT t.*, k.last_viewed_at FROM rmm_admin_password_attempts t JOIN rmm_admin_accounts k ON k.id = t.account_id "
        "WHERE k.agent_id = %s AND t.run_id = %s",
        (agent_id, run_id))
    return dict(row) if row else None


async def list_possible(company_id: int) -> dict[int, list[int]]:
    """Per account, the versions its device may be using without having confirmed them, newest first.
    One still waiting in the queue, or that expired or was cancelled there, never reached the device."""

    rows = await db.fetch_all(
        "SELECT DISTINCT t.account_id, t.version FROM rmm_admin_password_attempts t "
        "JOIN rmm_admin_accounts k ON k.id = t.account_id LEFT JOIN rmm_script_runs r ON r.id = t.run_id "
        "WHERE k.company_id = %s AND (r.status IS NULL OR r.status NOT IN ('queued', 'expired', 'cancelled')) "
        "ORDER BY t.version DESC", (company_id,))
    found: dict[int, list[int]] = {}
    for row in rows or []:
        found.setdefault(int(row["account_id"]), []).append(int(row["version"]))
    return found


async def changing_agents(company_id: int, run_source: str) -> dict[int, str]:
    """Agents with a change under way: ``queued`` (waiting for the device) or ``running``."""

    rows = await db.fetch_all(
        "SELECT agent_id, status FROM rmm_script_runs WHERE company_id = %s AND run_source = %s "
        "AND status IN ('queued', 'dispatched', 'running')", (company_id, run_source))
    return {int(row["agent_id"]): "queued" if row["status"] == "queued" else "running" for row in rows or []}
