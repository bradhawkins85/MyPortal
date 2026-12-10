"""Windows Update status across many devices, and scans and installs on many devices at once.

Patch management's overview (``/rmm/patching``) shows every Windows device of
the selected company, or of every company the technician can see in RMM, with
what its latest scan found, and the missing updates those devices share.

* :func:`overview` builds the device list, the missing-update list and the
  counts. Updates are grouped by KB number when they have exactly one, which
  joins the revisions and architectures of one update, otherwise by update ID
  (the same rule blocks use, :func:`app.services.rmm_windows_updates.block_key`).
* :func:`queue_scans` asks many devices for a fresh scan through the same
  :func:`app.services.rmm_windows_updates.queue_scan` the asset page uses.
* :func:`queue_installs` installs chosen updates on chosen devices: one patch
  job per device, each through
  :func:`app.services.rmm_windows_updates.queue_install`, so blocks,
  interactive updates and the one-patch-job-per-device rule apply as they do on
  a single device.
"""

from __future__ import annotations

from collections import Counter
from datetime import date, datetime, timedelta
from typing import Any, Iterable, Mapping

from app.core.logging import log_warning
from app.repositories import rmm_automation as agents_repo
from app.repositories import rmm_windows_updates as repo
from app.services import rmm_scripts, rmm_windows_updates
from app.services.rmm_inventory import format_bytes
from app.services.rmm_scripts import RunRequestError

# A device whose last scan is older than this is shown as out of date: daily
# scans normally keep it under a day.
STALE_AFTER = timedelta(hours=48)
MAX_UPDATE_KEYS = rmm_windows_updates.MAX_SELECTED
MAX_DEVICES = 1000

DEVICE_STATES = {
    "never": ("Not scanned yet", "neutral"),
    "errors": ("Scan problem", "danger"),
    "important": ("Important updates missing", "danger"),
    "missing": ("Updates missing", "warning"),
    "current": ("Up to date", "success"),
}

# Ineligibility reasons, in the order they are checked.
REASONS = {
    "read_only": "View-only access",
    "blocked": "Blocked",
    "interactive": "Needs someone at the device",
    "patch_pending": "Patch job already waiting",
}


def _iso(value: Any) -> Any:
    return value.isoformat() if isinstance(value, (datetime, date)) else value


def _as_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed.replace(tzinfo=None)
    return None


def update_key(update: Mapping[str, Any]) -> str:
    """The overview's key for an update: ``KB…`` or ``id:<update id>``."""

    kb, update_id = rmm_windows_updates.block_key(update)
    return kb if kb else f"id:{update_id}"


def is_important(update: Mapping[str, Any]) -> bool:
    return (update.get("classification") in rmm_windows_updates.IMPORTANT_CLASSIFICATIONS
            or update.get("severity") in rmm_windows_updates.IMPORTANT_SEVERITIES)


def _device_name(device: Mapping[str, Any]) -> str:
    return str(device.get("asset_name") or device.get("hostname") or device.get("agent_uid")
               or f"Agent {device.get('agent_id')}")


def _rules_for(rules: list[Mapping[str, Any]], device: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    company_id, asset_id = device.get("company_id"), device.get("asset_id")
    return [rule for rule in rules
            if (rule.get("company_id") is None and rule.get("asset_id") is None)
            or (rule.get("company_id") == company_id and rule.get("asset_id") in (None, asset_id))]


def _ineligible_reason(update: Mapping[str, Any], rules: list[Mapping[str, Any]], patch_pending: bool,
                       can_manage: bool = True) -> str | None:
    if not can_manage:
        return "read_only"
    if rmm_windows_updates.blocked_by(update, rules):
        return "blocked"
    if update.get("is_interactive"):
        return "interactive"
    if patch_pending:
        return "patch_pending"
    return None


def _missing_unread(device: Mapping[str, Any]) -> bool:
    """The latest scan could not read which updates are missing."""

    checked, scanned = _as_datetime(device.get("missing_checked_at")), _as_datetime(device.get("scanned_at"))
    return checked is None or (scanned is not None and checked < scanned)


async def overview(company_ids: list[int] | None, *, writable: set[int] | None = None,
                   now: datetime | None = None) -> dict[str, Any]:
    """Devices, missing updates and counts for the companies in ``company_ids``,
    or every company when it is ``None``.

    ``writable`` is the companies whose devices the technician may scan and
    patch (``None``: all of them); other devices are shown but cannot be chosen."""

    now = now or rmm_windows_updates.utcnow()
    devices = await repo.list_fleet_devices(company_ids)
    missing = await repo.list_fleet_missing(company_ids)
    rules = await repo.list_blocks_for_fleet(company_ids)
    active = await repo.active_update_runs(now)
    connected_after = now - rmm_scripts.AGENT_CONNECTED_WINDOW
    by_agent: dict[int, list[dict[str, Any]]] = {}
    for row in missing:
        by_agent.setdefault(int(row["agent_id"]), []).append(row)

    device_items: list[dict[str, Any]] = []
    updates: dict[str, dict[str, Any]] = {}
    for device in devices:
        agent_id = int(device["agent_id"])
        device_rules = _rules_for(rules, device)
        patch_pending = agent_id in active.get("patch", set())
        can_manage = writable is None or device.get("company_id") in writable
        scanned = device.get("received_at") is not None
        rows = by_agent.get(agent_id, []) if scanned else []
        open_rows = [row for row in rows if not rmm_windows_updates.blocked_by(row, device_rules)]
        important = sum(1 for row in open_rows if is_important(row))
        if not scanned:
            state = "never"
        elif device.get("errors") and _missing_unread(device):
            state = "errors"
        elif important:
            state = "important"
        elif open_rows:
            state = "missing"
        else:
            state = "current"
        received = _as_datetime(device.get("received_at"))
        last_seen = _as_datetime(device.get("last_seen_utc"))
        item = {
            "agent_id": agent_id,
            "asset_id": device.get("asset_id"),
            "company_id": device.get("company_id"),
            "company_name": device.get("company_name") or "",
            "name": _device_name(device),
            "hostname": device.get("hostname") or "",
            "connected": last_seen is not None and last_seen >= connected_after,
            "last_seen_utc": _iso(device.get("last_seen_utc")),
            "received_at": _iso(received),
            "stale": bool(received) and received < now - STALE_AFTER,
            "update_source": device.get("update_source") or "",
            "reboot_pending": bool(device.get("reboot_pending")),
            "errors": device.get("errors") or [],
            "missing": len(open_rows),
            "important": important,
            "blocked": len(rows) - len(open_rows),
            "state": state,
            "state_label": DEVICE_STATES[state][0],
            "state_status": DEVICE_STATES[state][1],
            "scan_pending": agent_id in active.get("update_scan", set()),
            "patch_pending": patch_pending,
            "can_manage": can_manage,
        }
        device_items.append(item)
        for row in rows:
            key = update_key(row)
            entry = updates.get(key)
            if entry is None:
                entry = updates[key] = {
                    "key": key,
                    "title": row["title"],
                    "kb": key if not key.startswith("id:") else (row.get("kb") or ""),
                    "classification": row.get("classification") or "",
                    "severity": row.get("severity") or "",
                    "important": False,
                    "released_on": _iso(row.get("released_on")),
                    "size_bytes": row.get("size_bytes"),
                    "interactive": False,
                    "optional": bool(row.get("is_optional")),
                    "devices": [],
                    "_titles": Counter(),
                }
            entry["_titles"][row["title"]] += 1
            entry["important"] = entry["important"] or is_important(row)
            entry["interactive"] = entry["interactive"] or bool(row.get("is_interactive"))
            if not entry["classification"] and row.get("classification"):
                entry["classification"] = row["classification"]
            if not entry["severity"] and row.get("severity"):
                entry["severity"] = row["severity"]
            released = _iso(row.get("released_on"))
            if released and (not entry["released_on"] or released > entry["released_on"]):
                entry["released_on"] = released
            if entry["size_bytes"] is None or (row.get("size_bytes") or 0) > entry["size_bytes"]:
                entry["size_bytes"] = row.get("size_bytes")
            if any(existing["agent_id"] == agent_id for existing in entry["devices"]):
                continue
            reason = _ineligible_reason(row, device_rules, patch_pending, can_manage)
            entry["devices"].append({
                "agent_id": agent_id, "asset_id": item["asset_id"], "name": item["name"],
                "company_name": item["company_name"], "eligible": reason is None,
                "reason": reason, "reason_label": REASONS.get(reason or "", ""),
            })

    update_items = []
    for entry in updates.values():
        titles = entry.pop("_titles")
        entry["title"] = titles.most_common(1)[0][0]
        entry["device_count"] = len(entry["devices"])
        entry["eligible_count"] = sum(1 for device in entry["devices"] if device["eligible"])
        entry["blocked_count"] = sum(1 for device in entry["devices"] if device["reason"] == "blocked")
        entry["size_label"] = format_bytes(entry["size_bytes"]) or "—"
        entry["devices"].sort(key=lambda device: (device["company_name"].casefold(), device["name"].casefold()))
        update_items.append(entry)
    update_items.sort(key=lambda entry: (entry["blocked_count"] == entry["device_count"], not entry["important"],
                                         -entry["device_count"], entry["title"].casefold()))

    states = Counter(item["state"] for item in device_items)
    return {
        "devices": device_items,
        "updates": update_items,
        "counts": {
            "devices": len(device_items),
            "scanned": len(device_items) - states["never"],
            "never": states["never"],
            "current": states["current"],
            "needing": states["important"] + states["missing"],
            "important": states["important"],
            "errors": states["errors"],
            "stale": sum(1 for item in device_items if item["stale"]),
            "reboot_pending": sum(1 for item in device_items if item["reboot_pending"]),
            "scan_pending": sum(1 for item in device_items if item["scan_pending"]),
            "patch_pending": sum(1 for item in device_items if item["patch_pending"]),
            "manageable": sum(1 for item in device_items if item["can_manage"]),
            "companies": len({item["company_id"] for item in device_items}),
            "updates": len(update_items),
            "important_updates": sum(1 for entry in update_items if entry["important"]),
        },
    }


# --------------------------------------------------------------------------- #
# Acting on many devices
# --------------------------------------------------------------------------- #


def _ids(values: Iterable[Any]) -> list[int]:
    chosen: list[int] = []
    for value in values:
        text = str(value or "").strip()
        if text.isdigit() and int(text) not in chosen:
            chosen.append(int(text))
    return chosen


async def windows_agents(company_ids: list[int] | None) -> list[dict[str, Any]]:
    """Active Windows agents of ``company_ids``, or of every company when ``None``."""

    if company_ids is not None and not company_ids:
        return []
    single = company_ids is not None and len(company_ids) == 1
    agents = await agents_repo.list_active_agents(company_id=int(company_ids[0]) if single else None)
    allowed = None if company_ids is None else {int(company_id) for company_id in company_ids}
    return [agent for agent in agents if rmm_windows_updates.is_windows(agent)
            and (allowed is None or int(agent.get("company_id") or 0) in allowed)]


def choose_agents(agents: list[dict[str, Any]], agent_ids: Iterable[Any], *, every: bool) -> list[dict[str, Any]]:
    """The agents a technician chose, limited to the ones in view."""

    if every:
        return agents
    wanted = set(_ids(agent_ids))
    if not wanted:
        raise RunRequestError({"devices": "Choose at least one device."})
    if len(wanted) > MAX_DEVICES:
        raise RunRequestError({"devices": f"Choose at most {MAX_DEVICES} devices at a time."})
    return [agent for agent in agents if int(agent["id"]) in wanted]


def _problem(agent: Mapping[str, Any], exc: RunRequestError) -> dict[str, Any]:
    return {"agent_id": agent.get("id"), "hostname": agent.get("hostname") or agent.get("agent_uid"),
            "detail": " ".join(exc.errors.values())}


async def queue_scans(agents: list[dict[str, Any]], *, user_id: int | None) -> dict[str, Any]:
    """Ask each device for a fresh Windows Update scan."""

    run_ids: list[int] = []
    already = 0
    problems: list[dict[str, Any]] = []
    for agent in agents:
        try:
            run_id = await rmm_windows_updates.queue_scan(agent, user_id=user_id)
        except RunRequestError as exc:
            problems.append(_problem(agent, exc))
            continue
        except Exception as exc:  # noqa: BLE001 - one device must not stop the others
            log_warning("Could not queue a Windows Update scan", agent_id=agent.get("id"), error=str(exc))
            problems.append({"agent_id": agent.get("id"), "hostname": agent.get("hostname"),
                             "detail": "The scan could not be queued."})
            continue
        if run_id is None:
            already += 1
        else:
            run_ids.append(run_id)
    return {"queued": len(run_ids), "run_ids": run_ids, "already": already, "problems": problems}


def update_keys(values: Iterable[Any]) -> list[str]:
    keys: list[str] = []
    for value in values:
        text = str(value or "").strip()
        if text.upper().startswith("KB") and text[2:].isdigit():
            key = text.upper()
        elif text.lower().startswith("id:") and rmm_windows_updates.UPDATE_ID.fullmatch(text[3:].lower()):
            key = "id:" + text[3:].lower()
        else:
            continue
        if key not in keys:
            keys.append(key)
    if not keys:
        raise RunRequestError({"updates": "Choose at least one missing update."})
    if len(keys) > MAX_UPDATE_KEYS:
        raise RunRequestError({"updates": f"Choose at most {MAX_UPDATE_KEYS} updates at a time."})
    return keys


async def queue_installs(agents: list[dict[str, Any]], keys: list[str], *, reboot_mode: Any,
                         reboot_delay_minutes: Any, user_id: int | None) -> dict[str, Any]:
    """Install the chosen updates on each device that is missing any of them.

    Each device gets one patch job with the chosen updates it is missing and
    may install; devices missing none of them are counted as not needed."""

    if reboot_mode not in rmm_windows_updates.REBOOT_MODES:
        raise RunRequestError({"reboot_mode": "Choose whether the devices may restart."})
    rmm_windows_updates._reboot_settings(reboot_mode, reboot_delay_minutes)  # validate once for every device
    wanted = set(keys)
    run_ids: list[int] = []
    not_needed = 0
    skipped: list[dict[str, Any]] = []
    problems: list[dict[str, Any]] = []
    for agent in agents:
        missing = await repo.list_missing(int(agent["id"]))
        matches = [row for row in missing if update_key(row) in wanted]
        if not matches:
            not_needed += 1
            continue
        rules = await repo.list_device_blocks(int(agent["company_id"]), agent.get("asset_id"))
        installable = [row for row in matches
                       if not rmm_windows_updates.blocked_by(row, rules) and not row.get("is_interactive")]
        if not installable:
            skipped.append({"agent_id": agent.get("id"), "hostname": agent.get("hostname") or agent.get("agent_uid"),
                            "detail": "The chosen updates are blocked or need someone at the device."})
            continue
        try:
            run_id = await rmm_windows_updates.queue_install(
                agent, [row["update_id"] for row in installable][:rmm_windows_updates.MAX_SELECTED],
                reboot_mode=reboot_mode, reboot_delay_minutes=reboot_delay_minutes, user_id=user_id,
            )
        except RunRequestError as exc:
            problems.append(_problem(agent, exc))
            continue
        except Exception as exc:  # noqa: BLE001 - one device must not stop the others
            log_warning("Could not queue a Windows Update install", agent_id=agent.get("id"), error=str(exc))
            problems.append({"agent_id": agent.get("id"), "hostname": agent.get("hostname"),
                             "detail": "The installation could not be queued."})
            continue
        run_ids.append(run_id)
    return {"queued": len(run_ids), "run_ids": run_ids, "not_needed": not_needed, "skipped": skipped,
            "problems": problems}
