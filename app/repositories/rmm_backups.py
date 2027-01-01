"""Storage for backup jobs found by the RMM agent (:mod:`app.services.rmm_backups`)."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Iterable, Mapping

from app.core.database import db

SETTINGS_ID = 1


async def get_settings() -> dict[str, Any] | None:
    return await db.fetch_one(
        "SELECT is_enabled, alert_no_success_days FROM backup_discovery_settings WHERE id = %s", (SETTINGS_ID,))


async def save_settings(*, enabled: bool, alert_no_success_days: int | None, user_id: int | None, now: datetime) -> None:
    values = (int(enabled), alert_no_success_days, user_id, now, SETTINGS_ID)
    if await get_settings() is not None:
        await db.execute("UPDATE backup_discovery_settings SET is_enabled = %s, alert_no_success_days = %s, "
                         "updated_by_user_id = %s, updated_at = %s WHERE id = %s", values)
        return
    await db.execute("INSERT INTO backup_discovery_settings (is_enabled, alert_no_success_days, updated_by_user_id, "
                     "updated_at, id) VALUES (%s, %s, %s, %s, %s)", values)


# --------------------------------------------------------------------------- #
# Devices and their latest check
# --------------------------------------------------------------------------- #


async def list_devices(*, company_id: int | None = None, agent_id: int | None = None, run_source: str | None = None,
                       seen_after: datetime | None = None, requested_before: datetime | None = None,
                       limit: int = 100) -> list[dict[str, Any]]:
    """Windows servers, Windows PCs with a supported backup product, and Proxmox hosts. With ``requested_before``,
    only the ones due a check."""

    clauses: list[str] = []
    params: list[Any] = ["%windows%server%", "%windows%server%", "%server%", "%veeam backup%", "%veeam agent%", "%shadowprotect%",
                         "%imagemanager%", '%"proxmox": {%']
    if company_id is not None:
        clauses.append("AND g.company_id = %s")
        params.append(company_id)
    if agent_id is not None:
        clauses.append("AND g.id = %s")
        params.append(agent_id)
    if requested_before is not None:
        clauses.append("AND g.last_seen_utc >= %s AND (s.requested_at IS NULL OR s.requested_at <= %s) "
                       "AND NOT EXISTS (SELECT 1 FROM rmm_script_runs r WHERE r.agent_id = g.id AND r.run_source = %s "
                       "AND r.status IN ('queued', 'dispatched', 'running'))")
        params += [seen_after, requested_before, run_source]
    params.append(int(limit))
    # Only the fixed clauses above are joined; every value is bound.
    sql = (
        "SELECT g.* FROM rmm_agents g JOIN companies c ON c.id = g.company_id "  # nosec B608
        "LEFT JOIN rmm_device_inventory i ON i.agent_id = g.id LEFT JOIN assets a ON a.id = g.asset_id "
        "LEFT JOIN rmm_backup_scans s ON s.agent_id = g.id AND s.company_id = g.company_id "
        "WHERE g.status = 'active' AND COALESCE(c.archived, 0) = 0 "
        # The two tables can have different collations, so their names are compared one at a time.
        "AND ((LOWER(g.os) = 'windows' AND (LOWER(i.os_name) LIKE %s OR (i.os_name IS NULL AND LOWER(a.os_name) LIKE %s) "
        "OR LOWER(COALESCE(g.os_version, '')) LIKE %s "
        "OR EXISTS (SELECT 1 FROM rmm_device_software w WHERE w.agent_id = g.id AND (LOWER(w.name) LIKE %s "
        "OR LOWER(w.name) LIKE %s OR LOWER(w.name) LIKE %s OR LOWER(w.name) LIKE %s)))) "
        # Only a Proxmox VE host's inventory has this section. A Proxmox Backup Server is known by its package.
        "OR (LOWER(g.os) = 'linux' AND (i.details_json LIKE %s OR EXISTS (SELECT 1 FROM rmm_device_software p "
        "WHERE p.agent_id = g.id AND p.name = 'proxmox-backup-server')))) "
        + " ".join(clauses)
        + " ORDER BY s.requested_at IS NOT NULL, s.requested_at, g.id LIMIT %s"
    )
    return [dict(row) for row in await db.fetch_all(sql, tuple(params)) or []]


async def get_scan(agent_id: int, company_id: int) -> dict[str, Any] | None:
    row = await db.fetch_one("SELECT * FROM rmm_backup_scans WHERE agent_id = %s AND company_id = %s",
                             (agent_id, company_id))
    if not row:
        return None
    item = dict(row)
    raw = item.pop("products_json", None)
    item["products"] = json.loads(raw) if raw else []
    return item


async def _ensure_scan(agent_id: int, company_id: int) -> None:
    row = await db.fetch_one("SELECT company_id FROM rmm_backup_scans WHERE agent_id = %s", (agent_id,))
    if row and int(row["company_id"]) == company_id:
        return
    # A device moved to another company starts afresh there.
    await db.execute("DELETE FROM rmm_backup_scans WHERE agent_id = %s", (agent_id,))
    await db.execute("INSERT INTO rmm_backup_scans (agent_id, company_id) VALUES (%s, %s)", (agent_id, company_id))


async def mark_requested(agent_id: int, company_id: int, now: datetime) -> None:
    await _ensure_scan(agent_id, company_id)
    await db.execute("UPDATE rmm_backup_scans SET requested_at = %s WHERE agent_id = %s", (now, agent_id))


async def save_scan(agent_id: int, company_id: int, *, products: list[dict[str, Any]], now: datetime) -> None:
    await _ensure_scan(agent_id, company_id)
    await db.execute("UPDATE rmm_backup_scans SET products_json = %s, problem = NULL, received_at = %s WHERE agent_id = %s",
                     (json.dumps(products), now, agent_id))


async def save_problem(agent_id: int, company_id: int, problem: str) -> None:
    """A check that didn't answer; the last answer stays."""

    await _ensure_scan(agent_id, company_id)
    await db.execute("UPDATE rmm_backup_scans SET problem = %s WHERE agent_id = %s", (problem[:500], agent_id))


async def prune_runs(agent_id: int, *, run_source: str, before_run_id: int, failed_before: datetime) -> None:
    """Hourly checks would fill the script history, so earlier successful ones and old failures are removed."""

    await db.execute(
        "DELETE FROM rmm_script_runs WHERE agent_id = %s AND run_source = %s AND id < %s "
        "AND status NOT IN ('queued', 'dispatched', 'running') AND (status = 'completed' OR COALESCE(completed_at, queued_at) < %s)",
        (agent_id, run_source, before_run_id, failed_before),
    )


# --------------------------------------------------------------------------- #
# Where each job was found
# --------------------------------------------------------------------------- #


async def list_sources(company_id: int) -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        "SELECT s.*, j.name, j.is_active, j.pass_protection, j.archived_at FROM backup_job_sources s "
        "JOIN backup_jobs j ON j.id = s.backup_job_id WHERE s.company_id = %s AND j.company_id = %s ORDER BY j.name, j.id",
        (company_id, company_id),
    )
    return [dict(row) for row in rows or []]


async def list_unlinked_jobs(company_id: int) -> list[dict[str, Any]]:
    """Jobs a found one can take over. Not an archived one, which would hide the found job."""

    rows = await db.fetch_all(
        "SELECT j.id, j.name, j.description, j.is_active, j.pass_protection FROM backup_jobs j "
        "LEFT JOIN backup_job_sources s ON s.backup_job_id = j.id "
        "WHERE j.company_id = %s AND s.backup_job_id IS NULL AND j.archived_at IS NULL ORDER BY j.name, j.id",
        (company_id,),
    )
    return [dict(row) for row in rows or []]


async def add_source(job_id: int, values: Mapping[str, Any]) -> None:
    # A job moved to another company keeps no link to the device it came from.
    await db.execute("DELETE FROM backup_job_sources WHERE backup_job_id = %s", (job_id,))
    await db.execute(
        "INSERT INTO backup_job_sources (backup_job_id, company_id, agent_id, asset_id, device_name, product, external_key, "
        "job_name, awaiting_enable, watched_since, last_seen_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (job_id, values["company_id"], values["agent_id"], values["asset_id"], values["device_name"], values["product"],
         values["external_key"], values["job_name"], int(values["awaiting_enable"]), values["now"], values["now"]),
    )


async def update_source(job_id: int, values: Mapping[str, Any]) -> None:
    await db.execute(
        "UPDATE backup_job_sources SET agent_id = %s, asset_id = %s, device_name = %s, job_name = %s, job_type = %s, "
        "is_enabled = %s, is_running = %s, problem = %s, last_seen_at = %s, missing_since = NULL WHERE backup_job_id = %s",
        (values["agent_id"], values["asset_id"], values["device_name"], values["job_name"], values["job_type"],
         int(values["is_enabled"]), int(values["is_running"]), values["problem"], values["now"], job_id),
    )


async def save_run(job_id: int, *, run_key: str, ended: datetime, result: str, message: str, success: bool) -> None:
    await db.execute(
        "UPDATE backup_job_sources SET run_key = %s, last_run_at = %s, last_result = %s, last_message = %s, "
        "last_success_at = CASE WHEN %s = 1 THEN %s ELSE last_success_at END WHERE backup_job_id = %s",
        (run_key, ended, result, message, int(success), ended, job_id),
    )


async def mark_missing(job_ids: Iterable[int], now: datetime) -> None:
    ids = [(now, int(job_id)) for job_id in job_ids]
    if ids:
        await db.execute_many(
            "UPDATE backup_job_sources SET missing_since = %s, is_running = 0 WHERE backup_job_id = %s "
            "AND missing_since IS NULL", ids)


async def release_other_companies(agent_id: int, company_id: int, now: datetime) -> None:
    """A device moved to this company no longer runs the jobs it had in the one it left."""

    await db.execute(
        "UPDATE backup_job_sources SET agent_id = NULL, asset_id = NULL, is_running = 0, "
        "missing_since = COALESCE(missing_since, %s) WHERE agent_id = %s AND company_id <> %s",
        (now, agent_id, company_id),
    )
    # Nor a job an admin moved to another company.
    await db.execute(
        "DELETE FROM backup_job_sources WHERE agent_id = %s AND backup_job_id IN "
        "(SELECT id FROM backup_jobs WHERE company_id <> %s)",
        (agent_id, company_id),
    )


async def move_source(from_job_id: int, to_job_id: int) -> None:
    await db.execute("UPDATE backup_job_sources SET backup_job_id = %s, awaiting_enable = 0 WHERE backup_job_id = %s",
                     (to_job_id, from_job_id))


async def remove_source(job_id: int) -> None:
    await db.execute("DELETE FROM backup_job_sources WHERE backup_job_id = %s", (job_id,))


# --------------------------------------------------------------------------- #
# Backups held by a Proxmox Backup Server
# --------------------------------------------------------------------------- #


async def save_snapshots(job_id: int, snapshot_keys: Iterable[str], *, now: datetime, forget_before: datetime) -> None:
    for key in snapshot_keys:
        await db.execute("DELETE FROM backup_job_snapshots WHERE backup_job_id = %s AND snapshot_key = %s", (job_id, key))
        await db.execute("INSERT INTO backup_job_snapshots (backup_job_id, snapshot_key, reported_at) VALUES (%s, %s, %s)",
                         (job_id, key, now))
    await db.execute("DELETE FROM backup_job_snapshots WHERE backup_job_id = %s AND reported_at < %s", (job_id, forget_before))


async def list_snapshot_claims() -> list[dict[str, Any]]:
    """Which job made each snapshot, in every company: one server can hold several companies' backups."""

    rows = await db.fetch_all(
        "SELECT n.snapshot_key, n.backup_job_id, j.company_id, j.name, j.archived_at FROM backup_job_snapshots n "
        "JOIN backup_jobs j ON j.id = n.backup_job_id", ())
    return [dict(row) for row in rows or []]


async def list_server_links(agent_id: int) -> dict[str, int]:
    rows = await db.fetch_all("SELECT l.external_key, l.backup_job_id FROM backup_server_links l "
                              "JOIN backup_jobs j ON j.id = l.backup_job_id WHERE l.agent_id = %s", (agent_id,))
    return {row["external_key"]: int(row["backup_job_id"]) for row in rows or []}


async def save_server_link(agent_id: int, external_key: str, *, job_id: int, place: str, now: datetime,
                           fresh_after: datetime) -> None:
    await db.execute("DELETE FROM backup_server_links WHERE agent_id = %s AND external_key = %s", (agent_id, external_key))
    await db.execute("INSERT INTO backup_server_links (agent_id, external_key, backup_job_id, place, matched_at) VALUES (%s, %s, %s, %s, %s)",
                     (agent_id, external_key, job_id, place, now))
    rows = await db.fetch_all("SELECT place FROM backup_server_links WHERE backup_job_id = %s AND matched_at >= %s ORDER BY place",
                              (job_id, fresh_after))
    places = "; ".join(dict.fromkeys(row["place"] for row in rows or []))
    await db.execute("UPDATE backup_job_sources SET stored_on = %s WHERE backup_job_id = %s", (places[:255], job_id))


async def move_server_links(from_job_id: int, to_job_id: int) -> None:
    await db.execute("UPDATE backup_server_links SET backup_job_id = %s WHERE backup_job_id = %s", (to_job_id, from_job_id))
