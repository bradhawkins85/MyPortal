"""Move RustDesk installs that did not come from Chocolatey under Chocolatey.

Chocolatey cannot install over the RustDesk .exe MyPortal used to download from
GitHub (the MSI fails with 1603), so ``rmm_builtin/rustdesk_choco_convert.ps1``
backs the old install up, replaces it and restores it if that fails. A device is
retried with growing delays until the script reports ``managed``, ``converted``
or ``absent``. Offline devices and devices someone is connected to are left alone
and tried again later, without counting against the backoff.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

from app.core.config import get_settings
from app.core.logging import log_error, log_info, log_warning
from app.repositories import rmm as rmm_repo
from app.repositories import rmm_rustdesk_conversions as repo
from app.security.encryption import encrypt_secret
from app.services import rmm_remote_control, rmm_scripts

RUN_SOURCE = "rustdesk_choco"
BASE_DELAY = timedelta(minutes=15)
MAX_DELAY = timedelta(hours=24)
BUSY_DELAY = timedelta(minutes=10)
OFFLINE_DELAY = timedelta(minutes=30)
BATCH_SIZE = 25
RUN_TIMEOUT_SECONDS = 1800
QUEUE_LIFETIME = timedelta(hours=2)
DONE_OUTCOMES = {"managed", "converted", "absent", "unmanaged-by-choice"}
_MARKER = re.compile(r"^RUSTDESK_CONVERSION:\s*([a-z-]+)\s*$", re.MULTILINE)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def retry_delay(attempts: int) -> timedelta:
    """15 minutes after the first failure, doubling up to a day."""

    return min(MAX_DELAY, BASE_DELAY * (2 ** min(max(0, attempts - 1), 10)))


def outcome_of(stdout: str | None) -> str | None:
    found = _MARKER.findall(stdout or "")
    return found[-1] if found else None


def _failure_reason(run: Mapping[str, Any]) -> str:
    reason = str(run.get("error_message") or "").strip()
    if not reason:
        lines = [line.strip() for line in str(run.get("stdout") or "").splitlines() if line.strip()]
        reason = lines[-1] if lines else f"The conversion script {run.get('status')}."
    return reason


async def _finish_running(row: Mapping[str, Any], now: datetime) -> None:
    agent_id = int(row["agent_id"])
    run = await rmm_repo.get_run(int(row["last_run_id"])) if row.get("last_run_id") else None
    if run is None:
        await repo.mark_retry(agent_id, next_attempt_at=now, error="The conversion run was not found.", count_attempt=False)
        return
    status = run["status"]
    if status in rmm_repo.ACTIVE_RUN_STATUSES:
        return
    if status == "completed":
        outcome = outcome_of(run.get("stdout"))
        if outcome in DONE_OUTCOMES:
            await repo.mark_done(agent_id, outcome)
            log_info("RustDesk conversion finished", agent_id=agent_id, outcome=outcome)
            return
        reason = "The conversion script finished without reporting a result."
    elif status in {"expired", "cancelled", "aborted"}:
        # Never started: the device was offline or the run was stopped. Not a failed attempt.
        await repo.mark_retry(agent_id, next_attempt_at=now + OFFLINE_DELAY,
                              error=f"The conversion run {status} before it ran.", count_attempt=False)
        return
    else:
        reason = _failure_reason(run)
    attempts = int(row.get("attempts") or 0) + 1
    await repo.mark_retry(agent_id, next_attempt_at=now + retry_delay(attempts), error=reason, count_attempt=True)
    log_warning("RustDesk conversion failed; will retry", agent_id=agent_id, attempts=attempts, error=reason)


async def _queue(agent: Mapping[str, Any], *, expires_at: datetime | None) -> int:
    script = rmm_remote_control.builtin_rustdesk_conversion_script()
    problem = rmm_scripts.device_problem(script, agent)
    if problem:
        raise rmm_scripts.RunRequestError({"device": problem})
    env = rmm_remote_control._rustdesk_env()
    installer_url = (get_settings().rustdesk_installer_url or "").strip()
    if installer_url:
        env["RUSTDESK_INSTALLER_URL"] = installer_url
    # Queued normally (not Run Anyway) so it waits behind patch runs that also use Chocolatey.
    run_id = await rmm_repo.create_run(
        script=script,
        content=script["content"],
        agent_id=int(agent["id"]),
        company_id=int(agent["company_id"]),
        asset_id=int(agent["asset_id"]) if agent.get("asset_id") is not None else None,
        requested_by_user_id=None,
        inputs=[],
        payload_encrypted=encrypt_secret(json.dumps({"parameters": {}, "parameter_order": [], "env": env})),
        timeout_seconds=RUN_TIMEOUT_SECONDS,
        expires_at=expires_at,
        run_source=RUN_SOURCE,
    )
    rmm_scripts.notify_agent(int(agent["id"]))
    return run_id


async def _start(row: Mapping[str, Any], now: datetime, *, requested: bool = False) -> None:
    """Queue one device's conversion.

    A conversion someone ``requested`` joins the device's queue behind its other
    scripts and waits there like any script. The background job instead leaves
    busy devices for a later pass. Neither interrupts an open RustDesk session.
    """

    agent_id = int(row["agent_id"])
    agent = await rmm_repo.get_agent(agent_id)
    if not agent or agent.get("status") != "active" or str(agent.get("os") or "").lower() != "windows":
        await repo.mark_retry(agent_id, next_attempt_at=now + OFFLINE_DELAY, error="The agent is not an active Windows agent.",
                              count_attempt=False)
        return
    busy = None
    if agent.get("asset_id") is not None and await repo.asset_has_live_session(int(agent["asset_id"]), now):
        busy = "Someone has a RustDesk session open on this device; trying again soon."
    elif not requested and await repo.agent_has_active_run(agent_id):
        busy = "The device is busy; trying again soon."
    if busy:
        await repo.mark_retry(agent_id, next_attempt_at=now + BUSY_DELAY, error=busy, count_attempt=False)
        return
    try:
        run_id = await _queue(agent, expires_at=None if requested else _utcnow() + QUEUE_LIFETIME)
    except rmm_scripts.RunRequestError as exc:
        reason = next(iter(exc.errors.values()), "The conversion cannot run on this device.")
        attempts = int(row.get("attempts") or 0) + 1
        await repo.mark_retry(agent_id, next_attempt_at=now + retry_delay(attempts), error=str(reason), count_attempt=True)
        return
    await repo.mark_running(agent_id, run_id)


async def process(now: datetime | None = None) -> None:
    """One scheduler pass: pick up new devices, settle finished runs, start due ones."""

    now = now or _utcnow()
    await repo.seed(now)
    for row in await repo.list_running():
        try:
            await _finish_running(row, now)
        except Exception as exc:  # noqa: BLE001 - one device never stops the rest
            log_error("RustDesk conversion check failed", agent_id=row.get("agent_id"), error=str(exc))
    for row in await repo.list_due(now, BATCH_SIZE):
        try:
            await _start(row, now)
        except Exception as exc:  # noqa: BLE001
            log_error("RustDesk conversion could not start", agent_id=row.get("agent_id"), error=str(exc))


CHOCOLATEY_OUTCOMES = {"managed", "converted"}


def conversion_blocked_reason() -> str | None:
    """Why a conversion would change nothing, when ``RUSTDESK_INSTALLER_URL`` keeps the legacy installer."""

    if (get_settings().rustdesk_installer_url or "").strip():
        return ("RUSTDESK_INSTALLER_URL is set in the .env file, so devices keep the RustDesk installer it points to. "
                "Remove it to move devices to Chocolatey.")
    return None


def _describe(row: Mapping[str, Any]) -> dict[str, Any]:
    item = dict(row)
    outcome = item.get("outcome")
    status = item.get("conversion_status")
    is_windows = str(item.get("os") or "").lower() == "windows"
    item["installation"] = "chocolatey" if outcome in CHOCOLATEY_OUTCOMES else "legacy"
    item["installation_label"] = "Chocolatey" if item["installation"] == "chocolatey" else "Legacy"
    item["version_label"] = (item.get("version") or "").strip() or "Unknown"
    item["name"] = item.get("asset_name") or item.get("hostname") or f"Agent {item['agent_id']}"
    if not is_windows:
        state, variant = "Windows only", "neutral"
    elif status == "running":
        state, variant = "Converting", "info"
    elif status == "done" and outcome in CHOCOLATEY_OUTCOMES:
        state, variant = ("Converted" if outcome == "converted" else "Already on Chocolatey"), "success"
    elif status == "done" and outcome == "unmanaged-by-choice":
        state, variant = "Kept by RUSTDESK_INSTALLER_URL", "neutral"
    elif status == "pending" and item.get("last_error"):
        state, variant = "Retrying", "warning"
    elif status == "pending":
        state, variant = "Waiting to convert", "neutral"
    else:
        state, variant = "Not checked yet", "neutral"
    item["conversion_label"], item["conversion_variant"] = state, variant
    available = is_windows and status != "running"
    item["can_convert"] = available and item["installation"] == "legacy"
    # The script leaves a healthy Chocolatey install alone and converts one marked by mistake.
    item["can_recheck"] = available and item["installation"] == "chocolatey"
    return item


def _version_key(version: str) -> tuple:
    parts = re.split(r"[.\-+]", version)
    return tuple((0, int(part), "") if part.isdigit() else (1, 0, part) for part in parts)


async def list_installations() -> dict[str, Any]:
    """RustDesk installs on active agents, grouped by version for the installations page."""

    items = [_describe(row) for row in await repo.list_installations()]
    versions: dict[str, dict[str, Any]] = {}
    for item in items:
        group = versions.setdefault(item["version_label"], {"version": item["version_label"], "total": 0,
                                                            "chocolatey": 0, "legacy": 0})
        group["total"] += 1
        group[item["installation"]] += 1
    known = sorted((group for group in versions.values() if group["version"] != "Unknown"),
                   key=lambda group: _version_key(group["version"]), reverse=True)
    ordered = known + [group for group in versions.values() if group["version"] == "Unknown"]
    return {
        "devices": items,
        "versions": ordered,
        "total": len(items),
        "chocolatey": sum(1 for item in items if item["installation"] == "chocolatey"),
        "legacy": sum(1 for item in items if item["installation"] == "legacy"),
        "converting": sum(1 for item in items if item.get("conversion_status") == "running"),
    }


async def available_action(agent: Mapping[str, Any] | None) -> str | None:
    """``convert`` for a RustDesk install not from Chocolatey, ``recheck`` for one marked as Chocolatey, or None."""

    if not agent or str(agent.get("os") or "").lower() != "windows" or conversion_blocked_reason():
        return None
    row = await repo.get_installation(int(agent["id"]))
    if not row:
        return None
    item = _describe(row)
    return "convert" if item["can_convert"] else "recheck" if item["can_recheck"] else None


async def convert_now(agent_ids: list[int], now: datetime | None = None) -> dict[str, list[int]]:
    """Queue the conversion straight away on each active Windows agent; report what was skipped."""

    now = now or _utcnow()
    wanted, skipped = [], []
    for agent_id in dict.fromkeys(int(agent_id) for agent_id in agent_ids):
        agent = await rmm_repo.get_agent(agent_id)
        if not agent or agent.get("status") != "active" or str(agent.get("os") or "").lower() != "windows":
            skipped.append(agent_id)
            continue
        wanted.append(agent_id)
    await repo.request_now(wanted, now)
    queued = []
    for agent_id in wanted:
        row = await repo.get(agent_id)
        if not row or row.get("status") != "pending":
            skipped.append(agent_id)
            continue
        try:
            await _start(row, now, requested=True)
        except Exception as exc:  # noqa: BLE001 - one device never stops the rest
            log_error("RustDesk conversion could not start", agent_id=agent_id, error=str(exc))
        queued.append(agent_id)
    return {"queued": queued, "skipped": skipped}
