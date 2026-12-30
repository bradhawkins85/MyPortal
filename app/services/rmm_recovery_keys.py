"""BitLocker recovery keys, saved in the credential vault.

For companies that turn it on, a built-in PowerShell scan
(``rmm_builtin/recovery_keys.ps1``) runs on each connected Windows device once a
day as a ``recovery_scan`` run. It reports every drive's BitLocker state and
any recovery key MyPortal doesn't have yet, as one ``##myportal-recovery-keys=``
line. :func:`capture` takes that line out of the run's output before anything is
stored, and each key becomes its own vault credential; the tables here never
hold a key. Only MyPortal's own scan runs can report keys.

A key that's no longer on the device is kept as an old key, because it can still
open a disk that was removed or imaged.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping

from app.services.component_availability import get_component_availability
from app.core.database import db
from app.core.logging import log_info, log_warning
from app.repositories import credential_features
from app.repositories import rmm as rmm_repo
from app.repositories import rmm_recovery_keys as repo
from app.repositories import vault as vault_repo
from app.security import vault as vault_crypto
from app.security.encryption import encrypt_secret
from app.services import rmm_scripts
from app.services.rmm_scripts import RunRequestError
from app.services.rmm_windows_updates import decode

RUN_SOURCE = "recovery_scan"
MARKER = "##myportal-recovery-keys="
SCAN_INTERVAL = timedelta(hours=24)
RETRY_INTERVAL = timedelta(hours=6)
SCANS_PER_TICK = 25
SCAN_TIMEOUT_SECONDS = 300
AUTO_SCAN_EXPIRY = timedelta(minutes=30)
MANUAL_SCAN_EXPIRY = timedelta(hours=24)
MAX_DRIVES = 64
MAX_KEYS_PER_DRIVE = 16
# Far more than a device collects in its life; stops one from filling the vault.
MAX_KEYS_PER_DEVICE = 200

_BUILTIN = Path(__file__).parent / "rmm_builtin"
_MARKED_LINE = re.compile(re.escape(MARKER) + r"([^\r\n]*)\r?\n?")
_PROTECTOR_ID = re.compile(r"[0-9A-F]{8}(?:-[0-9A-F]{4}){3}-[0-9A-F]{12}")
_KEY = re.compile(r"[0-9]{6}(?:-[0-9]{6}){7}")
_DRIVE_STATES = {"on", "off", "encrypting", "decrypting", "locked", "unknown"}

# What each drive's status means: label, pill variant and what to do about it.
DRIVE_STATUSES = {
    "saved": ("Key saved", "success", None),
    "unsaved": ("Key not saved yet", "warning", "The key is saved the next time the drive is unlocked and scanned."),
    "missing": ("No recovery key", "danger", "Add a recovery password to this drive in Windows. Without one, a locked "
                                             "drive can't be opened."),
    "paused": ("Protection off", "warning", "The drive is encrypted, but BitLocker is suspended or not set up yet, so "
                                            "anyone can read it."),
    "off": ("Not encrypted", "neutral", None),
    "old": ("Old key", "neutral", "This drive or key is no longer on the device. The key still opens a removed disk or an old copy of it."),
}


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def is_windows(agent: Mapping[str, Any] | None) -> bool:
    return bool(agent) and str(agent.get("os") or "").lower() == "windows"


# --------------------------------------------------------------------------- #
# Turning it on
# --------------------------------------------------------------------------- #


def vault_ready() -> bool:
    """Whether this server has a credential vault to keep keys in."""

    if not get_component_availability().feature_pack_available("shared_credentials"):
        return False
    try:
        vault_crypto.ensure_configured()
    except vault_crypto.VaultConfigurationError:
        return False
    return True


async def vault_problem(company_id: int) -> str | None:
    """Why keys can't be saved: ``server`` (the vault isn't set up), ``company`` (it's off here), or None."""

    if not vault_ready():
        return "server"
    return None if await credential_features.is_enabled(company_id) else "company"


async def is_on(company_id: int) -> bool:
    return await repo.is_enabled(company_id) and await vault_problem(company_id) is None


async def set_enabled(company_id: int, enabled: bool, *, user_id: int | None) -> None:
    if enabled and await vault_problem(company_id):
        raise ValueError("Turn on the credential vault for this company first.")
    await repo.set_enabled(company_id, enabled, user_id=user_id, now=utcnow())


# --------------------------------------------------------------------------- #
# Reading a scan
# --------------------------------------------------------------------------- #


def valid_key(value: Any) -> bool:
    """Whether this is a BitLocker recovery key: each group of six digits is a 16-bit number times 11."""

    return isinstance(value, str) and bool(_KEY.fullmatch(value)) and all(
        int(group) % 11 == 0 and int(group) // 11 < 65536 for group in value.split("-"))


def take_marker(stdout: str) -> tuple[str, str | None]:
    """Remove every reported line from ``stdout``; return the rest and the last one's contents."""

    found = _MARKED_LINE.findall(stdout)
    return (_MARKED_LINE.sub("", stdout), found[-1].strip()) if found else (stdout, None)


def _items(value: Any) -> list[Any]:
    return value if isinstance(value, list) else [value] if isinstance(value, Mapping) else []


def normalise(payload: Any) -> dict[str, Any]:
    """``drives`` is None when none could be read, and ``complete`` is False when some couldn't.
    Keys come back apart from the drives."""

    if not isinstance(payload, Mapping):
        raise ValueError("the scan is not a JSON object")
    drives: list[dict[str, Any]] = []
    keys: dict[str, str] = {}
    for item in _items(payload.get("drives"))[:MAX_DRIVES]:
        if not isinstance(item, Mapping):
            continue
        ids = []
        for entry in _items(item.get("keys"))[:MAX_KEYS_PER_DRIVE]:
            protector = str(entry.get("id") or "").upper() if isinstance(entry, Mapping) else ""
            if not _PROTECTOR_ID.fullmatch(protector) or protector in ids:
                continue
            ids.append(protector)
            if valid_key(entry.get("key")):
                keys[protector] = entry["key"]
        state = item.get("state")
        drives.append({
            "name": str(item.get("name") or "").strip()[:64] or "Hidden partition",
            "state": state if state in _DRIVE_STATES else "unknown",
            "system": item.get("system") is True, "removable": item.get("removable") is True,
            "protected": item.get("protected") is True, "keys": ids,
        })
    errors = payload.get("errors")
    errors = errors if isinstance(errors, list) else [errors] if errors else []
    problem = None
    if payload.get("supported") is False:
        problem = "BitLocker isn't installed on this device."
    elif errors:
        problem = "; ".join(str(error) for error in errors)[:500]
    return {"drives": None if not drives and errors else drives, "keys": keys, "problem": problem, "complete": not errors}


async def ingest(agent: Mapping[str, Any], payload: Any) -> dict[str, int]:
    """Save a scan. Returns how many drives it found and how many new keys were saved."""

    state = normalise(payload)
    agent_id, company_id = int(agent["id"]), int(agent["company_id"])
    now = utcnow()
    saved = 0
    async with db.acquire_lock(f"rmm-recovery-keys:{agent_id}", timeout=30) as acquired:
        if not acquired:
            raise ValueError("another scan of this device is being saved")
        if state["drives"] is not None:
            device = str(agent.get("hostname") or f"Device {agent_id}")[:255]
            asset_id = int(agent["asset_id"]) if agent.get("asset_id") is not None else None
            known = {row["protector_id"]: row for row in await repo.list_agent_keys(company_id, agent_id)}
            room = MAX_KEYS_PER_DEVICE - len(known)
            seen = set()
            for drive in state["drives"]:
                for protector in drive["keys"]:
                    seen.add(protector)
                    if protector in known:
                        await repo.mark_seen(int(known[protector]["id"]), asset_id=asset_id, device_name=device,
                                             drive=drive["name"], now=now)
                    elif protector in state["keys"] and saved < room:
                        await _save_key(company_id, agent_id, asset_id, device, drive["name"], protector,
                                        state["keys"][protector], now)
                        saved += 1
            if state["complete"]:  # a drive that couldn't be read may still have its keys
                await repo.mark_replaced([int(row["id"]) for protector, row in known.items()
                                          if row["is_current"] and protector not in seen])
        await repo.save_scan(agent_id, company_id, drives=state["drives"], problem=state["problem"], now=now)
    log_info("RMM recovery key scan received", agent_id=agent_id, drives=len(state["drives"] or []), saved=saved)
    return {"drives": len(state["drives"] or []), "saved": saved}


async def _save_key(company_id: int, agent_id: int, asset_id: int | None, device: str, drive: str, protector: str,
                    key: str, now: datetime) -> None:
    links = [("asset", asset_id)] if asset_id is not None else []
    credential = await vault_repo.create_credential(
        company_id=company_id, name=f"BitLocker recovery key: {device[:120]} {drive}", username=protector,
        credential_class="device", owner=None, intended_recipient=None, expires_on=None, review_on=None,
        plaintext=key, created_by=None, links=links,
    )
    await repo.add_key({"company_id": company_id, "agent_id": agent_id, "asset_id": asset_id, "device_name": device,
                        "drive": drive, "protector_id": protector, "credential_id": int(credential["id"]), "now": now})


async def capture(agent: Mapping[str, Any], run: Mapping[str, Any], stdout: str) -> str:
    """Save what a built-in scan reported, replacing its line in the output with a short note."""

    if run.get("run_source") != RUN_SOURCE:
        return stdout
    stdout, encoded = take_marker(stdout)
    if encoded is None:
        return stdout
    try:
        if not await is_on(int(agent["company_id"])):
            note = "Saving recovery keys is off for this company, so nothing was saved."
        else:
            result = await ingest(agent, decode(encoded))
            note = (f"MyPortal saved {result['saved']} new recovery key{'' if result['saved'] == 1 else 's'}."
                    if result["saved"] else "No new recovery keys to save.")
    except ValueError as exc:
        log_warning("RMM recovery key scan rejected", agent_id=agent.get("id"), run_id=run.get("id"), error=str(exc))
        note = f"MyPortal could not read the scan: {exc}."
    except Exception as exc:  # noqa: BLE001 - the run must still finish, and the next scan tries again
        log_warning("RMM recovery keys could not be saved", agent_id=agent.get("id"), run_id=run.get("id"),
                    error=type(exc).__name__)
        note = "MyPortal could not save the recovery keys. The next scan tries again."
    separator = "" if not stdout or stdout.endswith("\n") else "\n"
    return stdout + separator + note + "\n"


async def strip_live_output(agent: Mapping[str, Any], run_id: int, stdout: str) -> str:
    """Live output never shows a reported key, whatever kind of run printed it."""

    return take_marker(stdout)[0]


# --------------------------------------------------------------------------- #
# Queueing scans
# --------------------------------------------------------------------------- #


async def queue_scan(agent: Mapping[str, Any] | None, *, user_id: int | None = None,
                     expires_in: timedelta = MANUAL_SCAN_EXPIRY) -> int | None:
    """Queue a scan, or return ``None`` when one is already waiting or running."""

    if not is_windows(agent) or agent.get("status") != "active":
        raise RunRequestError({"device": "Recovery key scans need an active RMM agent on Windows."})
    agent_id, company_id = int(agent["id"]), int(agent["company_id"])
    if not await is_on(company_id):
        raise RunRequestError({"device": "Saving recovery keys is off for this company."})
    if await rmm_repo.has_active_source_run(agent_id, run_source=RUN_SOURCE):
        return None
    content = (_BUILTIN / "recovery_keys.ps1").read_text(encoding="utf-8")
    script = {"id": None, "name": "Recovery key scan", "path": "builtin/recovery_keys.ps1", "language": "powershell",
              "content_sha256": hashlib.sha256(content.encode()).hexdigest()}
    problem = rmm_scripts.device_problem(script, agent)
    if problem:
        raise RunRequestError({"device": problem})
    known = ",".join(row["protector_id"] for row in await repo.list_agent_keys(company_id, agent_id))
    now = utcnow()
    run_id = await rmm_repo.create_run(
        script=script, content=content, agent_id=agent_id, company_id=company_id, asset_id=agent.get("asset_id"),
        requested_by_user_id=user_id, inputs=[],
        payload_encrypted=encrypt_secret(json.dumps({"env": {"MYPORTAL_KNOWN_KEYS": known}})),
        timeout_seconds=SCAN_TIMEOUT_SECONDS, expires_at=now + expires_in, run_source=RUN_SOURCE,
    )
    await repo.mark_scan_requested(agent_id, company_id, now)
    rmm_scripts.notify_agent(agent_id)
    return run_id


async def tick() -> None:
    """Scan connected Windows devices once a day, except in companies that stopped saving keys."""

    if not vault_ready():
        return
    now = utcnow()
    agents = await repo.list_agents_due(
        run_source=RUN_SOURCE, received_before=now - SCAN_INTERVAL, requested_before=now - RETRY_INTERVAL,
        seen_after=now - rmm_scripts.AGENT_CONNECTED_WINDOW, limit=SCANS_PER_TICK,
    )
    for agent in agents:
        try:
            await queue_scan(agent, expires_in=AUTO_SCAN_EXPIRY)
        except Exception as exc:  # noqa: BLE001 - one device must not stop the others
            log_warning("Could not queue a recovery key scan", agent_id=agent.get("id"), error=str(exc))


# --------------------------------------------------------------------------- #
# Showing
# --------------------------------------------------------------------------- #


def drive_status(drive: Mapping[str, Any], saved: set[str]) -> str:
    if drive["state"] in ("off", "decrypting"):
        return "off"
    if any(protector not in saved for protector in drive["keys"]):
        return "unsaved"
    if drive["state"] not in ("locked", "unknown") and not drive["protected"]:
        return "paused"
    return "saved" if drive["keys"] else "missing"


def _iso(value: Any) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else str(value) if value else None


def _row(status: str, *, device: str, drive: str, asset_id: Any, key: Mapping[str, Any] | None = None) -> dict[str, Any]:
    label, variant, help_text = DRIVE_STATUSES[status]
    return {
        "device": device, "drive": drive, "asset_id": asset_id, "status": status, "label": label, "variant": variant,
        "help": help_text, "key_id": int(key["id"]) if key else None,
        "protector_id": key["protector_id"] if key else None,
        "saved_at": _iso(key["saved_at"]) if key else None,
        "last_viewed_at": _iso(key.get("last_viewed_at")) if key else None,
        "last_viewed_by": key.get("last_viewed_by") if key else None,
    }


def _build(scans: list[dict[str, Any]], keys: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One row per saved key, and one per drive that has none."""

    rows = []
    current = {(int(key["agent_id"]), key["protector_id"]): key for key in keys
               if key["is_current"] and key.get("agent_id") is not None}
    shown = set()
    for scan in scans:
        agent_id = int(scan["agent_id"])
        device = scan.get("asset_name") or scan.get("hostname") or f"Device {agent_id}"
        saved = {protector for owner, protector in current if owner == agent_id}
        for drive in scan["drives"] or []:
            status = drive_status(drive, saved)
            found = [current[agent_id, protector] for protector in drive["keys"] if protector in saved]
            for key in found or [None]:
                rows.append(_row(status, device=device, drive=drive["name"], asset_id=scan.get("asset_id"), key=key))
                if key:
                    shown.add(int(key["id"]))
    rows += [_row("saved" if key["is_current"] else "old", device=key.get("asset_name") or key["device_name"], drive=key["drive"],
                  asset_id=key.get("asset_id") if key.get("asset_name") else None, key=key)
             for key in keys if int(key["id"]) not in shown]
    order = list(DRIVE_STATUSES)
    return sorted(rows, key=lambda row: (row["status"] == "old", row["device"].casefold(), row["drive"].casefold(),
                                         order.index(row["status"])))


async def company_report(company_id: int) -> dict[str, Any]:
    scans = await repo.list_scans(company_id)
    rows = _build(scans, await repo.list_keys(company_id))
    counts = {status: sum(1 for row in rows if row["status"] == status) for status in DRIVE_STATUSES}
    return {
        "enabled": await repo.is_enabled(company_id), "vault_problem": await vault_problem(company_id), "rows": rows,
        "counts": counts, "devices": len(scans),
        "waiting": [scan.get("asset_name") or scan.get("hostname") for scan in scans if not scan["received_at"]],
        "problems": [{"device": scan.get("asset_name") or scan.get("hostname"), "asset_id": scan.get("asset_id"),
                      "problem": scan["problem"]} for scan in scans if scan["problem"]],
    }


async def for_device(agent: Mapping[str, Any] | None, company_id: int) -> dict[str, Any] | None:
    """The asset page's section, or None when the device isn't Windows, or its company doesn't save keys
    and never did for it."""

    if not is_windows(agent):
        return None
    agent_id = int(agent["id"])
    active = await is_on(company_id)
    if not active and not await repo.list_agent_keys(company_id, agent_id):
        return None
    scan = next((item for item in await repo.list_scans(company_id) if int(item["agent_id"]) == agent_id), None)
    keys = [key for key in await repo.list_keys(company_id) if key.get("agent_id") == agent_id]
    return {
        "rows": _build([scan] if scan else [], keys), "problem": scan["problem"] if scan else None,
        "scanned_at": _iso(scan["received_at"]) if scan else None,
        "active": active, "pending": await rmm_repo.has_active_source_run(agent_id, run_source=RUN_SOURCE),
    }


async def reveal(company_id: int, key_id: int, *, user_id: int) -> dict[str, Any] | None:
    """The key itself, noting who looked. The caller checks permission and writes the audit entry."""

    row = await repo.get_key(company_id, key_id)
    if row is None:
        return None
    revealed = await vault_repo.reveal(company_id, int(row["credential_id"]))
    if revealed is None:
        return None
    await repo.mark_viewed(company_id, key_id, user_id=user_id, now=utcnow())
    return {
        "key_id": key_id, "device": row.get("asset_name") or row["device_name"], "drive": row["drive"],
        "protector_id": row["protector_id"], "is_current": bool(row["is_current"]), "key": revealed[1],
        "asset_id": row.get("asset_id") if row.get("asset_name") else None, "credential_id": int(row["credential_id"]),
    }


rmm_scripts.register_run_hooks("recovery_keys", live_output=strip_live_output, result=capture)
