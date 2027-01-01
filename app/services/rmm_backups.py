"""Backup jobs found and checked by the RMM agent.

A built-in check runs every hour as a ``backup_scan`` run: ``rmm_builtin/backups.ps1`` on
each connected Windows server and on Windows PCs with a supported backup product, and
``rmm_builtin/backups_proxmox.sh`` on Proxmox hosts. On Proxmox VE each guest counts as a job. On Proxmox Backup
Server so do received backups that :mod:`app.services.rmm_backup_servers` can't link to a guest. It reports the
backup jobs on the device and how each last ran, as one ``##myportal-backups=`` line. :func:`capture` takes that line out of the run's
output and updates Backup history: a new job is added, or takes over the one job that
clearly means the same backup, and each run is stored on the day it finished.

A check that fails never marks a backup as failed. Only MyPortal's own runs can
report jobs, and only in the agent's own company.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping

from app.core.database import db
from app.core.logging import log_info, log_warning
from app.repositories import backup_jobs as jobs_repo
from app.repositories import rmm as rmm_repo
from app.repositories import rmm_backups as repo
from app.security.encryption import encrypt_secret
from app.services import audit as audit_service
from app.services import backup_jobs, rmm_backup_servers, rmm_scripts
from app.services.rmm_scripts import RunRequestError
from app.services.rmm_windows_updates import decode

RUN_SOURCE = "backup_scan"
MARKER = "##myportal-backups="
EVENT_SOURCE = "rmm-agent"
SCAN_INTERVAL = timedelta(hours=1)
SCANS_PER_TICK = 25
SCAN_TIMEOUT_SECONDS = 600
AUTO_SCAN_EXPIRY = timedelta(minutes=30)
MANUAL_SCAN_EXPIRY = timedelta(hours=24)
FAILED_RUNS_KEPT = timedelta(days=1)
# Far more than a server has; stops one device from filling Backup history.
MAX_JOBS = 300
DEFAULT_ALERT_DAYS = 3
MAX_ALERT_DAYS = 365

PRODUCTS = {
    "veeam": "Veeam Backup & Replication",
    "veeam_agent": "Veeam Agent",
    "shadowprotect": "ShadowProtect",
    "imagemanager": "StorageCraft ImageManager",
    "windows_backup": "Windows Server Backup",
    "proxmox": "Proxmox VE",
    "pbs": "Proxmox Backup Server",
    "pbs_backup": "Proxmox Backup Server",
}
# Jobs that can move between devices, with an ID that stays theirs.
MOVING_PRODUCTS = ("proxmox",)
# As in the scripts this replaces, a finished run without a clear result is a warning.
_RESULTS = {"success": "pass", "warning": "warn", "failed": "fail", "unknown": "warn"}
_DEFAULT_MESSAGES = {"success": "Backup finished successfully.", "warning": "Backup finished with a warning.",
                     "failed": "Backup failed.", "unknown": "Backup finished without a clear result."}

_BUILTIN = Path(__file__).parent / "rmm_builtin"
_SCRIPTS = {"windows": ("backups.ps1", "powershell"), "linux": ("backups_proxmox.sh", "bash")}
_MARKED_LINE = re.compile(re.escape(MARKER) + r"([^\r\n]*)\r?\n?")


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def _text(value: Any, limit: int) -> str:
    return " ".join(str(value or "").replace("\x00", "").split())[:limit].strip()


def _hash(value: Any) -> str:
    return hashlib.sha256(str(value).encode("utf-8", "replace")).hexdigest()


def _time(value: Any) -> datetime | None:
    try:
        parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
        return (parsed.astimezone(timezone.utc) if parsed.tzinfo else parsed).replace(tzinfo=None, microsecond=0)
    except (ValueError, OverflowError):
        return None


# --------------------------------------------------------------------------- #
# Settings
# --------------------------------------------------------------------------- #


async def get_settings() -> dict[str, Any]:
    row = await repo.get_settings()
    if row is None:
        return {"enabled": True, "alert_no_success_days": DEFAULT_ALERT_DAYS}
    days = row["alert_no_success_days"]
    return {"enabled": bool(row["is_enabled"]), "alert_no_success_days": int(days) if days else None}


async def save_settings(*, enabled: bool, alert_no_success_days: int | None, user_id: int | None) -> dict[str, Any]:
    if alert_no_success_days is not None and not 1 <= alert_no_success_days <= MAX_ALERT_DAYS:
        raise ValueError(f"Enter a number of days from 1 to {MAX_ALERT_DAYS}, or leave it empty for no ticket")
    await repo.save_settings(enabled=enabled, alert_no_success_days=alert_no_success_days, user_id=user_id, now=utcnow())
    return await get_settings()


# --------------------------------------------------------------------------- #
# Reading a check
# --------------------------------------------------------------------------- #


def take_marker(stdout: str) -> tuple[str, str | None]:
    """The output without the check's lines, and the last one's value."""

    found = _MARKED_LINE.findall(stdout or "")
    return _MARKED_LINE.sub("", stdout or ""), found[-1].strip() if found else None


def normalise(payload: Any) -> dict[str, Any]:
    """The products and jobs a check reported, dropping anything that isn't one."""

    if not isinstance(payload, Mapping) or not isinstance(payload.get("products"), list) or not isinstance(payload.get("jobs"), list):
        raise ValueError("the report has no list of backup jobs")
    products = {}
    for item in payload["products"]:
        if isinstance(item, Mapping) and item.get("key") in PRODUCTS:
            products[item["key"]] = {"key": item["key"], "lists_all": item.get("lists_all") is True,
                                     "problem": _text(item.get("problem"), 500) or None}
    jobs: dict[tuple[str, str], dict[str, Any]] = {}
    moved: dict[tuple[str, str], dict[str, Any]] = {}
    for item in payload["jobs"]:
        if not isinstance(item, Mapping) or item.get("product") not in products:
            continue
        name, external_id = _text(item.get("name"), 150), str(item.get("id") or "")
        if not name or not external_id:
            continue
        run = item.get("run") if isinstance(item.get("run"), Mapping) else {}
        ended = _time(run.get("ended"))
        result = run.get("result") if run.get("result") in _RESULTS else "unknown"
        key = _hash(external_id)
        snapshots = item.get("snapshots") if isinstance(item.get("snapshots"), list) else []
        # A guest that now runs on another node is that node's job. This one only knows how its last backup here went.
        found = moved if item["product"] in MOVING_PRODUCTS and item.get("moved") is True else jobs
        found.setdefault((item["product"], key), {
            "product": item["product"], "external_key": key, "name": name, "type": _text(item.get("type"), 100) or None,
            "enabled": item.get("enabled") is not False, "running": item.get("running") is True,
            "problem": _text(item.get("problem"), 500) or None,
            "run": {"ended": ended, "result": result, "message": _text(run.get("detail"), 900) or _DEFAULT_MESSAGES[result]} if ended else None,
            "schedule": _text(item.get("schedule"), 100) or None, "since": _time(item.get("since")),
            "place": _text(item.get("place"), 200), "snapshots": [_hash(snapshot) for snapshot in snapshots[:10]],
        })
    return {"products": list(products.values()), "jobs": list(jobs.values()), "moved": list(moved.values())}


# --------------------------------------------------------------------------- #
# Matching the jobs MyPortal already has
# --------------------------------------------------------------------------- #


def _words(value: Any) -> str:
    return " ".join(re.findall(r"\w+", str(value or "").casefold().replace("_", " ")))


def find_takeovers(device: str, found: list[dict[str, Any]], unlinked: list[dict[str, Any]], *,
                   only_device: bool) -> dict[tuple[str, str], dict[str, Any]]:
    """The existing job each found job takes over, when it's the only one that could be meant.

    Tries a name made of the server and the backup job, then one with both among other words, then the backup
    job's name alone when no other device could mean it. An unclear match ends the search for that job."""

    device_words = _words(device)

    def exact(job: Mapping[str, Any], name: str) -> bool:
        return name in (f"{device_words} {_words(job['name'])}", f"{_words(job['name'])} {device_words}")

    def contains(job: Mapping[str, Any], name: str) -> bool:
        rest = f" {name} ".replace(f" {device_words} ", "  ", 1)
        return rest != f" {name} " and f" {_words(job['name'])} " in rest

    def alone(job: Mapping[str, Any], name: str) -> bool:
        # A Veeam server's jobs protect other machines, so their names stand on their own.
        return name == _words(job["name"]) and (only_device or job["product"] == "veeam")

    taken: dict[tuple[str, str], dict[str, Any]] = {}
    open_jobs = [job for job in found if device_words and _words(job["name"])]
    free = list(unlinked)
    for matches in (exact, contains, alone):
        pairs = [(job, existing) for job in open_jobs for existing in free if matches(job, _words(existing["name"]))]
        for job, existing in pairs:
            if sum(pair[0] is job for pair in pairs) == 1 and sum(pair[1] is existing for pair in pairs) == 1:
                taken[job["product"], job["external_key"]] = existing
        open_jobs = [job for job in open_jobs if not any(pair[0] is job for pair in pairs)]
        free = [existing for existing in free if not any(pair[1] is existing for pair in pairs)]
    return taken


# --------------------------------------------------------------------------- #
# Storing a check
# --------------------------------------------------------------------------- #


async def ingest(agent: Mapping[str, Any], payload: Any) -> dict[str, int]:
    report = normalise(payload)
    company_id = int(agent["company_id"])
    # One device at a time in a company, so two servers can't take over the same job.
    async with db.acquire_lock(f"rmm-backups:{company_id}", timeout=30) as locked:
        if not locked:
            raise RuntimeError("another check is being saved")
        return await _store(agent, company_id, report)


async def _store(agent: Mapping[str, Any], company_id: int, report: dict[str, Any]) -> dict[str, int]:
    agent_id, now = int(agent["id"]), utcnow()
    asset_id = int(agent["asset_id"]) if agent.get("asset_id") else None
    await repo.release_other_companies(agent_id, company_id, now)
    sources = await repo.list_sources(company_id)
    device = _text(agent.get("hostname"), 40) or f"Device {agent_id}"

    known: dict[tuple[str, str], dict[str, Any]] = {}
    for source in sources:
        # A reinstalled agent is a new agent on the same asset.
        if source["agent_id"] == agent_id or (asset_id and source["asset_id"] == asset_id):
            key = (source["product"], source["external_key"])
            if key not in known or source["agent_id"] == agent_id:
                known[key] = source
    elsewhere = {(source["product"], source["external_key"]): source for source in sources if source["product"] in MOVING_PRODUCTS}
    for job in report["jobs"]:
        key = (job["product"], job["external_key"])
        if key not in known and key in elsewhere:
            known[key] = elsewhere[key]
    report["jobs"] = await rmm_backup_servers.link_received(agent, company_id, device, report["jobs"], known, now)
    new = [job for job in report["jobs"] if (job["product"], job["external_key"]) not in known]
    skipped = max(0, len(known) + len(new) - MAX_JOBS) if new else 0
    new = new[:len(new) - min(skipped, len(new))]
    if new:
        devices = await repo.list_devices(company_id=company_id, limit=2)
        takeovers = find_takeovers(device, new, await repo.list_unlinked_jobs(company_id),
                                   only_device=all(int(item["id"]) == agent_id for item in devices))
        settings = await get_settings()
    counts = {"jobs": 0, "added": 0, "taken_over": 0}
    for job in report["jobs"]:
        key = (job["product"], job["external_key"])
        source = known.get(key)
        if source is None:
            if not any(item is job for item in new):
                continue
            existing = takeovers.get(key)
            counts["taken_over" if existing else "added"] += 1
            source = await _link(agent_id, company_id, asset_id, device, job, existing, settings, now)
        await _update(source, agent_id, asset_id, device, job, now)
        counts["jobs"] += 1
    for job in report["moved"]:
        source = elsewhere.get((job["product"], job["external_key"]))
        if source is not None:
            await rmm_backup_servers.save_snapshots(source, job, now)
            await _store_run(source, job, now, active=bool(source["is_active"]))

    # A product that listed every job, or is no longer installed, shows which jobs are gone.
    listed = {(job["product"], job["external_key"]) for job in report["jobs"]}
    unsure = {product["key"] for product in report["products"] if not product["lists_all"]}
    await repo.mark_missing([int(source["backup_job_id"]) for key, source in known.items()
                             if key not in listed and key[0] not in unsure and not source["missing_since"]], now)
    products = report["products"]
    if skipped:
        products = [*products, {"key": "limit", "lists_all": False,
                                "problem": f"MyPortal keeps up to {MAX_JOBS} backup jobs for one device. {skipped} more were found."}]
    await repo.save_scan(agent_id, company_id, products=products, now=now)
    return counts


async def _link(agent_id: int, company_id: int, asset_id: int | None, device: str, job: dict[str, Any],
                existing: dict[str, Any] | None, settings: dict[str, Any], now: datetime) -> dict[str, Any]:
    if existing is None:
        created = await backup_jobs.create_job(
            company_id=company_id, name=backup_jobs.found_name(device, job["name"]), is_active=job["enabled"],
            alert_no_success_days=rmm_backup_servers.alert_days(job["schedule"], settings["alert_no_success_days"]),
        )
        job_id, name, active, protected = int(created["id"]), created["name"], bool(created["is_active"]), False
    else:
        job_id, name = int(existing["id"]), existing["name"]
        active, protected = bool(existing["is_active"]), bool(existing["pass_protection"])
    await repo.add_source(job_id, {
        "company_id": company_id, "agent_id": agent_id, "asset_id": asset_id, "device_name": device, "product": job["product"],
        "external_key": job["external_key"], "job_name": job["name"], "awaiting_enable": existing is None and not active,
        "now": now,
    })
    await audit_service.record(
        action="backup_job.link" if existing else "backup_job.discover", entity_type="backup_job", entity_id=job_id,
        after={"name": name, "device": device, "product": PRODUCTS[job["product"]], "job": job["name"]},
        metadata={"company_id": company_id, "agent_id": agent_id},
    )
    return {"backup_job_id": job_id, "name": name, "is_active": active, "pass_protection": protected, "device_name": device,
            "job_name": job["name"], "awaiting_enable": existing is None and not active, "run_key": None, "last_run_at": None}


async def _update(source: dict[str, Any], agent_id: int, asset_id: int | None, device: str, job: dict[str, Any],
                  now: datetime) -> None:
    job_id, active = int(source["backup_job_id"]), bool(source["is_active"])
    changes: dict[str, Any] = {}
    name = backup_jobs.found_name(device, job["name"])
    # Follow a rename on the server unless an admin chose the name.
    if source["name"] == backup_jobs.found_name(source["device_name"], source["job_name"]) and source["name"] != name:
        changes["name"] = name
    if source["awaiting_enable"] and job["enabled"] and not active and not source.get("archived_at"):
        changes["is_active"] = active = True
    if changes:
        await backup_jobs.update_job(job_id, **changes)
    await repo.update_source(job_id, {
        "agent_id": agent_id, "asset_id": asset_id, "device_name": device, "job_name": job["name"], "job_type": job["type"],
        "is_enabled": job["enabled"], "is_running": job["running"], "problem": job["problem"], "now": now,
    })
    await rmm_backup_servers.save_snapshots(source, job, now)
    await _store_run(source, job, now, active=active)


async def _store_run(source: dict[str, Any], job: dict[str, Any], now: datetime, *, active: bool) -> None:
    job_id, run = int(source["backup_job_id"]), job["run"]
    if run is None:
        return
    run_key = f"{run['ended'].isoformat()}|{run['result']}"
    seen_before = run_key == source["run_key"] and source["last_run_at"]
    # A server clock that's ahead must not put a run on a later day.
    ended = _time(source["last_run_at"]) if seen_before else min(run["ended"], now)
    stored = _time(source["last_run_at"]) if job["product"] in MOVING_PRODUCTS else None
    if stored and ended < stored:
        return  # The device it moved from or to has a newer one.
    status = _RESULTS[run["result"]]
    if not seen_before:
        await repo.save_run(job_id, run_key=run_key, ended=ended, result=status, message=run["message"], success=status == "pass")
    if not active:
        return
    if seen_before:
        # Already in the history, unless the job was disabled when it ran.
        event = await jobs_repo.get_event(job_id, ended.date())
        if event and event["status"] != backup_jobs.DEFAULT_STATUS:
            return
    await backup_jobs.record_run(
        {"id": job_id, "pass_protection": source["pass_protection"]}, status=status, message=run["message"],
        source=EVENT_SOURCE, when=ended.replace(tzinfo=timezone.utc),
    )


async def capture(agent: Mapping[str, Any], run: Mapping[str, Any], stdout: str) -> str:
    """Save what a built-in check reported, replacing its line in the output with a short note."""

    if run.get("run_source") != RUN_SOURCE:
        return stdout
    stdout, encoded = take_marker(stdout)
    agent_id, company_id = int(agent["id"]), int(agent["company_id"])
    problem = None
    note = ""
    try:
        if encoded is None:
            problem = "The check ended without an answer. Its output is in the device's script history."
        else:
            counts = await ingest(agent, decode(encoded))
            note = f"MyPortal updated {counts['jobs']} backup job{'' if counts['jobs'] == 1 else 's'} ({counts['added']} new)."
            log_info("RMM backup check saved", agent_id=agent_id, run_id=run.get("id"), **counts)
    except ValueError as exc:
        problem = f"MyPortal couldn't read the check: {exc}."
        log_warning("RMM backup check rejected", agent_id=agent_id, run_id=run.get("id"), error=str(exc))
    except Exception as exc:  # noqa: BLE001 - the run must still finish, and the next check tries again
        problem = "MyPortal couldn't save the check. The next one tries again."
        log_warning("RMM backup check could not be saved", agent_id=agent_id, run_id=run.get("id"), error=str(exc))
    try:
        if problem:
            note = problem
            await repo.save_problem(agent_id, company_id, problem)
        if run.get("id"):
            await repo.prune_runs(agent_id, run_source=RUN_SOURCE, before_run_id=int(run["id"]),
                                  failed_before=utcnow() - FAILED_RUNS_KEPT)
    except Exception as exc:  # noqa: BLE001 - as above
        log_warning("RMM backup check could not be tidied up", agent_id=agent_id, error=str(exc))
    separator = "" if not stdout or stdout.endswith("\n") else "\n"
    return stdout + separator + note + "\n"


async def strip_live_output(agent: Mapping[str, Any], run_id: int, stdout: str) -> str:
    return take_marker(stdout)[0]


# --------------------------------------------------------------------------- #
# Queueing checks
# --------------------------------------------------------------------------- #


async def queue_scan(agent: Mapping[str, Any] | None, *, user_id: int | None = None,
                     expires_in: timedelta = MANUAL_SCAN_EXPIRY) -> int | None:
    """Queue a check, or return ``None`` when one is already waiting or running."""

    builtin = _SCRIPTS.get(rmm_scripts.normalise_platform((agent or {}).get("os")))
    if not builtin or agent.get("status") != "active":
        raise RunRequestError({"device": "Backup checks need an active RMM agent on Windows or Proxmox."})
    file_name, language = builtin
    agent_id, company_id = int(agent["id"]), int(agent["company_id"])
    if await rmm_repo.has_active_source_run(agent_id, run_source=RUN_SOURCE):
        return None
    content = (_BUILTIN / file_name).read_text(encoding="utf-8")
    # Read-only, so it runs beside other scripts instead of waiting behind them.
    script = {"id": None, "name": "Backup check", "path": f"builtin/{file_name}", "language": language,
              "content_sha256": hashlib.sha256(content.encode()).hexdigest(), "allow_parallel": True}
    problem = rmm_scripts.device_problem(script, agent)
    if problem:
        raise RunRequestError({"device": problem})
    now = utcnow()
    run_id = await rmm_repo.create_run(
        script=script, content=content, agent_id=agent_id, company_id=company_id, asset_id=agent.get("asset_id"),
        requested_by_user_id=user_id, inputs=[], payload_encrypted=encrypt_secret(json.dumps({"env": {}})),
        timeout_seconds=SCAN_TIMEOUT_SECONDS, expires_at=now + expires_in, run_source=RUN_SOURCE,
    )
    await repo.mark_requested(agent_id, company_id, now)
    rmm_scripts.notify_agent(agent_id)
    return run_id


async def tick() -> None:
    """Check connected servers' backups every hour."""

    if not (await get_settings())["enabled"]:
        return
    now = utcnow()
    for agent in await repo.list_devices(run_source=RUN_SOURCE, requested_before=now - SCAN_INTERVAL,
                                         seen_after=now - rmm_scripts.AGENT_CONNECTED_WINDOW, limit=SCANS_PER_TICK):
        try:
            await queue_scan(agent, expires_in=AUTO_SCAN_EXPIRY)
        except Exception as exc:  # noqa: BLE001 - one device must not stop the others
            log_warning("Could not queue a backup check", agent_id=agent.get("id"), error=str(exc))


# --------------------------------------------------------------------------- #
# Showing and managing
# --------------------------------------------------------------------------- #


def describe(job: Mapping[str, Any]) -> dict[str, Any] | None:
    """Where the agent found a job and its state there, in the words the pages show."""

    source = job.get("source")
    if not source:
        return None
    note = None
    if source.get("missing_since"):
        note = "No longer on this server"
    elif not backup_jobs.on_server(job):
        note = "Not seen in the last day"
    elif not source.get("is_enabled"):
        note = "Turned off on the server"
    elif source.get("problem"):
        note = "Its last run couldn't be read"
    elif source.get("is_running"):
        note = "Running now"
    status = source.get("last_result")
    return {
        "device": source["device"], "asset_id": source.get("asset_id"), "product": PRODUCTS.get(source["product"], source["product"]),
        "job_name": source["job_name"], "type": source.get("job_type"), "note": note, "problem": source.get("problem"),
        "missing": bool(source.get("missing_since")), "last_run_at": _iso(source.get("last_run_at")), "status": status,
        "label": backup_jobs.status_label(status) if status else "Not run yet", "variant": backup_jobs.status_variant(status),
        "message": source.get("last_message"), "stored_on": source.get("stored_on"),
    }


def _iso(value: Any) -> str | None:
    moment = _time(value)
    return moment.isoformat() if moment else None


async def for_device(agent: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """The asset page's section, or None for a device whose backups aren't checked."""

    if not agent or agent.get("company_id") is None:
        return None
    agent_id, company_id = int(agent["id"]), int(agent["company_id"])
    found = [job for job in await jobs_repo.list_jobs(company_id=company_id, include_archived=True)
             if job.get("source") and job["source"]["agent_id"] == agent_id]
    jobs = [job for job in found if not job.get("archived_at")]
    if not jobs and not await repo.list_devices(company_id=company_id, agent_id=agent_id, limit=1):
        return None
    scan = await repo.get_scan(agent_id, company_id) or {}
    problems = [scan["problem"]] if scan.get("problem") else []
    problems += [f"{PRODUCTS[item['key']]}: {item['problem']}" if item["key"] in PRODUCTS else item["problem"]
                 for item in scan.get("products", []) if item.get("problem")]
    return {
        "jobs": [{"id": job["id"], "name": job["name"], "is_active": job["is_active"], **describe(job)} for job in jobs],
        "archived": len(found) - len(jobs),
        "problems": problems, "checked_at": _iso(scan.get("received_at")), "enabled": (await get_settings())["enabled"],
        "pending": await rmm_repo.has_active_source_run(agent_id, run_source=RUN_SOURCE),
    }


async def replace_existing(job_id: int, existing_id: int) -> dict[str, Any]:
    """Move a found job onto an existing one, which keeps its name, history and alerts. The found one is removed."""

    found, existing = await jobs_repo.get_job(job_id), await jobs_repo.get_job(existing_id)
    if not found or not existing:
        raise LookupError("Backup job not found")
    if not found.get("source"):
        raise ValueError("Only a job found by the RMM agent can replace another one")
    if existing.get("source"):
        raise ValueError("That job is already checked by the RMM agent")
    if found.get("archived_at") or existing.get("archived_at"):
        raise ValueError("Restore the archived job first")
    if found["company_id"] != existing["company_id"]:
        raise ValueError("Both jobs must belong to the same company")
    async with db.acquire_lock(f"rmm-backups:{found['company_id']}", timeout=30) as locked:
        if not locked:
            raise ValueError("A backup check is being saved. Try again in a moment")
        await repo.move_source(job_id, existing_id)
        await backup_jobs.copy_history(job_id, existing_id)
        await jobs_repo.delete_job(job_id)
    return await jobs_repo.get_job(existing_id)


rmm_scripts.register_run_hooks("backups", live_output=strip_live_output, result=capture)
