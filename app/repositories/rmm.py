"""Storage for RMM scripts, enrolled RMM agents and script runs."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, AsyncIterator, Iterable
from weakref import WeakValueDictionary

from app.core.database import db
from app.core.request_cache import cached_per_request

ACTIVE_RUN_STATUSES = ("queued", "dispatched", "running")
_dispatch_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()

FINISHED_RUN_STATUSES = ("completed", "failed", "timed_out", "cancelled", "expired", "aborted")
# The asset page lists a device's whole script history up to this many runs.
ASSET_RUN_HISTORY_LIMIT = 5000
# Finished runs that can be tried again.
RETRYABLE_RUN_STATUSES = ("expired", "timed_out", "failed", "aborted")
# Built-in runs (no saved script) that Retry sends again exactly as they were.
# The SQL that keeps their values on failure lists the same sources literally.
# Remote control (one-time session passwords), the RustDesk move under
# Chocolatey (it retries itself) and onboarding steps are left out.
REPLAYABLE_RUN_SOURCES = (
    "command", "software", "patch", "update_scan", "printer_scan", "printer_action",
    "tray_repair", "agent_uninstall",
)
# How long a failed built-in run keeps its encrypted values so it can be retried.
REPLAY_RETENTION = timedelta(days=7)

# Fixed SQL fragments naming what queued a run (manual, schedule or onboarding).
_RUN_SOURCE_COLUMNS = "r.run_source, r.schedule_id, r.onboarding_run_id, r.run_as, s.name AS schedule_name"
_RUN_SOURCE_JOINS = (
    "LEFT JOIN users u ON u.id = r.requested_by_user_id LEFT JOIN rmm_schedules s ON s.id = r.schedule_id"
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
    except (TypeError, ValueError):
        return default


def script_execution_mode(script: dict[str, Any]) -> str:
    if script.get("run_anyway"):
        return "run_anyway"
    return "parallel" if script.get("allow_parallel") else "sequential"


def _script_row(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if not row:
        return None
    script = dict(row)
    script["parameters"] = _decode_json(script.pop("parameters_json", None), [])
    script["env_vars"] = _decode_json(script.pop("env_vars_json", None), [])
    script["files"] = _decode_json(script.pop("files_json", None), [])
    script["platforms"] = _decode_json(script.pop("platforms_json", None), None)
    if script["platforms"] is None:
        script["platforms"] = default_script_platforms(script.get("language"))
    script["is_active"] = bool(script.get("is_active"))
    script["allow_parallel"] = bool(script.get("allow_parallel"))
    script["run_anyway"] = bool(script.get("run_anyway"))
    script["is_default_offboarding"] = bool(script.get("is_default_offboarding"))
    script["execution_mode"] = script_execution_mode(script)
    script["default_run_as"] = "user" if script.get("default_run_as") == "user" else "system"
    if "ai_summary_json" in script:
        script["ai_summary"] = _decode_json(script.pop("ai_summary_json"), None)
    return script


def _run_row(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if not row:
        return None
    run = dict(row)
    if "inputs_json" in run:
        run["inputs"] = _decode_json(run.pop("inputs_json"), [])
    if "custom_values_json" in run:
        run["custom_values"] = _decode_json(run.pop("custom_values_json"), [])
    if "has_payload" in run:
        run["can_replay"] = bool(
            run.pop("has_payload")
            and run.get("script_id") is None
            and run.get("onboarding_run_id") is None
            and run.get("run_source") in REPLAYABLE_RUN_SOURCES
            and run.get("status") in RETRYABLE_RUN_STATUSES
        )
    if "scheduled_for" in run:
        scheduled_for = run["scheduled_for"]
        if isinstance(scheduled_for, str):
            try:
                scheduled_for = datetime.fromisoformat(scheduled_for)
            except ValueError:
                scheduled_for = None
        # Waiting for its "run later" time rather than for the device.
        run["scheduled"] = bool(
            run.get("status") == "queued" and scheduled_for is not None and scheduled_for > _utcnow()
        )
    return run


# --------------------------------------------------------------------------- #
# Scripts
# --------------------------------------------------------------------------- #


def default_script_platforms(language: str | None) -> list[str]:
    # Conservative defaults also protect existing scripts immediately after migration.
    return ["windows"] if language in {"powershell", "cmd"} else ["darwin", "linux"]


async def set_script_queue_timeout(script_id: int, timeout_seconds: int) -> None:
    await db.execute(
        "UPDATE rmm_scripts SET default_queue_timeout_seconds = %s, updated_at = %s WHERE id = %s",
        (timeout_seconds, _utcnow(), script_id),
    )


async def set_script_platforms(script_id: int, platforms: list[str]) -> None:
    await db.execute(
        "UPDATE rmm_scripts SET platforms_json = %s, updated_at = %s WHERE id = %s",
        (json.dumps(platforms), _utcnow(), script_id),
    )


async def list_scripts(*, company_id: int | None = None) -> list[dict[str, Any]]:
    """Active scripts; with ``company_id``, only those that company may run
    (Common scripts plus the scripts in its own folder)."""

    if company_id is None:
        rows = await db.fetch_all(
            "SELECT id, path, name, folder, language, description, content_sha256, source_sha, "
            "parameters_json, env_vars_json, default_timeout_seconds, default_queue_timeout_seconds, allow_parallel, run_anyway, default_run_as, is_default_offboarding, company_id, is_active, synced_at, "
            "created_at, updated_at, platforms_json, files_json FROM rmm_scripts WHERE is_active = 1 ORDER BY folder, name"
        )
    else:
        rows = await db.fetch_all(
            "SELECT id, path, name, folder, language, description, content_sha256, source_sha, "
            "parameters_json, env_vars_json, default_timeout_seconds, default_queue_timeout_seconds, allow_parallel, run_anyway, default_run_as, is_default_offboarding, company_id, is_active, synced_at, "
            "created_at, updated_at, platforms_json, files_json FROM rmm_scripts WHERE is_active = 1 "
            "AND (company_id IS NULL OR company_id = %s) ORDER BY folder, name",
            (company_id,),
        )
    return [_script_row(row) for row in rows or []]


async def script_names(script_ids: Iterable[Any]) -> dict[int, str]:
    """The names of these scripts, active or not, by ID."""

    ids = sorted({int(script_id) for script_id in script_ids if script_id})
    if not ids:
        return {}
    placeholders = ", ".join(["%s"] * len(ids))
    # Only "%s" placeholders are interpolated; the IDs are bound parameters.
    rows = await db.fetch_all(
        "SELECT id, name FROM rmm_scripts WHERE id IN (" + placeholders + ")",  # nosec B608
        tuple(ids),
    )
    return {int(row["id"]): str(row["name"]) for row in rows or []}


def script_available_to(script: dict[str, Any] | None, company_id: int) -> bool:
    """True when ``script`` is active and may run on ``company_id``'s devices."""

    if not script or not script.get("is_active"):
        return False
    owner = script.get("company_id")
    return owner is None or int(owner) == int(company_id)


async def get_script(script_id: int, *, with_content: bool = False) -> dict[str, Any] | None:
    if with_content:
        row = await db.fetch_one(
            "SELECT id, path, name, folder, language, description, content_sha256, source_sha, "
            "parameters_json, env_vars_json, default_timeout_seconds, default_queue_timeout_seconds, allow_parallel, run_anyway, default_run_as, is_default_offboarding, company_id, is_active, synced_at, "
            "created_at, updated_at, platforms_json, files_json, content, ai_summary_json, ai_summary_sha256, ai_summary_model, "
            "ai_summary_updated_at FROM rmm_scripts WHERE id = %s",
            (script_id,),
        )
    else:
        row = await db.fetch_one(
            "SELECT id, path, name, folder, language, description, content_sha256, source_sha, "
            "parameters_json, env_vars_json, default_timeout_seconds, default_queue_timeout_seconds, allow_parallel, run_anyway, default_run_as, is_default_offboarding, company_id, is_active, synced_at, "
            "created_at, updated_at, platforms_json, files_json FROM rmm_scripts WHERE id = %s",
            (script_id,),
        )
    return _script_row(row)


async def script_source_index() -> dict[str, dict[str, Any]]:
    """Return ``{path: {id, source_sha, company_id, is_active}}`` for every stored script."""

    rows = await db.fetch_all("SELECT id, path, source_sha, company_id, is_active FROM rmm_scripts")
    return {str(row["path"]): dict(row) for row in rows or []}


async def upsert_script(
    *,
    path: str,
    name: str,
    folder: str,
    language: str,
    description: str,
    content: str,
    content_sha256: str,
    source_sha: str,
    parameters: list[dict[str, Any]],
    env_vars: list[dict[str, Any]],
    company_id: int | None = None,
) -> None:
    now = _utcnow()
    params = (
        name, folder, language, description, content, content_sha256, source_sha,
        json.dumps(parameters), json.dumps(env_vars), company_id, now, now,
    )
    existing = await db.fetch_one("SELECT id FROM rmm_scripts WHERE path = %s", (path,))
    if existing:
        await db.execute(
            "UPDATE rmm_scripts SET name = %s, folder = %s, language = %s, description = %s, content = %s, "
            "content_sha256 = %s, source_sha = %s, parameters_json = %s, env_vars_json = %s, company_id = %s, "
            "synced_at = %s, updated_at = %s, is_active = 1 WHERE id = %s",
            params + (existing["id"],),
        )
        return
    await db.execute(
        "INSERT INTO rmm_scripts (name, folder, language, description, content, content_sha256, source_sha, "
        "parameters_json, env_vars_json, company_id, synced_at, updated_at, path) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        params + (path,),
    )


async def touch_scripts(paths: Iterable[str]) -> None:
    """Mark unchanged scripts as seen in the latest sync."""

    now = _utcnow()
    paths = list(paths)
    for offset in range(0, len(paths), 500):
        batch = paths[offset:offset + 500]
        placeholders = ", ".join(["%s"] * len(batch))
        # Only ``%s`` placeholders are joined in; no value is interpolated into
        # the statement text, so the dynamic IN length is safe.
        await db.execute(
            "".join((
                "UPDATE rmm_scripts SET synced_at = %s, is_active = 1 WHERE path IN (",
                placeholders,
                ")",
            )),
            (now, *batch),
        )


async def deactivate_scripts(paths: Iterable[str]) -> None:
    """Hide scripts that are no longer in the repository; past runs keep their snapshot."""

    now = _utcnow()
    paths = list(paths)
    for offset in range(0, len(paths), 500):
        batch = paths[offset:offset + 500]
        placeholders = ", ".join(["%s"] * len(batch))
        # Only ``%s`` placeholders are joined in; no value is interpolated into
        # the statement text, so the dynamic IN length is safe.
        await db.execute(
            "".join((
                "UPDATE rmm_scripts SET is_active = 0, updated_at = %s WHERE path IN (",
                placeholders,
                ")",
            )),
            (now, *batch),
        )


async def replace_private_files(files: Iterable[tuple[str, str, int, int | None]]) -> int:
    """Store the Private-Files list from the latest sync as ``(path, sha, size, company_id)``.

    The new rows are written before the previous sync's rows are removed, so
    the Add file editor never sees an empty list mid-sync.
    """

    row = await db.fetch_one("SELECT MAX(id) AS max_id FROM rmm_private_files")
    previous = int(row["max_id"]) if row and row.get("max_id") is not None else None
    now = _utcnow()
    rows = [(path, sha, int(size), company_id, now) for path, sha, size, company_id in files]
    if rows:
        await db.execute_many(
            "INSERT INTO rmm_private_files (path, sha, size, company_id, synced_at) VALUES (%s, %s, %s, %s, %s)",
            rows,
        )
    if previous is not None:
        await db.execute("DELETE FROM rmm_private_files WHERE id <= %s", (previous,))
    return len(rows)


async def list_private_files() -> list[dict[str, Any]]:
    """Return the Private-Files list stored by the latest sync."""

    rows = await db.fetch_all("SELECT path, sha, size, company_id FROM rmm_private_files ORDER BY id")
    return [dict(row) for row in rows or []]


async def set_script_timeout(script_id: int, timeout_seconds: int) -> None:
    await db.execute(
        "UPDATE rmm_scripts SET default_timeout_seconds = %s, updated_at = %s WHERE id = %s",
        (timeout_seconds, _utcnow(), script_id),
    )


async def set_script_execution(script_id: int, execution_mode: str) -> None:
    if execution_mode not in {"sequential", "parallel", "run_anyway"}:
        raise ValueError("Invalid script execution mode")
    await db.execute(
        "UPDATE rmm_scripts SET allow_parallel = %s, run_anyway = %s, updated_at = %s WHERE id = %s",
        (execution_mode == "parallel", execution_mode == "run_anyway", _utcnow(), script_id),
    )


async def set_script_run_as(script_id: int, run_as: str) -> None:
    if run_as not in {"system", "user"}:
        raise ValueError("Invalid script run as")
    await db.execute(
        "UPDATE rmm_scripts SET default_run_as = %s, updated_at = %s WHERE id = %s",
        (run_as, _utcnow(), script_id),
    )


async def set_default_offboarding_script(script_id: int, *, owner_company_id: int | None, enabled: bool) -> None:
    """Mark (or unmark) the default offboarding script for "Uninstall agents".

    One default per scope: marking a Common script clears the other Common
    default, and marking a company's script clears that company's other one.
    """

    now = _utcnow()
    if enabled:
        if owner_company_id is None:
            await db.execute(
                "UPDATE rmm_scripts SET is_default_offboarding = 0, updated_at = %s "
                "WHERE is_default_offboarding = 1 AND company_id IS NULL AND id <> %s",
                (now, script_id),
            )
        else:
            await db.execute(
                "UPDATE rmm_scripts SET is_default_offboarding = 0, updated_at = %s "
                "WHERE is_default_offboarding = 1 AND company_id = %s AND id <> %s",
                (now, owner_company_id, script_id),
            )
    await db.execute(
        "UPDATE rmm_scripts SET is_default_offboarding = %s, updated_at = %s WHERE id = %s",
        (1 if enabled else 0, now, script_id),
    )


async def default_offboarding_script_id(company_id: int) -> int | None:
    """The default offboarding script for ``company_id``'s devices: the
    company's own default first, otherwise the Common one."""

    row = await db.fetch_one(
        "SELECT id FROM rmm_scripts WHERE is_active = 1 AND is_default_offboarding = 1 "
        "AND (company_id IS NULL OR company_id = %s) "
        "ORDER BY CASE WHEN company_id IS NULL THEN 1 ELSE 0 END, id LIMIT 1",
        (company_id,),
    )
    return int(row["id"]) if row else None


async def set_script_parallel(script_id: int, allow_parallel: bool) -> None:
    await set_script_execution(script_id, "parallel" if allow_parallel else "sequential")


async def list_script_files_like(pattern: str) -> list[dict[str, Any]]:
    """``id`` and decoded ``files`` of scripts whose associations match the SQL
    LIKE ``pattern``, including inactive scripts."""
    rows = await db.fetch_all(
        "SELECT id, files_json FROM rmm_scripts WHERE files_json LIKE %s", (pattern,)
    )
    return [{"id": int(row["id"]), "files": _decode_json(row.get("files_json"), [])} for row in rows]


async def set_script_files(script_id: int, files: list[dict[str, str]]) -> None:
    await db.execute(
        "UPDATE rmm_scripts SET files_json = %s, updated_at = %s WHERE id = %s",
        (json.dumps(files), _utcnow(), script_id),
    )


async def save_script_summary(
    script_id: int, summary: dict[str, Any], *, content_sha256: str, model: str | None
) -> None:
    """Store the AI summary of a script as it was at ``content_sha256``."""

    await db.execute(
        "UPDATE rmm_scripts SET ai_summary_json = %s, ai_summary_sha256 = %s, ai_summary_model = %s, "
        "ai_summary_updated_at = %s WHERE id = %s",
        (json.dumps(summary), content_sha256, model, _utcnow(), script_id),
    )


# --------------------------------------------------------------------------- #
# Agents
# --------------------------------------------------------------------------- #


async def get_agent_by_uid(agent_uid: str) -> dict[str, Any] | None:
    return await db.fetch_one("SELECT * FROM rmm_agents WHERE agent_uid = %s", (agent_uid,))


async def get_agent_by_token_hash(token_hash: str) -> dict[str, Any] | None:
    return await db.fetch_one(
        "SELECT * FROM rmm_agents WHERE auth_token_hash = %s AND status = 'active'", (token_hash,)
    )


async def get_tray_device_agent(tray_device_id: int) -> dict[str, Any] | None:
    """The active RMM agent enrolled with this tray device (latest check-in)."""
    return await db.fetch_one(
        "SELECT id, last_seen_utc FROM rmm_agents WHERE tray_device_id = %s AND status = 'active' "
        "ORDER BY last_seen_utc DESC, id DESC LIMIT 1",
        (tray_device_id,),
    )


async def list_tray_device_agents(tray_device_id: int) -> list[dict[str, Any]]:
    """Every active RMM agent enrolled with this tray device."""
    rows = await db.fetch_all(
        "SELECT id, status, auth_token_hash, last_seen_utc FROM rmm_agents "
        "WHERE tray_device_id = %s AND status = 'active'",
        (tray_device_id,),
    )
    return [dict(row) for row in rows or []]


async def register_agent_public_key(agent_id: int, public_key: str) -> bool:
    """Store an agent's public key unless it already has one. Returns whether
    this call stored it."""
    now = _utcnow()
    changed = await db.execute_rowcount(
        "UPDATE rmm_agents SET public_key = %s, public_key_registered_at = %s, updated_at = %s "
        "WHERE id = %s AND public_key IS NULL",
        (public_key, now, now, agent_id),
    )
    return changed > 0


async def set_agent_public_key(agent_id: int, public_key: str | None) -> None:
    """Replace (or with ``None`` clear) an agent's public key."""
    now = _utcnow()
    await db.execute(
        "UPDATE rmm_agents SET public_key = %s, public_key_registered_at = %s, updated_at = %s WHERE id = %s",
        (public_key, now if public_key else None, now, agent_id),
    )


async def get_agent(agent_id: int) -> dict[str, Any] | None:
    return await db.fetch_one("SELECT * FROM rmm_agents WHERE id = %s", (agent_id,))


async def create_agent(
    *,
    agent_uid: str,
    tray_device_id: int | None,
    company_id: int | None,
    asset_id: int | None,
    auth_token_hash: str,
    auth_token_prefix: str,
    details: dict[str, Any],
) -> int:
    now = _utcnow()
    return await db.execute_returning_lastrowid(
        "INSERT INTO rmm_agents (agent_uid, tray_device_id, company_id, asset_id, auth_token_hash, "
        "auth_token_prefix, hostname, os, os_version, arch, agent_version, shells, last_ip, last_seen_utc, "
        "status, created_at, updated_at, script_files_supported, run_anyway_supported, run_as_user_supported, "
        "live_tools_supported) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'active', %s, %s, %s, %s, %s, %s)",
        (
            agent_uid, tray_device_id, company_id, asset_id, auth_token_hash, auth_token_prefix,
            details.get("hostname"), details.get("os"), details.get("os_version"), details.get("arch"),
            details.get("agent_version"), details.get("shells"), details.get("last_ip"), now, now, now,
            bool(details.get("script_files_supported")), bool(details.get("run_anyway_supported")),
            bool(details.get("run_as_user_supported")), bool(details.get("live_tools_supported")),
        ),
    )


async def reenrol_agent(
    agent_id: int,
    *,
    tray_device_id: int | None,
    company_id: int | None,
    asset_id: int | None,
    auth_token_hash: str,
    auth_token_prefix: str,
    details: dict[str, Any],
) -> None:
    now = _utcnow()
    await db.execute(
        "UPDATE rmm_agents SET tray_device_id = %s, company_id = %s, asset_id = %s, auth_token_hash = %s, "
        "auth_token_prefix = %s, hostname = %s, os = %s, os_version = %s, arch = %s, agent_version = %s, "
        "shells = %s, last_ip = %s, last_seen_utc = %s, status = 'active', updated_at = %s, "
        "script_files_supported = %s, run_anyway_supported = %s, run_as_user_supported = %s, "
        "live_tools_supported = %s WHERE id = %s",
        (
            tray_device_id, company_id, asset_id, auth_token_hash, auth_token_prefix,
            details.get("hostname"), details.get("os"), details.get("os_version"), details.get("arch"),
            details.get("agent_version"), details.get("shells"), details.get("last_ip"), now, now,
            bool(details.get("script_files_supported")), bool(details.get("run_anyway_supported")),
            bool(details.get("run_as_user_supported")), bool(details.get("live_tools_supported")), agent_id,
        ),
    )


async def record_agent_checkin(agent_id: int, details: dict[str, Any]) -> None:
    now = _utcnow()
    # Older agents and job polling omit thermal; preserve the last snapshot.
    # An explicit empty snapshot replaces old readings when sensors disappear.
    thermal = details.get("thermal")
    base_params = (
        now, details.get("last_ip"), details.get("agent_version"), details.get("shells"),
        details.get("hostname"), details.get("os_version"), now, details.get("script_files_supported"),
        details.get("run_anyway_supported"), details.get("run_as_user_supported"),
        details.get("live_tools_supported"),
    )
    if thermal is not None:
        await db.execute(
            "UPDATE rmm_agents SET last_seen_utc = %s, last_ip = COALESCE(%s, last_ip), "
            "agent_version = COALESCE(%s, agent_version), shells = COALESCE(%s, shells), "
            "hostname = COALESCE(%s, hostname), os_version = COALESCE(%s, os_version), updated_at = %s, "
            "script_files_supported = COALESCE(%s, script_files_supported), "
            "run_anyway_supported = COALESCE(%s, run_anyway_supported), "
            "run_as_user_supported = COALESCE(%s, run_as_user_supported), "
            "live_tools_supported = COALESCE(%s, live_tools_supported), "
            "thermal_json = %s WHERE id = %s",
            base_params
            + (json.dumps(thermal, default=lambda value: value.isoformat()),)
            + (agent_id,),
        )
    else:
        await db.execute(
            "UPDATE rmm_agents SET last_seen_utc = %s, last_ip = COALESCE(%s, last_ip), "
            "agent_version = COALESCE(%s, agent_version), shells = COALESCE(%s, shells), "
            "hostname = COALESCE(%s, hostname), os_version = COALESCE(%s, os_version), updated_at = %s, "
            "script_files_supported = COALESCE(%s, script_files_supported), "
            "run_anyway_supported = COALESCE(%s, run_anyway_supported), "
            "run_as_user_supported = COALESCE(%s, run_as_user_supported), "
            "live_tools_supported = COALESCE(%s, live_tools_supported) WHERE id = %s",
            base_params + (agent_id,),
        )
    from app.repositories import assets as assets_repo

    await assets_repo.record_rmm_agent_sync(agent_id, now)


async def set_agent_status(agent_id: int, status: str) -> None:
    await db.execute(
        "UPDATE rmm_agents SET status = %s, updated_at = %s WHERE id = %s", (status, _utcnow(), agent_id)
    )


async def list_company_agents(company_id: int) -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        "SELECT g.id, g.agent_uid, g.asset_id, g.hostname, g.os, g.os_version, g.arch, g.agent_version, "
        "g.shells, g.last_seen_utc, g.status, a.name AS asset_name "
        "FROM rmm_agents g LEFT JOIN assets a ON a.id = g.asset_id "
        "WHERE g.company_id = %s AND g.status = 'active' ORDER BY COALESCE(a.name, g.hostname)",
        (company_id,),
    )
    return [dict(row) for row in rows or []]


async def agent_systems(company_id: int | None) -> dict[int, str]:
    """Each agent's ``os``, retired agents included, for one company or all."""

    if company_id is None:
        rows = await db.fetch_all("SELECT id, os FROM rmm_agents")
    else:
        rows = await db.fetch_all("SELECT id, os FROM rmm_agents WHERE company_id = %s", (company_id,))
    return {int(row["id"]): str(row.get("os") or "") for row in rows or []}


async def list_script_targets(company_id: int) -> list[dict[str, Any]]:
    """Installed agents plus assets waiting for their first active agent."""
    targets = await list_company_agents(company_id)
    rows = await db.fetch_all(
        "SELECT a.id AS asset_id, a.name AS asset_name FROM assets a "
        "WHERE a.company_id = %s AND a.archived_at IS NULL AND NOT EXISTS "
        "(SELECT 1 FROM rmm_agents g WHERE g.asset_id = a.id "
        "AND g.company_id = a.company_id AND g.status = 'active') ORDER BY a.name",
        (company_id,),
    )
    targets.extend({**dict(row), "id": None, "os": None, "pending_install": True} for row in rows or [])
    return targets


async def bind_asset_runs(agent_id: int, company_id: int, asset_id: int) -> None:
    """Atomically attach unclaimed manual runs to an active agent of this asset."""
    await db.execute(
        "UPDATE rmm_script_runs SET agent_id = %s "
        "WHERE agent_id IS NULL AND company_id = %s AND asset_id = %s "
        "AND status = 'queued' AND run_source = 'manual' "
        "AND (expires_at IS NULL OR expires_at > %s) "
        "AND EXISTS (SELECT 1 FROM rmm_agents g JOIN assets a ON a.id = g.asset_id "
        "WHERE g.id = %s AND g.status = 'active' AND g.company_id = a.company_id "
        "AND g.company_id = %s AND g.asset_id = %s)",
        (agent_id, company_id, asset_id, _utcnow(), agent_id, company_id, asset_id),
    )


async def list_company_asset_agents(company_id: int) -> dict[int, dict[str, Any]]:
    """Each of a company's assets with an active RMM agent, keyed by asset ID (latest check-in)."""

    rows = await db.fetch_all(
        "SELECT id, asset_id, last_seen_utc, agent_version, os, shells FROM rmm_agents "
        "WHERE company_id = %s AND status = 'active' AND asset_id IS NOT NULL "
        "ORDER BY last_seen_utc DESC, id DESC",
        (company_id,),
    )
    agents: dict[int, dict[str, Any]] = {}
    for row in rows or []:
        agents.setdefault(int(row["asset_id"]), dict(row))
    return agents


@cached_per_request
async def get_asset_agent(asset_id: int) -> dict[str, Any] | None:
    row = await db.fetch_one(
        "SELECT * FROM rmm_agents WHERE asset_id = %s AND status = 'active' "
        "ORDER BY last_seen_utc DESC LIMIT 1",
        (asset_id,),
    )

    if row:
        row = dict(row)
        row["thermal"] = _decode_json(row.pop("thermal_json", None), None)
    return row


# --------------------------------------------------------------------------- #
# Runs
# --------------------------------------------------------------------------- #


async def create_run(
    *,
    script: dict[str, Any],
    content: str,
    agent_id: int | None,
    company_id: int,
    asset_id: int | None,
    requested_by_user_id: int | None,
    inputs: list[dict[str, Any]],
    payload_encrypted: str,
    timeout_seconds: int,
    expires_at: datetime | None,
    run_source: str = "manual",
    schedule_id: int | None = None,
    onboarding_run_id: int | None = None,
    run_as: str = "system",
    queue_timeout_seconds: int | None = None,
    scheduled_for: datetime | None = None,
) -> int:
    return await db.execute_returning_lastrowid(
        "INSERT INTO rmm_script_runs (script_id, script_name, script_path, language, script_content, "
        "content_sha256, agent_id, company_id, asset_id, requested_by_user_id, status, inputs_json, "
        "payload_encrypted, timeout_seconds, queued_at, expires_at, run_source, schedule_id, "
        "onboarding_run_id, allow_parallel, run_anyway, run_as, queue_timeout_seconds, scheduled_for) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'queued', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (
            script["id"], script["name"], script["path"], script["language"], content,
            script["content_sha256"], agent_id, company_id, asset_id, requested_by_user_id,
            json.dumps(inputs), payload_encrypted, timeout_seconds, _utcnow(), expires_at,
            run_source, schedule_id, onboarding_run_id,
            script_execution_mode(script) == "parallel" and run_source != "onboarding",
            script_execution_mode(script) == "run_anyway" and run_source != "onboarding",
            run_as, queue_timeout_seconds, scheduled_for,
        ),
    )


# Runs that only read from the device, or that MyPortal starts by itself.
_READ_ONLY_RUN_SOURCES = ("backup_scan", "check", "event_log", "printer_scan", "recovery_scan", "update_scan")


async def busiest_requesters(*, window_seconds: int, min_devices: int) -> list[dict[str, Any]]:
    """People who had runs queued on at least *min_devices* devices in the window."""
    placeholders = ", ".join(["%s"] * len(_READ_ONLY_RUN_SOURCES))
    rows = await db.fetch_all(
        "SELECT requested_by_user_id AS user_id, COUNT(DISTINCT agent_id) AS devices, COUNT(*) AS runs, "  # nosec B608
        "COUNT(DISTINCT company_id) AS companies FROM rmm_script_runs "
        "WHERE queued_at >= %s AND requested_by_user_id IS NOT NULL AND run_source NOT IN (" + placeholders + ") "
        "GROUP BY requested_by_user_id HAVING COUNT(DISTINCT agent_id) >= %s",
        (_utcnow() - timedelta(seconds=window_seconds), *_READ_ONLY_RUN_SOURCES, min_devices),
    )
    return [dict(row) for row in rows]


async def get_run(run_id: int) -> dict[str, Any] | None:
    row = await db.fetch_one(
        "SELECT r.id, r.script_id, r.script_name, r.script_path, r.language, r.agent_id, "
        "r.company_id, r.asset_id, r.requested_by_user_id, r.status, r.timeout_seconds, r.queue_timeout_seconds, "
        "r.exit_code, r.error_message, r.queued_at, r.dispatched_at, r.started_at, "
        "r.completed_at, r.expires_at, r.scheduled_for, r.run_next_at, r.run_anyway, "
        "(r.payload_encrypted IS NOT NULL) AS has_payload, a.name AS asset_name, u.email AS requested_by_email, "
        f"{_RUN_SOURCE_COLUMNS}, "  # nosec B608 - fixed column list
        "r.inputs_json, r.stdout, r.stderr, r.custom_values_json, r.content_sha256 FROM "
        f"rmm_script_runs r LEFT JOIN assets a ON a.id = r.asset_id {_RUN_SOURCE_JOINS} "  # nosec B608 - fixed joins
        "WHERE r.id = %s",
        (run_id,),
    )
    return _run_row(row)


async def get_run_file_payload(run_id: int, agent_id: int) -> dict[str, Any] | None:
    return await db.fetch_one(
        "SELECT payload_encrypted, expires_at FROM rmm_script_runs WHERE id = %s AND agent_id = %s "
        "AND status IN ('dispatched', 'running') AND (expires_at IS NULL OR expires_at > %s)",
        (run_id, agent_id, _utcnow()),
    )


async def list_runs(
    *, company_id: int, asset_id: int | None = None, limit: int = 100
) -> list[dict[str, Any]]:
    """A company's runs, newest first; one device's history may go up to
    ``ASSET_RUN_HISTORY_LIMIT`` rows, the whole company's to 500."""

    capped = max(1, min(int(limit), ASSET_RUN_HISTORY_LIMIT if asset_id is not None else 500))
    if asset_id is None:
        rows = await db.fetch_all(
            "SELECT r.id, r.script_id, r.script_name, r.script_path, r.language, r.agent_id, "
            "r.company_id, r.asset_id, r.requested_by_user_id, r.status, r.timeout_seconds, r.queue_timeout_seconds, "
            "r.exit_code, r.error_message, r.queued_at, r.dispatched_at, r.started_at, "
            "r.completed_at, r.expires_at, r.scheduled_for, r.run_next_at, r.run_anyway, "
        "(r.payload_encrypted IS NOT NULL) AS has_payload, a.name AS asset_name, u.email AS requested_by_email, "
            f"{_RUN_SOURCE_COLUMNS} FROM "  # nosec B608 - fixed column list
            f"rmm_script_runs r LEFT JOIN assets a ON a.id = r.asset_id {_RUN_SOURCE_JOINS} "  # nosec B608 - fixed joins
            "WHERE r.company_id = %s ORDER BY r.queued_at DESC, r.id DESC "
            "LIMIT %s",
            (company_id, capped),
        )
    else:
        rows = await db.fetch_all(
            "SELECT r.id, r.script_id, r.script_name, r.script_path, r.language, r.agent_id, "
            "r.company_id, r.asset_id, r.requested_by_user_id, r.status, r.timeout_seconds, r.queue_timeout_seconds, "
            "r.exit_code, r.error_message, r.queued_at, r.dispatched_at, r.started_at, "
            "r.completed_at, r.expires_at, r.scheduled_for, r.run_next_at, r.run_anyway, "
        "(r.payload_encrypted IS NOT NULL) AS has_payload, a.name AS asset_name, u.email AS requested_by_email, "
            f"{_RUN_SOURCE_COLUMNS} FROM "  # nosec B608 - fixed column list
            f"rmm_script_runs r LEFT JOIN assets a ON a.id = r.asset_id {_RUN_SOURCE_JOINS} "  # nosec B608 - fixed joins
            "WHERE r.company_id = %s AND r.asset_id = %s ORDER BY r.queued_at "
            "DESC, r.id DESC LIMIT %s",
            (company_id, asset_id, capped),
        )
    return [_run_row(row) for row in rows or []]


async def list_script_runs(script_id: int, *, company_id: int | None, limit: int = 25) -> list[dict[str, Any]]:
    """One script's runs, newest first, on one company's devices or (``None``) every company's."""

    capped = max(1, min(int(limit), 200))
    # Only fixed column and join strings are joined; every value is a bound parameter.
    columns = (
        "SELECT r.id, r.script_id, r.script_name, r.script_path, r.language, r.agent_id, "  # nosec B608
        "r.company_id, r.asset_id, r.requested_by_user_id, r.status, r.timeout_seconds, r.queue_timeout_seconds, "
        "r.exit_code, r.error_message, r.queued_at, r.dispatched_at, r.started_at, "
        "r.completed_at, r.expires_at, r.scheduled_for, r.run_next_at, r.run_anyway, "
        "(r.payload_encrypted IS NOT NULL) AS has_payload, a.name AS asset_name, u.email AS requested_by_email, "
        "co.name AS company_name, " + _RUN_SOURCE_COLUMNS + " FROM rmm_script_runs r "
        "LEFT JOIN assets a ON a.id = r.asset_id LEFT JOIN companies co ON co.id = r.company_id "
        + _RUN_SOURCE_JOINS + " "
    )
    if company_id is None:
        rows = await db.fetch_all(
            columns + "WHERE r.script_id = %s ORDER BY r.queued_at DESC, r.id DESC LIMIT %s",
            (script_id, capped),
        )
    else:
        rows = await db.fetch_all(
            columns + "WHERE r.script_id = %s AND r.company_id = %s ORDER BY r.queued_at DESC, r.id DESC LIMIT %s",
            (script_id, company_id, capped),
        )
    return [_run_row(row) for row in rows or []]


async def has_active_run(agent_id: int, script_id: int, *, run_source: str) -> bool:
    """True while ``agent_id`` has an unfinished run of ``script_id`` from ``run_source``."""

    row = await db.fetch_one(
        "SELECT id FROM rmm_script_runs WHERE agent_id = %s AND script_id = %s AND run_source = %s "
        "AND status IN ('queued', 'dispatched', 'running') LIMIT 1",
        (agent_id, script_id, run_source),
    )
    return bool(row)


async def has_active_source_run(agent_id: int, *, run_source: str) -> bool:
    """True while ``agent_id`` has an unfinished run from ``run_source``, whatever its script."""

    row = await db.fetch_one(
        "SELECT id FROM rmm_script_runs WHERE agent_id = %s AND run_source = %s "
        "AND status IN ('queued', 'dispatched', 'running') LIMIT 1",
        (agent_id, run_source),
    )
    return bool(row)


async def has_queued_path(agent_id: int, script_path: str) -> bool:
    """True while a run of ``script_path`` waits for ``agent_id`` to collect it."""

    row = await db.fetch_one(
        "SELECT id FROM rmm_script_runs WHERE agent_id = %s AND script_path = %s AND status = 'queued' LIMIT 1",
        (agent_id, script_path),
    )
    return bool(row)


async def next_jobs_for_agent(agent_id: int, *, limit: int = 5) -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        "SELECT id, script_name, script_path, language, script_content, content_sha256, payload_encrypted, "
        "script_id, timeout_seconds, run_source, expires_at, allow_parallel, run_anyway, run_as FROM rmm_script_runs "
        "WHERE agent_id = %s AND status = 'queued' AND (scheduled_for IS NULL OR scheduled_for <= %s) "
        "ORDER BY CASE WHEN run_anyway = 1 AND run_source <> 'onboarding' THEN 0 ELSE 1 END, "
        "CASE WHEN run_next_at IS NULL THEN 1 ELSE 0 END, run_next_at DESC, queued_at, id LIMIT %s",
        (agent_id, _utcnow(), limit),
    )
    return [dict(row) for row in rows or []]


async def queue_states() -> dict[int, tuple[int, int, int, int]]:
    """Each agent with queued runs: (queued count, newest queued run ID, active
    count, run-next marker).

    Long-polls compare these instead of each querying the queue themselves; a
    change means a run was queued, moved to the front, or a blocking run finished.
    """
    rows = await db.fetch_all(
        "SELECT agent_id, SUM(CASE WHEN status = 'queued' THEN 1 ELSE 0 END) AS queued, "
        "MAX(CASE WHEN status = 'queued' THEN id ELSE 0 END) AS newest, "
        "SUM(CASE WHEN status = 'queued' THEN 0 ELSE 1 END) AS active, "
        "SUM(CASE WHEN status = 'queued' AND run_next_at IS NOT NULL THEN id ELSE 0 END) AS run_next "
        "FROM rmm_script_runs WHERE status IN ('queued', 'dispatched', 'running') AND agent_id IS NOT NULL "
        "GROUP BY agent_id",
    )
    # Agents with only executing runs are included too, so an aborted run
    # wakes the agent's poll on every worker and the agent stops it.
    return {
        int(row["agent_id"]): (
            int(row["queued"] or 0), int(row["newest"] or 0), int(row["active"] or 0), int(row["run_next"] or 0)
        )
        for row in rows or []
    }


async def has_queued_jobs(agent_id: int) -> bool:
    row = await db.fetch_one(
        "SELECT id FROM rmm_script_runs WHERE agent_id = %s AND status = 'queued' LIMIT 1", (agent_id,)
    )
    return bool(row)


@asynccontextmanager
async def _dispatch_lock(agent_id: int) -> AsyncIterator[bool]:
    # Local locking also protects SQLite, whose advisory lock is a no-op.
    lock = _dispatch_locks.setdefault(agent_id, asyncio.Lock())
    async with lock:
        if db.is_sqlite():
            yield True
        else:
            async with db.acquire_lock(f"rmm_dispatch_{agent_id}", timeout=0) as acquired:
                yield acquired


async def mark_dispatched(run_id: int, agent_id: int, *, expires_at: datetime | None) -> bool:
    """Claim in queue order, reserving exclusive runs across concurrent polls/workers."""

    async with _dispatch_lock(agent_id) as acquired:
        if not acquired:
            return False
        candidate = await db.fetch_one(
            "SELECT id, allow_parallel, run_anyway, run_source FROM rmm_script_runs "
            "WHERE id = %s AND agent_id = %s AND status = 'queued' "
            "AND (scheduled_for IS NULL OR scheduled_for <= %s)",
            (run_id, agent_id, _utcnow()),
        )
        if not candidate:
            return False
        run_anyway = bool(candidate.get("run_anyway")) and candidate.get("run_source") != "onboarding"
        if not run_anyway:
            # Runs scheduled for later wait aside and do not hold the queue.
            first = await db.fetch_one(
                "SELECT id FROM rmm_script_runs WHERE agent_id = %s AND status = 'queued' "
                "AND (scheduled_for IS NULL OR scheduled_for <= %s) "
                "AND (run_anyway = 0 OR run_source = 'onboarding') "
                "ORDER BY CASE WHEN run_next_at IS NULL THEN 1 ELSE 0 END, run_next_at DESC, queued_at, id LIMIT 1",
                (agent_id, _utcnow()),
            )
            if not first or int(first["id"]) != run_id:
                return False
            # A run past its result deadline no longer holds the queue, even
            # before the periodic sweep marks it timed out.
            active = await db.fetch_all(
                "SELECT allow_parallel, run_source FROM rmm_script_runs "
                "WHERE agent_id = %s AND status IN ('dispatched', 'running') "
                "AND (run_anyway = 0 OR run_source = 'onboarding') "
                "AND (expires_at IS NULL OR expires_at >= %s)",
                (agent_id, _utcnow()),
            )
            parallel = bool(candidate.get("allow_parallel")) and candidate.get("run_source") != "onboarding"
            exclusive_active = any(
                not row.get("allow_parallel") or row.get("run_source") == "onboarding" for row in active
            )
            # Run Anyway uses no ordinary execution slots and blocks no other runs.
            if len(active) >= 4 or (active and (not parallel or exclusive_active)):
                return False
        claimed = await db.execute_rowcount(
            "UPDATE rmm_script_runs SET status = 'dispatched', dispatched_at = %s, expires_at = %s "
            "WHERE id = %s AND agent_id = %s AND status = 'queued'",
            (_utcnow(), expires_at, run_id, agent_id),
        )
        return claimed > 0


async def get_agent_run(run_id: int, agent_id: int) -> dict[str, Any] | None:
    row = await db.fetch_one(
        "SELECT id, script_id, script_name, company_id, asset_id, status, timeout_seconds, onboarding_run_id, "
        "run_source, script_content FROM rmm_script_runs WHERE id = %s AND agent_id = %s",
        (run_id, agent_id),
    )
    return dict(row) if row else None


async def mark_started(run_id: int) -> None:
    await db.execute(
        "UPDATE rmm_script_runs SET status = 'running', started_at = %s "
        "WHERE id = %s AND status IN ('queued', 'dispatched')",
        (_utcnow(), run_id),
    )


async def update_run_output(run_id: int, agent_id: int, *, stdout: str, stderr: str) -> bool:
    """Replace a live snapshot only for the owning agent's executing run."""
    updated = await db.execute_rowcount(
        "UPDATE rmm_script_runs SET stdout = %s, stderr = %s "
        "WHERE id = %s AND agent_id = %s AND status IN ('dispatched', 'running')",
        (stdout, stderr, run_id, agent_id),
    )
    if updated:
        return True
    # MySQL reports zero changed rows for an identical retry.
    run = await get_agent_run(run_id, agent_id)
    return bool(run and run["status"] in ("dispatched", "running"))


async def finish_run(
    run_id: int,
    *,
    status: str,
    exit_code: int | None,
    stdout: str,
    stderr: str,
    custom_values: list[dict[str, Any]],
    error_message: str | None,
) -> None:
    """Store the result and clear the encrypted values the agent no longer needs
    (a failed built-in run keeps them for a while, so it can be retried)."""

    await db.execute(
        "UPDATE rmm_script_runs SET status = %s, exit_code = %s, stdout = %s, stderr = %s, "
        "custom_values_json = %s, error_message = %s, completed_at = %s, "
        "payload_encrypted = CASE WHEN %s IN ('failed', 'timed_out') AND script_id IS NULL "
        "AND onboarding_run_id IS NULL AND run_source IN ('command', 'software', 'patch', 'update_scan', "
        "'printer_scan', 'printer_action', 'tray_repair', 'agent_uninstall') "
        "THEN payload_encrypted ELSE NULL END WHERE id = %s",
        (status, exit_code, stdout, stderr, json.dumps(custom_values), error_message, _utcnow(), status, run_id),
    )


async def record_ticket_run(*, run_id: int, ticket_id: int, batch_id: str, success_status: str | None) -> None:
    """Remember the ticket a ticket automation queued ``run_id`` for."""

    await db.execute(
        "INSERT INTO rmm_ticket_script_runs (run_id, ticket_id, batch_id, success_status, created_at) "
        "VALUES (%s, %s, %s, %s, %s)",
        (run_id, ticket_id, batch_id, success_status, _utcnow()),
    )


async def get_ticket_run(run_id: int) -> dict[str, Any] | None:
    row = await db.fetch_one(
        "SELECT run_id, ticket_id, batch_id, success_status FROM rmm_ticket_script_runs WHERE run_id = %s",
        (run_id,),
    )
    return dict(row) if row else None


async def claim_ticket_run_report(run_id: int) -> bool:
    """Mark the run's outcome as posted to its ticket; False when it already was."""

    return await db.execute_rowcount(
        "UPDATE rmm_ticket_script_runs SET reported_at = %s WHERE run_id = %s AND reported_at IS NULL",
        (_utcnow(), run_id),
    ) > 0


async def unreported_ticket_runs(*, limit: int = 50) -> list[int]:
    """Ticket automation runs that finished without the agent reporting back
    (expired, cancelled, aborted or timed out by the server) and are not yet posted."""

    rows = await db.fetch_all(
        "SELECT t.run_id FROM rmm_ticket_script_runs t JOIN rmm_script_runs r ON r.id = t.run_id "
        "WHERE t.reported_at IS NULL AND r.status IN ('expired', 'cancelled', 'timed_out', 'aborted') "
        "ORDER BY t.run_id LIMIT %s",
        (limit,),
    )
    return [int(row["run_id"]) for row in rows or []]


async def ticket_batch_statuses(batch_id: str) -> list[str]:
    """The status of each run one ticket automation action queued."""

    rows = await db.fetch_all(
        "SELECT r.status FROM rmm_ticket_script_runs t JOIN rmm_script_runs r ON r.id = t.run_id "
        "WHERE t.batch_id = %s",
        (batch_id,),
    )
    return [str(row["status"]) for row in rows or []]


async def run_next(run_id: int) -> bool:
    """Move a queued run to the front of its device's queue, dropping any
    run-later time. It still waits for a script the device is already running."""

    moved = await db.execute_rowcount(
        "UPDATE rmm_script_runs SET run_next_at = %s, scheduled_for = NULL "
        "WHERE id = %s AND status = 'queued'",
        (_utcnow(), run_id),
    )
    return moved > 0


async def replay_run(run_id: int, *, requested_by_user_id: int | None, expires_at: datetime) -> int | None:
    """Queue a failed built-in run again with the values it was sent with.

    The values move to the new run, so each failure is retried once; ``None``
    when the run has none left (already retried, or kept past REPLAY_RETENTION)."""

    row = await db.fetch_one(
        "SELECT script_name, script_path, language, script_content, content_sha256, agent_id, company_id, "
        "asset_id, inputs_json, payload_encrypted, timeout_seconds, run_source, allow_parallel, run_anyway, "
        "run_as, queue_timeout_seconds FROM rmm_script_runs WHERE id = %s AND payload_encrypted IS NOT NULL "
        "AND script_id IS NULL AND status IN ('expired', 'timed_out', 'failed', 'aborted')",
        (run_id,),
    )
    if not row:
        return None
    claimed = await db.execute_rowcount(
        "UPDATE rmm_script_runs SET payload_encrypted = NULL WHERE id = %s AND payload_encrypted IS NOT NULL",
        (run_id,),
    )
    if not claimed:
        return None
    return await db.execute_returning_lastrowid(
        "INSERT INTO rmm_script_runs (script_id, script_name, script_path, language, script_content, "
        "content_sha256, agent_id, company_id, asset_id, requested_by_user_id, status, inputs_json, "
        "payload_encrypted, timeout_seconds, queued_at, expires_at, run_source, allow_parallel, run_anyway, "
        "run_as, queue_timeout_seconds) "
        "VALUES (NULL, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'queued', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (
            row["script_name"], row["script_path"], row["language"], row["script_content"],
            row["content_sha256"], row["agent_id"], row["company_id"], row["asset_id"], requested_by_user_id,
            row["inputs_json"], row["payload_encrypted"], row["timeout_seconds"], _utcnow(), expires_at,
            row["run_source"], row["allow_parallel"], row["run_anyway"], row["run_as"],
            row["queue_timeout_seconds"],
        ),
    )


async def cancel_run(run_id: int) -> bool:
    """Cancel a run the device has not collected yet."""

    cancelled = await db.execute_rowcount(
        "UPDATE rmm_script_runs SET status = 'cancelled', completed_at = %s, payload_encrypted = NULL "
        "WHERE id = %s AND status = 'queued'",
        (_utcnow(), run_id),
    )
    return cancelled > 0


async def abort_run(run_id: int, *, error_message: str) -> bool:
    """Stop a run the device collected; its agent is told to stop the script."""

    aborted = await db.execute_rowcount(
        "UPDATE rmm_script_runs SET status = 'aborted', error_message = %s, completed_at = %s, "
        "payload_encrypted = CASE WHEN script_id IS NULL AND onboarding_run_id IS NULL AND run_source IN ("
        "'command', 'software', 'patch', 'update_scan', 'printer_scan', 'printer_action', 'tray_repair', "
        "'agent_uninstall') THEN payload_encrypted ELSE NULL END "
        "WHERE id = %s AND status IN ('dispatched', 'running')",
        (error_message, _utcnow(), run_id),
    )
    return aborted > 0


async def stopped_agent_runs(agent_id: int, run_ids: Iterable[int]) -> list[int]:
    """Which of the runs the agent is executing MyPortal has already finished
    (aborted, or timed out by the server), so the agent stops them."""

    stopped: list[int] = []
    # An agent executes at most a handful of runs, so these are few key lookups.
    for run_id in sorted({int(run_id) for run_id in run_ids}):
        row = await db.fetch_one(
            "SELECT status FROM rmm_script_runs WHERE id = %s AND agent_id = %s", (run_id, agent_id)
        )
        if row and row["status"] not in ACTIVE_RUN_STATUSES:
            stopped.append(run_id)
    return stopped


async def lost_agent_runs(agent_id: int, executing: Iterable[int]) -> list[int]:
    """Runs MyPortal thinks the agent is executing that the agent says it is not."""

    rows = await db.fetch_all(
        "SELECT id FROM rmm_script_runs WHERE agent_id = %s AND status IN ('dispatched', 'running')",
        (agent_id,),
    )
    keep = {int(run_id) for run_id in executing}
    return [int(row["id"]) for row in rows or [] if int(row["id"]) not in keep]


async def fail_lost_run(run_id: int, *, error_message: str) -> bool:
    """Close a run its agent no longer has, keeping any live output it sent."""

    failed = await db.execute_rowcount(
        "UPDATE rmm_script_runs SET status = 'failed', error_message = %s, completed_at = %s, "
        "payload_encrypted = CASE WHEN script_id IS NULL AND onboarding_run_id IS NULL AND run_source IN ("
        "'command', 'software', 'patch', 'update_scan', 'printer_scan', 'printer_action', 'tray_repair', "
        "'agent_uninstall') THEN payload_encrypted ELSE NULL END "
        "WHERE id = %s AND status IN ('dispatched', 'running')",
        (error_message, _utcnow(), run_id),
    )
    return failed > 0


async def expire_stale_runs(now: datetime | None = None) -> int:
    """Close runs whose agent never collected them, or never reported back."""

    now = now or _utcnow()
    return await db.execute_rowcount(
        "UPDATE rmm_script_runs SET "
        "error_message = CASE WHEN status = 'queued' "
        "THEN 'The device did not collect the script before it expired.' "
        "ELSE 'The device did not report a result in time.' END, "
        "status = CASE WHEN status = 'queued' THEN 'expired' ELSE 'timed_out' END, "
        "completed_at = %s, payload_encrypted = CASE WHEN script_id IS NULL AND onboarding_run_id IS NULL "
        "AND run_source IN ('command', 'software', 'patch', 'update_scan', 'printer_scan', 'printer_action', "
        "'tray_repair', 'agent_uninstall') THEN payload_encrypted ELSE NULL END "
        "WHERE status IN ('queued', 'dispatched', 'running') "
        "AND expires_at IS NOT NULL AND expires_at < %s",
        (now, now),
    )


async def purge_replay_values(now: datetime | None = None) -> int:
    """Clear the values failed built-in runs kept for Retry once REPLAY_RETENTION has passed."""

    now = now or _utcnow()
    return await db.execute_rowcount(
        "UPDATE rmm_script_runs SET payload_encrypted = NULL WHERE payload_encrypted IS NOT NULL "
        "AND status NOT IN ('queued', 'dispatched', 'running') AND completed_at < %s",
        (now - REPLAY_RETENTION,),
    )


# --------------------------------------------------------------------------- #
# Gitea accounts for MyPortal sign-in
# --------------------------------------------------------------------------- #


async def get_gitea_account(user_id: int) -> dict[str, Any] | None:
    return await db.fetch_one("SELECT * FROM rmm_gitea_accounts WHERE user_id = %s", (user_id,))


async def save_gitea_account(user_id: int, login: str, permission: str) -> None:
    now = _utcnow()
    # One atomic write avoids a second pool checkout and first-sign-in races
    # between workers. Keep an established login stable across email changes.
    if db.is_sqlite():
        sql = (
            "INSERT INTO rmm_gitea_accounts (user_id, gitea_login, permission, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET permission = excluded.permission, updated_at = excluded.updated_at"
        )
    else:
        sql = (
            "INSERT INTO rmm_gitea_accounts (user_id, gitea_login, permission, created_at, updated_at) "
            "VALUES (%s, %s, %s, %s, %s) "
            "ON DUPLICATE KEY UPDATE permission = VALUES(permission), updated_at = VALUES(updated_at)"
        )
    await db.execute(sql, (user_id, login, permission, now, now))


async def list_gitea_accounts() -> list[dict[str, Any]]:
    return await db.fetch_all("SELECT * FROM rmm_gitea_accounts ORDER BY user_id")
