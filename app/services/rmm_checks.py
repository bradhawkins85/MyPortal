"""RMM checks: watch disk space, ping targets, CPU load, free memory, Windows
services, network throughput, files, processes, installed programs, script results and agent
check-ins.

A check applies to every company (super admins only), one company or one
device, like an event log rule. For the same thing on a device (its
:func:`override_key`: the type and target, such as disk ``C:``) the device's
own checks replace its company's, which replace those for every company. A
replacing check that is off switches that thing off for its scope
(:func:`effective_checks`).

How each type is checked:

* **Disk space, ping, CPU, memory, service, network, file, process, program and Proxmox VE** checks are measured
  by the device's RMM agent. It asks which to collect (:func:`agent_config`)
  and reports every :data:`REPORT_INTERVAL_SECONDS` (:func:`ingest_report`).
  A service check tests that a service is running, stopped, exists or does
  not exist, and can have the agent start, restart or stop it itself when it
  is not running or stopped as expected. A file check passes when a
  path exists (or does not); ``*`` and ``?`` match any name and ``%NAME%`` is
  an environment variable on the device. A process check counts the processes
  running with a name. A Proxmox VE check watches a Proxmox VE host: a guest
  that should be running, storage filling up, ZFS pool health, the latest
  backup job, cluster quorum or an offline node (:mod:`app.services.rmm_proxmox`).
* A **Disk space** check on days until full compares the drive's forecast,
  worked out on the server from a reading a day (:mod:`app.services.rmm_disk_forecasts`),
  each time the agent reports.
* Every disk space check also keeps each drive's own status (:func:`drive_results`,
  :func:`_drive_states`), which the asset page lists separately. The check
  still has one result per device, which its actions and ticket follow.
* **SNMP** checks are polled by the device's RMM agent too: it asks a switch,
  firewall, UPS, printer or other network device on its network for one OID
  (SNMP v1, v2c or v3) and the server compares the value (:func:`evaluate`).
  They must be added for one device, or reach devices through targeting
  rules, so a whole company's agents do not poll the same switch. Community
  strings and v3 passwords are stored encrypted (:func:`snmp_secrets`) and are
  only decrypted into the agent's config.
* **Synology NAS** checks are polled the same way, but the agent walks the
  NAS's volume, drive and system tables and :mod:`app.services.rmm_synology`
  judges them. Each result names the checks it was read for
  (:func:`_synology_item`). Each volume keeps its own status, like a drive.
* **Script** checks queue a Gitea script on the device every
  ``interval_minutes`` and compare its exit code or output with what is
  expected when it finishes (:func:`run_due_script_checks`, :func:`run_finished`).
* **Agent offline** checks compare the agent's last check-in with
  ``duration_minutes`` on the server (:func:`evaluate_offline`).

A problem must last ``duration_minutes`` before the check fails (status
``warning`` until then). When a check starts failing it takes its actions in
the order they are listed (:mod:`app.services.rmm_action_steps`), in any
combination: raise a ticket for the device, run scripts on the device (again
each ``cooldown_minutes`` while it keeps failing, or once when the cooldown is
0), schedule scripts for later (dropped if the check passes before they run;
:func:`run_due_scheduled_checks`) or install Chocolatey packages using the
company’s enabled sources (on Windows, with the same cooldown as scripts). The
ticket can optionally be resolved on recovery. While that ticket is open, later
failures and the recovery are added to it as internal updates. The actions can
be limited to some results (:func:`action_allowed`), such as installing an app
only when a check says "Not installed" and not "Unknown": the check still fails
with any other result but nothing is done until the result matches, which can
be later in the same failure.

While a device has disk, ping, CPU, memory or network checks, the values it
reports are kept in the separate stats database (:mod:`app.core.stats_database`)
for the asset page's charts.
"""

from __future__ import annotations

import json
import math
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping

from loguru import logger

from app.core.config import get_settings
from app.core.logging import log_error, log_info
from app.core.stats_database import stats_db
from app.repositories import assets as assets_repo
from app.repositories import rmm as rmm_repo
from app.repositories import rmm_checks as repo
from app.repositories import rmm_disk_forecasts as disk_forecasts_repo
from app.repositories import rmm_stats as stats_repo
from app.repositories import rmm_targeting as targeting_repo
from app.security.encryption import decrypt_secret, encrypt_secret
from app.services import rmm_action_steps, rmm_actions, rmm_automation, rmm_commands, rmm_scripts, rmm_targeting
from app.services import rmm_disk_trend, rmm_proxmox, rmm_synology
from app.services.rmm_disk_trend import normalise_drive
from app.services.rmm_scripts import RunRequestError
from app.services.rmm_stats import sample_time as _sample_time

RUN_SOURCE = "check"
CHECK_TYPES = {
    "disk": "Disk space",
    "ping": "Ping",
    "cpu": "CPU load",
    "memory": "Free memory",
    "service": "Windows service",
    "network": "Network throughput",
    "file": "File or folder",
    "process": "Process",
    "program": "Program check",
    "proxmox": "Proxmox VE",
    "snmp": "SNMP",
    "synology": "Synology NAS",
    "disk_health": "Disk health",
    "certificate": "Certificate expiry",
    "script": "Script result",
    "offline": "Agent offline",
}
AGENT_TYPES = ("disk", "ping", "cpu", "memory", "service", "network", "file", "process", "program", "proxmox", "snmp",
               "synology", "disk_health", "certificate")
STATS_TYPES = ("disk", "ping", "cpu", "memory", "network")
ACTIONS = {
    "none": "Show the result only",
    "run_script": "Run a script",
    "schedule_script": "Schedule a script",
    "create_ticket": "Create a ticket",
    "install_choco": "Install a Chocolatey package",
}
SCRIPT_ACTIONS = ("run_script", "schedule_script")
# What a check can do when it fails, as listed actions in order.
ACTION_TYPES = ("create_ticket", "run_script", "schedule_script", "install_choco")
STATUSES = {"pending": "Waiting", "passing": "Passing", "warning": "Problem", "failing": "Failing"}
REPORT_INTERVAL_SECONDS = 60
CONFIG_REFRESH_SECONDS = 300
DEFAULT_COOLDOWN_MINUTES = 60
MAX_COOLDOWN_MINUTES = 7 * 24 * 60
MAX_DURATION_MINUTES = 7 * 24 * 60
MIN_OFFLINE_MINUTES = 5
DEFAULT_SCRIPT_INTERVAL = 15
MIN_SCRIPT_INTERVAL = 5
MAX_SCRIPT_INTERVAL = 7 * 24 * 60
MAX_PINGS = 10
UNCHANGED_WRITE_INTERVAL = timedelta(minutes=10)
MAX_SERVICES = 50
MAX_FILES = 50
MAX_PROCESSES = 50
MAX_PROGRAMS = 50
PROGRAM_STATES = {"installed": "Installed", "missing": "Not installed"}
MAX_SNMP = 50
MAX_SNMP_WALKS = 20
# Types that poll another device over SNMP, with the same connection settings and secrets.
SNMP_TYPES = ("snmp", "synology")
SNMP_VERSIONS = {"v2c": "SNMP v2c", "v1": "SNMP v1", "v3": "SNMP v3"}
SNMP_SECURITY_LEVELS = {"authPriv": "Authentication and encryption", "authNoPriv": "Authentication only",
                        "noAuthNoPriv": "No authentication"}
SNMP_AUTH_PROTOCOLS = {"SHA": "SHA-1", "SHA256": "SHA-256", "SHA512": "SHA-512", "MD5": "MD5"}
SNMP_PRIV_PROTOCOLS = {"AES": "AES-128", "AES256": "AES-256", "DES": "DES"}
SNMP_CONDITIONS = {
    "responds": "does not respond",
    "above": "is above",
    "below": "is below",
    "equals": "does not equal",
    "not_equals": "equals",
    "contains": "does not contain",
    "not_contains": "contains",
}
# What the form's condition list reads (the value the check passes with is
# phrased as when it fails in SNMP_CONDITIONS, for the summary).
SNMP_CONDITION_LABELS = {
    "responds": "Only when the device does not answer",
    "above": "Value is above",
    "below": "Value is below",
    "equals": "Value is not",
    "not_equals": "Value is",
    "contains": "Value does not contain",
    "not_contains": "Value contains",
}
# Common OIDs to start from; the technician can edit the OID afterwards.
SNMP_PRESETS: dict[str, dict[str, str]] = {
    "uptime": {"label": "Device is reachable (uptime)", "oid": "1.3.6.1.2.1.1.3.0", "condition": "responds", "value": ""},
    "if_status": {"label": "Interface is up (ifOperStatus, replace 1 with the port's index)",
                  "oid": "1.3.6.1.2.1.2.2.1.8.1", "condition": "equals", "value": "1"},
    "cpu": {"label": "Processor load % (hrProcessorLoad)", "oid": "1.3.6.1.2.1.25.3.3.1.2.1", "condition": "above",
            "value": "80"},
    "ups_battery": {"label": "UPS battery charge % (UPS-MIB)", "oid": "1.3.6.1.2.1.33.1.2.4.0", "condition": "below",
                    "value": "50"},
    "ups_on_battery": {"label": "UPS running on battery (seconds on battery)", "oid": "1.3.6.1.2.1.33.1.2.2.0",
                       "condition": "above", "value": "0"},
    "toner": {"label": "Printer toner or ink level (Printer-MIB)", "oid": "1.3.6.1.2.1.43.11.1.1.9.1.1",
              "condition": "below", "value": "10"},
    "custom": {"label": "Another OID", "oid": "", "condition": "above", "value": ""},
}
SNMP_SECRET_FIELDS = ("snmp_community", "snmp_auth_password", "snmp_priv_password")
SNMP_CONNECTION_FIELDS = ("snmp_host", "snmp_port", "snmp_version", "snmp_username", "snmp_security_level",
                          "snmp_auth_protocol", "snmp_priv_protocol", *SNMP_SECRET_FIELDS)
_OID = re.compile(r"^\.?(?:\d{1,10})(?:\.\d{1,10}){1,127}$")
_SNMP_USER = re.compile(r"^[^\x00-\x1f]{1,64}$")
VERSION_OPERATORS = {"none": "Any version", "eq": "Equals", "ne": "Does not equal",
                     "lt": "Less than", "le": "At most", "gt": "Greater than", "ge": "At least"}

DISK_METRICS = {"free_percent": "free space (%)", "free_gb": "free space (GB)",
                "days_left": "days until full"}
DEFAULT_DAYS_LEFT = 14
MEMORY_METRICS = {"free_percent": "free memory (%)", "free_gb": "free memory (GB)"}
COMPARISONS = {"below": "is below", "above": "is above"}
NETWORK_DIRECTIONS = {"in": "received", "out": "sent", "total": "received and sent"}
SERVICE_STATES = {"running": "Running", "stopped": "Stopped", "exists": "Exists", "missing": "Does not exist"}
# What a service check fails on, by its expected state.
SERVICE_PROBLEMS = {"running": "is not running", "stopped": "is not stopped", "exists": "does not exist",
                    "missing": "exists"}
# Statuses that say nothing about whether a service is installed.
_SERVICE_UNKNOWN = ("unknown", "unsupported")
SERVICE_FIXES = {
    "none": "Do nothing on the device",
    "start": "Start it",
    "restart": "Restart it",
    "stop": "Stop it",
}
FILE_STATES = {"exists": "Exists", "missing": "Does not exist"}
PROCESS_STATES = {"running": "Running", "not_running": "Not running"}
SCRIPT_EXPECTATIONS = {
    "exit_code": "exit code is",
    "output_contains": "output contains",
    "output_not_contains": "output does not contain",
    "output_equals": "output is exactly",
}
# Results each type gives, offered as quick picks for limiting the action.
RESULT_EXAMPLES = {
    "disk": ("was not found on the device",),
    "service": ("Not installed", "Stopped", "Unknown", "Paused"),
    "network": ("was not found on the device",),
    "file": ("Not found", "Found", "Could not check it"),
    "process": ("Not running", "Running", "Could not list processes"),
    "program": ("Not installed", "Installed", "Version mismatch", "Unknown"),
    "proxmox": rmm_proxmox.RESULT_EXAMPLES,
    "synology": rmm_synology.RESULT_EXAMPLES,
    "disk_health": ("SMART predicts failure", "wear", "reallocated", "Unknown"),
    "certificate": ("expired", "expires in", "Could not check it", "No matching certificate"),
    "script": ("Exit code 1", "The script timed out"),
    "offline": ("Has never checked in",),
}
MAX_ACTION_RESULTS = 20
MAX_ACTION_RESULT_LENGTH = 200
CHECK_VARIABLES = (
    ("Check name", "{{check.name}}"),
    ("Check type", "{{check.type}}"),
    ("What it checks", "{{check.target}}"),
    ("Result", "{{check.result}}"),
    ("Device", "{{check.device}}"),
)

_HOST = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.:_-]{0,252})$")
_SERVICE = re.compile(r"^[A-Za-z0-9_.$@][A-Za-z0-9 _.$@()+-]{0,255}$")
_INTERFACE = re.compile(r"^[^\x00-\x1f]{0,255}$")
_MOUNT = re.compile(r"^/[^\x00-\x1f]{0,254}$")
# An absolute path: C:\..., \\server\share, /... or one starting with %NAME%.
_PATH = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\[^\\/\x00-\x1f]|/|%[A-Za-z0-9_()]+%)[^\x00-\x1f]{0,253}$")
_PROCESS = re.compile(r'^[^\x00-\x1f\\/*?"<>|]{1,255}$')

GB = 1024 ** 3

MAX_CERTIFICATES = 50
CERTIFICATE_SOURCES = {
    "endpoint": "A website or service (host:port)",
    "file": "A certificate file",
    "store": "The Windows certificate store",
}
DEFAULT_CERTIFICATE_DAYS = 30
MAX_CERTIFICATE_DAYS = 365
DEFAULT_DISK_WEAR = 80
_ENDPOINT = re.compile(r"^(?:\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9](?:[A-Za-z0-9._-]{0,252})):([0-9]{1,5})$")


class CheckError(ValueError):
    def __init__(self, errors: dict[str, str]):
        super().__init__("; ".join(errors.values()))
        self.errors = errors


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _int(value: Any, default: int, low: int, high: int) -> int:
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def _number(value: Any) -> float | None:
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _round(value: float) -> str:
    return f"{value:.1f}".rstrip("0").rstrip(".")


# --------------------------------------------------------------------------- #
# Which checks reach a device
# --------------------------------------------------------------------------- #


def override_key(check: Mapping[str, Any]) -> tuple[str, str]:
    kind, target = str(check.get("check_type")), str(check.get("target") or "").casefold()
    if kind == "proxmox":
        # Different conditions on the same name (storage "local", guest "local") are different things.
        target = f"{(check.get('settings') or {}).get('condition') or ''}:{target}"
    elif kind == "disk" and (check.get("settings") or {}).get("metric") == "days_left":
        # A forecast for a drive does not replace a limit on its free space.
        target = f"days:{target}"
    elif kind == "snmp":
        # Each OID on a network device is its own thing.
        settings = check.get("settings") or {}
        target = f"{normalise_oid(settings.get('oid'))}@{target}:{_snmp_port(settings)}"
    elif kind == "synology":
        # Each condition, and each named volume, on a NAS is its own thing.
        settings = check.get("settings") or {}
        volume = rmm_synology.volume_name(settings.get("volume")) if settings.get("condition") == "space" else ""
        target = f"{settings.get('condition')}:{volume.casefold()}@{target}:{_snmp_port(settings)}"
    return kind, target


def _specificity(check: Mapping[str, Any]) -> int:
    if check.get("asset_id") is not None:
        return 2
    return 1 if check.get("company_id") is not None else 0


def _in_scope(check: Mapping[str, Any], company_id: int | None, asset_id: int | None) -> bool:
    if check.get("asset_id") is not None:
        return asset_id is not None and int(check["asset_id"]) == int(asset_id)
    if check.get("company_id") is not None:
        return company_id is not None and int(check["company_id"]) == int(company_id)
    return True


def effective_checks(checks: Iterable[Mapping[str, Any]], company_id: int | None, asset_id: int | None,
                     *, include_off: bool = False) -> list[dict[str, Any]]:
    """The checks a device runs.

    For each :func:`override_key` only the checks from the most specific scope
    that has any count; when ``include_off`` is false those that are off are
    then left out. Checks from other companies or devices are ignored."""

    groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for check in checks:
        if not _in_scope(check, company_id, asset_id):
            continue
        groups[override_key(check)].append(dict(check))
    chosen: list[dict[str, Any]] = []
    for items in groups.values():
        level = max(_specificity(item) for item in items)
        for item in items:
            if _specificity(item) != level:
                continue
            if item.get("is_enabled") or include_off:
                chosen.append(item)
    return sorted(chosen, key=lambda item: int(item["id"]))


def replaced_by(check: Mapping[str, Any], checks: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """More specific checks for the same thing that replace ``check`` (for the device or company)."""

    key = override_key(check)
    level = _specificity(check)
    return [dict(other) for other in checks if override_key(other) == key and _specificity(other) > level]


async def matching_checks_for_agents(
    checks: Iterable[Mapping[str, Any]], agents: Iterable[Mapping[str, Any]],
) -> dict[int, list[dict[str, Any]]]:
    """The checks in each agent's scope whose target rules match its device,
    before scope overrides are resolved.

    Inventory is loaded in one batch for agents with valid scoped rule trees;
    legacy unrestricted checks require no additional inventory queries.
    """

    candidates = []
    matchers = {}
    for check in checks:
        row = dict(check)
        if row.get("target_rules") is not None:
            try:
                matchers[int(row["id"])] = rmm_targeting.compile_rules(row["target_rules"])
            except (ValueError, TypeError, OverflowError, RecursionError):
                continue  # corrupt rules may never become unrestricted
        candidates.append(row)
    devices = {int(agent["id"]): dict(agent) for agent in agents}
    scoped = {
        agent_id: [check for check in candidates if _in_scope(check, agent.get("company_id"), agent.get("asset_id"))]
        for agent_id, agent in devices.items()
    }
    rule_devices = [agent for agent_id, agent in devices.items()
                    if any(check.get("target_rules") is not None for check in scoped[agent_id])]
    contexts = await targeting_repo.contexts_for_agents(rule_devices) if rule_devices else {}
    return {
        agent_id: [check for check in scoped[agent_id]
                   if check.get("target_rules") is None or matchers[int(check["id"])](contexts.get(agent_id))]
        for agent_id in devices
    }


async def targeted_checks_for_agents(
    checks: Iterable[Mapping[str, Any]], agents: Iterable[Mapping[str, Any]], *, include_off: bool = False,
) -> dict[int, list[dict[str, Any]]]:
    """Select checks against current inventory before resolving scope overrides.

    A disabled override only switches off checks on devices its rules match.
    """

    devices = {int(agent["id"]): dict(agent) for agent in agents}
    matching = await matching_checks_for_agents(checks, devices.values())
    return {
        agent_id: effective_checks(matching[agent_id], agent.get("company_id"), agent.get("asset_id"),
                                   include_off=include_off)
        for agent_id, agent in devices.items()
    }


async def checks_for_agent(agent: Mapping[str, Any], *, with_secrets: bool = False,
                           include_off: bool = False) -> list[dict[str, Any]]:
    company_id = int(agent["company_id"]) if agent.get("company_id") is not None else None
    asset_id = int(agent["asset_id"]) if agent.get("asset_id") is not None else None
    checks = await repo.list_checks_for_device(company_id, asset_id, with_secrets=with_secrets)
    selected = await targeted_checks_for_agents(checks, [agent], include_off=include_off)
    return selected[int(agent["id"])]


# --------------------------------------------------------------------------- #
# Describing checks
# --------------------------------------------------------------------------- #


def describe_drive(check: Mapping[str, Any], drive: str) -> str:
    """When the check fails for one of its :func:`drive_results`, in words."""

    if check.get("check_type") == "synology":
        return describe({**check, "settings": {**(check.get("settings") or {}), "volume": drive}})
    return describe({**check, "target": drive})


def describe(check: Mapping[str, Any]) -> str:
    """When the check fails, in words."""

    kind = check.get("check_type")
    settings = check.get("settings") or {}
    target = check.get("target") or ""
    duration = int(check.get("duration_minutes") or 0)
    lasting = f" for {duration} minute{'s' if duration != 1 else ''}" if duration and kind != "offline" else ""
    if kind == "disk":
        drive = "any drive" if target in ("", "*") else target
        if settings.get("metric") == "days_left":
            days = int(float(settings.get("threshold") or DEFAULT_DAYS_LEFT))
            return f"{drive[:1].upper()}{drive[1:]} fills up within {days} day{'s' if days != 1 else ''}{lasting}"
        percent = settings.get("metric") == "free_percent"
        limit = _round(float(settings.get("threshold") or 0)) + ("%" if percent else " GB")
        return f"Free space on {drive} {COMPARISONS.get(settings.get('operator'), 'is below')} {limit}{lasting}"
    if kind == "ping":
        text = f"Ping {target} loses {int(settings.get('max_loss_percent') or 100)}% or more of its replies"
        if settings.get("max_latency_ms"):
            text += f" or takes over {int(settings['max_latency_ms'])} ms"
        return text + lasting
    if kind == "cpu":
        return f"CPU is over {_round(float(settings.get('threshold') or 0))}%{lasting}"
    if kind == "memory":
        unit = "%" if settings.get("metric") == "free_percent" else " GB"
        return f"Free memory is below {_round(float(settings.get('threshold') or 0))}{unit}{lasting}"
    if kind == "service":
        problem = SERVICE_PROBLEMS.get(settings.get("expected") or "running", SERVICE_PROBLEMS["running"])
        text = f"{target} {problem}{lasting}"
        fix = settings.get("fix") or "none"
        if fix in ("start", "restart", "stop"):
            text += f"; the agent will {fix} it"
        return text
    if kind == "file":
        state = "does not exist" if settings.get("expected", "exists") == "exists" else "exists"
        return f"{target} {state}{lasting}"
    if kind == "process":
        state = "is not running" if settings.get("expected", "running") == "running" else "is running"
        return f"{target} {state}{lasting}"
    if kind == "program":
        if settings.get("expected", "installed") == "missing":
            return f"{target} is installed{lasting}"
        operator = settings.get("version_operator", "none")
        version = settings.get("version", "")
        requirement = (f" or its version fails the requirement: {VERSION_OPERATORS.get(operator, operator).lower()} {version}"
                       if operator != "none" else "")
        return f"{target} is not installed{requirement}{lasting}"
    if kind == "proxmox":
        return rmm_proxmox.describe(str(settings.get("condition") or ""), target, settings) + lasting
    if kind == "snmp":
        condition = settings.get("condition") or "responds"
        where = f"{target}" + (f":{_snmp_port(settings)}" if _snmp_port(settings) != 161 else "")
        if condition == "responds":
            return f"{where} does not answer SNMP for {normalise_oid(settings.get('oid'))}{lasting}"
        return (f"SNMP {normalise_oid(settings.get('oid'))} on {where} "
                f"{SNMP_CONDITIONS.get(condition, condition)} {settings.get('value') or ''}".rstrip() + lasting)
    if kind == "synology":
        return rmm_synology.describe(target, settings) + lasting
    if kind == "network":
        where = f"{target}" if target else "All interfaces"
        return (f"{where}: data {NETWORK_DIRECTIONS.get(settings.get('direction'), 'received and sent')} "
                f"{COMPARISONS.get(settings.get('operator'), 'is above')} "
                f"{_round(float(settings.get('threshold_mbps') or 0))} Mbps{lasting}")
    if kind == "disk_health":
        disk = f"Disk {target}" if target else "Any disk"
        parts = ["reports a SMART failure", f"is {int(settings.get('wear_percent') or DEFAULT_DISK_WEAR)}% worn"]
        if settings.get("max_temperature_c"):
            parts.append(f"runs above {_round(float(settings['max_temperature_c']))} °C")
        if settings.get("bad_sectors"):
            parts.append("has reallocated or pending sectors")
        return f"{disk} {', '.join(parts[:-1])} or {parts[-1]}{lasting}"
    if kind == "certificate":
        days = int(settings.get("warn_days") or DEFAULT_CERTIFICATE_DAYS)
        source = settings.get("source") or "endpoint"
        where = {"endpoint": f"The certificate on {target}", "file": f"The certificate in {target}",
                 "store": ("A certificate in the Windows store" if target in ("", "*")
                           else f"A Windows store certificate matching “{target}”")}.get(source, target)
        return f"{where} expires within {days} day{'s' if days != 1 else ''}{lasting}"
    if kind == "script":
        name = check.get("check_script_name") or "The script"
        expect = settings.get("expect") or "exit_code"
        value = settings.get("value") if settings.get("value") not in (None, "") else "0"
        every = int(settings.get("interval_minutes") or DEFAULT_SCRIPT_INTERVAL)
        return f"{name}, run every {every} min, fails unless its {SCRIPT_EXPECTATIONS.get(expect, expect)} “{value}”{lasting}"
    if kind == "offline":
        return f"The agent has not checked in for {duration} minute{'s' if duration != 1 else ''}"
    return str(kind)


def action_results(check: Mapping[str, Any]) -> list[str]:
    """The results the check's action is limited to; empty acts on every failure."""

    values = (check.get("settings") or {}).get("action_results") or []
    return [str(value) for value in values if str(value).strip()] if isinstance(values, list) else []


def action_allowed(check: Mapping[str, Any], result: str) -> bool:
    """Whether a failing result should trigger the action: it contains one of
    the chosen results (ignoring case), or no results were chosen."""

    wanted = action_results(check)
    text = str(result or "").casefold()
    return not wanted or any(value.casefold() in text for value in wanted)


def describe_action_results(check: Mapping[str, Any]) -> str:
    """The action's result limit in words, or "" when it has none."""

    wanted = action_results(check)
    if not wanted or not rmm_action_steps.steps(check):
        return ""
    quoted = [f"“{value}”" for value in wanted]
    listed = quoted[0] if len(quoted) == 1 else ", ".join(quoted[:-1]) + f" or {quoted[-1]}"
    return f"only when the result contains {listed}"


def parse_action_results(value: Any, errors: dict[str, str]) -> list[str]:
    """One result per line, blanks and repeats dropped."""

    if isinstance(value, (list, tuple)):
        items = [str(item) for item in value]
    else:
        items = str(value or "").splitlines()
    results: list[str] = []
    seen: set[str] = set()
    for item in items:
        text = item.strip()
        if not text or text.casefold() in seen:
            continue
        if len(text) > MAX_ACTION_RESULT_LENGTH or re.search(r"[\x00-\x1f]", text):
            errors["action_results"] = f"Keep each result to {MAX_ACTION_RESULT_LENGTH} characters on one line."
            continue
        seen.add(text.casefold())
        results.append(text)
    if len(results) > MAX_ACTION_RESULTS:
        errors["action_results"] = f"Choose at most {MAX_ACTION_RESULTS} results."
    return results


def can_edit(check: Mapping[str, Any], *, company_id: int, is_super_admin: bool) -> bool:
    if check.get("company_id") is None:
        return is_super_admin
    return int(check["company_id"]) == int(company_id)


# --------------------------------------------------------------------------- #
# Saving
# --------------------------------------------------------------------------- #


def parse_settings(check_type: str, form: Mapping[str, Any]) -> tuple[str, dict[str, Any], int, dict[str, str]]:
    """Read the type's own fields. Returns the target, settings, duration and errors."""

    errors: dict[str, str] = {}
    settings: dict[str, Any] = {}
    target = ""
    duration = _int(form.get("duration_minutes"), 0, 0, MAX_DURATION_MINUTES)

    def threshold(field: str, *, low: float = 0, high: float | None = None, label: str = "a number") -> float:
        value = _number(form.get(field))
        if value is None or value < low or (high is not None and value > high):
            limit = f" from {_round(low)} to {_round(high)}" if high is not None else f" of at least {_round(low)}"
            errors[field] = f"Enter {label}{limit}."
            return 0.0
        return value

    if check_type == "disk":
        target = normalise_drive(form.get("disk_drive")) or "*"
        if target != "*" and not (len(target) == 2 and target[1] == ":") and not _MOUNT.match(target):
            errors["disk_drive"] = "Enter a drive letter such as C:, a mount point such as /var, or * for every drive."
        metric = str(form.get("disk_metric") or "free_percent")
        if metric not in DISK_METRICS:
            errors["disk_metric"] = "Choose percent, GB or days until full."
        operator = str(form.get("disk_operator") or "below")
        if operator not in COMPARISONS:
            errors["disk_operator"] = "Choose below or above."
        if metric == "days_left":
            settings = {"metric": metric, "operator": "below", "threshold": threshold(
                "disk_threshold", low=1, high=rmm_disk_trend.HORIZON_DAYS, label="a number of days")}
        else:
            settings = {"metric": metric, "operator": operator, "threshold": threshold(
                "disk_threshold", high=100 if metric == "free_percent" else None, label="the free space")}
    elif check_type == "ping":
        target = str(form.get("ping_target") or "").strip()
        if not _HOST.match(target) or ".." in target:
            errors["ping_target"] = "Enter a host name or IP address to ping."
        settings = {
            "max_loss_percent": _int(form.get("ping_loss"), 100, 1, 100),
            "max_latency_ms": _int(form.get("ping_latency"), 0, 0, 60_000) or None,
        }
    elif check_type == "cpu":
        settings = {"threshold": threshold("cpu_threshold", low=1, high=100, label="a percentage")}
    elif check_type == "memory":
        metric = str(form.get("memory_metric") or "free_percent")
        if metric not in MEMORY_METRICS:
            errors["memory_metric"] = "Choose percent or GB."
        settings = {"metric": metric, "threshold": threshold(
            "memory_threshold", high=100 if metric == "free_percent" else None, label="the free memory")}
    elif check_type == "service":
        target = str(form.get("service_name") or "").strip()
        if not _SERVICE.match(target):
            errors["service_name"] = "Enter the service's name (not its display name), such as Spooler."
        expected = str(form.get("service_expected") or "running")
        if expected not in SERVICE_STATES:
            errors["service_expected"] = "Choose running, stopped, exists or does not exist."
        fix = str(form.get("service_fix") or "none")
        allowed = {"running": ("none", "start", "restart"), "stopped": ("none", "stop")}.get(expected, ("none",))
        if fix not in allowed:
            errors["service_fix"] = {
                "running": "A service that should be running can be started or restarted.",
                "stopped": "A service that should be stopped can only be stopped.",
            }.get(expected, "The agent cannot install or remove a service; choose to do nothing on the device.")
        settings = {"expected": expected, "fix": fix}
    elif check_type == "file":
        target = str(form.get("file_path") or "").strip()
        if len(target) > 255 or not _PATH.match(target):
            errors["file_path"] = ("Enter a full path such as C:\\Program Files\\App\\app.exe, /etc/app.conf or "
                                   "%ProgramData%\\App, up to 255 characters.")
        expected = str(form.get("file_expected") or "exists")
        if expected not in FILE_STATES:
            errors["file_expected"] = "Choose exists or does not exist."
        settings = {"expected": expected}
    elif check_type == "process":
        target = str(form.get("process_name") or "").strip()
        if not _PROCESS.match(target):
            errors["process_name"] = "Enter the process's name, such as notepad.exe or nginx, not its path."
        expected = str(form.get("process_expected") or "running")
        if expected not in PROCESS_STATES:
            errors["process_expected"] = "Choose running or not running."
        settings = {"expected": expected}
    elif check_type == "program":
        target = str(form.get("program_name") or "").strip()
        if not target or len(target) > 255 or re.search(r"[\x00-\x1f]", target):
            errors["program_name"] = "Enter the exact installed program name, up to 255 characters."
        expected = str(form.get("program_expected") or "installed")
        if expected not in PROGRAM_STATES:
            errors["program_expected"] = "Choose installed or not installed."
        operator = str(form.get("program_version_operator") or "none") if expected == "installed" else "none"
        if operator not in VERSION_OPERATORS:
            errors["program_version_operator"] = "Choose a version comparison."
        version = str(form.get("program_version") or "").strip() if operator != "none" else ""
        if operator != "none" and (len(version) > 255 or not re.fullmatch(r"[vV]?\d+(?:\.\d+)*", version)):
            errors["program_version"] = "Enter a numeric version such as 1.2.3."
        settings = {"expected": expected, "version_operator": operator, "version": version}
    elif check_type == "proxmox":
        condition = str(form.get("proxmox_condition") or "guest")
        if condition not in rmm_proxmox.CONDITIONS:
            errors["proxmox_condition"] = "Choose what to watch on the Proxmox VE host."
        target = str(form.get("proxmox_target") or "").strip() if condition in rmm_proxmox.TARGETED else ""
        if len(target) > 128 or re.search(r"[\x00-\x1f]", target):
            errors["proxmox_target"] = "Keep the name to 128 characters on one line."
        elif condition == "guest" and target in ("", "*"):
            errors["proxmox_target"] = "Enter the VMID or name of the virtual machine or container, such as 101."
        settings = {"condition": condition}
        if condition == "storage":
            settings["threshold"] = threshold("proxmox_threshold", low=1, high=100, label="a percentage")
    elif check_type == "network":
        target = str(form.get("network_interface") or "").strip()
        if not _INTERFACE.match(target):
            errors["network_interface"] = "That interface name is not valid."
        direction = str(form.get("network_direction") or "total")
        if direction not in NETWORK_DIRECTIONS:
            errors["network_direction"] = "Choose received, sent or both."
        operator = str(form.get("network_operator") or "above")
        if operator not in COMPARISONS:
            errors["network_operator"] = "Choose below or above."
        settings = {"direction": direction, "operator": operator,
                    "threshold_mbps": threshold("network_threshold", label="the throughput in Mbps")}
    elif check_type == "script":
        expect = str(form.get("script_expect") or "exit_code")
        if expect not in SCRIPT_EXPECTATIONS:
            errors["script_expect"] = "Choose what the script must return."
        value = str(form.get("script_value") or "").strip()[:1024]
        if expect == "exit_code":
            value = value or "0"
            if not re.fullmatch(r"-?\d{1,10}", value):
                errors["script_value"] = "Exit codes are whole numbers."
        elif not value:
            errors["script_value"] = "Enter the text to look for."
        settings = {"expect": expect, "value": value,
                    "interval_minutes": _int(form.get("script_interval"), DEFAULT_SCRIPT_INTERVAL,
                                             MIN_SCRIPT_INTERVAL, MAX_SCRIPT_INTERVAL)}
    elif check_type == "snmp":
        target, settings = _parse_snmp(form, errors)
    elif check_type == "synology":
        target, connection = _parse_snmp_connection(form, errors)
        if connection["version"] in SNMP_VERSIONS and connection["version"] not in rmm_synology.SNMP_VERSIONS:
            errors["snmp_version"] = "Choose SNMP v2c or v3. Synology volume sizes can't be read with v1."
        condition = str(form.get("synology_condition") or "space")
        if condition not in rmm_synology.CONDITIONS:
            errors["synology_condition"] = "Choose what to watch on the NAS."
        settings = {**connection, "condition": condition}
        if condition == "space":
            volume = rmm_synology.volume_name(form.get("synology_volume"))
            if len(volume) > 128 or re.search(r"[\x00-\x1f]", volume):
                errors["synology_volume"] = "Keep the volume's name to 128 characters on one line."
            metric = str(form.get("synology_metric") or "free_percent")
            if metric not in rmm_synology.METRICS:
                errors["synology_metric"] = "Choose percent or GB."
            settings.update(volume=volume, metric=metric, threshold=threshold(
                "synology_threshold", high=100 if metric == "free_percent" else None, label="the free space"))
        elif condition == "temperature":
            settings["max_temperature_c"] = threshold("synology_temperature", low=1, high=150, label="a temperature in °C")
    elif check_type == "disk_health":
        target = str(form.get("disk_health_disk") or "").strip()
        if len(target) > 128 or re.search(r"[\x00-\x1f]", target):
            errors["disk_health_disk"] = "Keep the disk name to 128 characters on one line, or leave it empty for every disk."
        temperature = str(form.get("disk_health_temperature") or "").strip()
        settings = {
            "wear_percent": _int(form.get("disk_health_wear"), DEFAULT_DISK_WEAR, 1, 100),
            "max_temperature_c": (threshold("disk_health_temperature", low=1, high=150, label="a temperature in °C")
                                  if temperature else None),
            "bad_sectors": str(form.get("disk_health_bad_sectors") or "").lower() in ("1", "on", "true", "yes"),
        }
    elif check_type == "certificate":
        source = str(form.get("certificate_source") or "endpoint")
        target = str(form.get("certificate_target") or "").strip()
        if source not in CERTIFICATE_SOURCES:
            errors["certificate_source"] = "Choose where the certificate is."
        elif source == "endpoint":
            match = _ENDPOINT.match(target)
            if not match or ".." in target or not 1 <= int(match.group(1)) <= 65535:
                errors["certificate_target"] = "Enter a host name and port such as intranet.example.local:443."
        elif source == "file":
            if len(target) > 255 or not _PATH.match(target):
                errors["certificate_target"] = "Enter the certificate file's full path, such as /etc/ssl/certs/app.pem."
        else:
            target = target or "*"
            if len(target) > 255 or re.search(r"[\x00-\x1f]", target):
                errors["certificate_target"] = "Enter part of the certificate's subject, or * for every certificate."
        settings = {"source": source, "warn_days": _int(form.get("certificate_days"), DEFAULT_CERTIFICATE_DAYS, 1,
                                                         MAX_CERTIFICATE_DAYS)}
    elif check_type == "offline":
        duration = _int(form.get("duration_minutes"), 30, MIN_OFFLINE_MINUTES, MAX_DURATION_MINUTES)
    return target, settings, duration, errors


# --------------------------------------------------------------------------- #
# SNMP
# --------------------------------------------------------------------------- #


def normalise_oid(value: Any) -> str:
    return str(value or "").strip().lstrip(".")


def _snmp_port(settings: Mapping[str, Any]) -> int:
    return _int(settings.get("port"), 161, 1, 65535)


def _parse_snmp_connection(form: Mapping[str, Any], errors: dict[str, str]) -> tuple[str, dict[str, Any]]:
    """The device and how to sign in to it, other than its secrets (:func:`snmp_secrets`)."""

    target = str(form.get("snmp_host") or "").strip()
    if not _HOST.match(target) or ".." in target:
        errors["snmp_host"] = "Enter the network device's host name or IP address."
    version = str(form.get("snmp_version") or "v2c")
    if version not in SNMP_VERSIONS:
        errors["snmp_version"] = "Choose SNMP v1, v2c or v3."
    port_text = str(form.get("snmp_port") or "161").strip()
    if not port_text.isdigit() or not 1 <= int(port_text) <= 65535:
        errors["snmp_port"] = "Enter a port from 1 to 65535 (SNMP uses 161)."
    settings: dict[str, Any] = {"version": version, "port": int(port_text) if port_text.isdigit() else 161}
    if version == "v3":
        username = str(form.get("snmp_username") or "").strip()
        if not _SNMP_USER.match(username):
            errors["snmp_username"] = "Enter the SNMP v3 user name."
        level = str(form.get("snmp_security_level") or "authPriv")
        if level not in SNMP_SECURITY_LEVELS:
            errors["snmp_security_level"] = "Choose the security level."
        auth = str(form.get("snmp_auth_protocol") or "SHA")
        if auth not in SNMP_AUTH_PROTOCOLS:
            errors["snmp_auth_protocol"] = "Choose the authentication protocol."
        priv = str(form.get("snmp_priv_protocol") or "AES")
        if priv not in SNMP_PRIV_PROTOCOLS:
            errors["snmp_priv_protocol"] = "Choose the encryption protocol."
        settings.update(username=username, security_level=level, auth_protocol=auth, priv_protocol=priv)
    return target, settings


def _parse_snmp(form: Mapping[str, Any], errors: dict[str, str]) -> tuple[str, dict[str, Any]]:
    """An SNMP check's fields other than its secrets (:func:`snmp_secrets`)."""

    target, connection = _parse_snmp_connection(form, errors)
    preset = str(form.get("snmp_preset") or "custom")
    if preset not in SNMP_PRESETS:
        preset = "custom"
    oid = normalise_oid(form.get("snmp_oid"))
    if not _OID.match(oid):
        errors["snmp_oid"] = "Enter a numeric OID such as 1.3.6.1.2.1.1.3.0."
    condition = str(form.get("snmp_condition") or "responds")
    if condition not in SNMP_CONDITIONS:
        errors["snmp_condition"] = "Choose when the check fails."
    value = str(form.get("snmp_value") or "").strip()[:255]
    if condition in ("above", "below") and _number(value) is None:
        errors["snmp_value"] = "Enter a number to compare the value with."
    elif condition in ("equals", "not_equals", "contains", "not_contains") and not value:
        errors["snmp_value"] = "Enter the value to compare with."
    if condition == "responds":
        value = ""
    return target, {**connection, "preset": preset, "oid": oid, "condition": condition, "value": value}


def _stored_snmp_secrets(settings: Mapping[str, Any] | None) -> dict[str, str]:
    encrypted = (settings or {}).get("secret_encrypted")
    if not encrypted:
        return {}
    try:
        values = json.loads(decrypt_secret(str(encrypted), allow_plaintext=False, field="rmm_check_snmp"))
    except Exception as exc:  # noqa: BLE001 - a key change leaves the secret unreadable
        log_error("Could not read an SNMP check's stored credentials", error=str(exc))
        return {}
    return {key: str(value) for key, value in values.items() if key in SNMP_SECRET_FIELDS and value}


def snmp_secrets(settings: Mapping[str, Any], form: Mapping[str, Any], existing: Mapping[str, Any] | None,
                 errors: dict[str, str]) -> str | None:
    """Encrypt the SNMP community or v3 passwords. A blank field keeps the saved
    value when the check is edited, so secrets are never sent back to the browser."""

    saved = _stored_snmp_secrets((existing or {}).get("settings") if (existing or {}).get("check_type") in SNMP_TYPES else None)
    secrets: dict[str, str] = {}
    for field in SNMP_SECRET_FIELDS:
        typed = str(form.get(field) or "")
        if len(typed) > 255 or re.search(r"[\x00-\x1f]", typed):
            errors[field] = "Keep it to 255 characters on one line."
        secrets[field] = typed or saved.get(field, "")
    version, level = settings.get("version"), settings.get("security_level")
    if version in ("v1", "v2c"):
        if not secrets["snmp_community"]:
            errors["snmp_community"] = "Enter the community string (often public on read-only devices)."
        secrets = {"snmp_community": secrets["snmp_community"]}
    else:
        if level in ("authNoPriv", "authPriv") and len(secrets["snmp_auth_password"]) < 8:
            errors["snmp_auth_password"] = "Enter the authentication password (at least 8 characters)."
        if level == "authPriv" and len(secrets["snmp_priv_password"]) < 8:
            errors["snmp_priv_password"] = "Enter the encryption password (at least 8 characters)."
        secrets.pop("snmp_community", None)
        if level == "noAuthNoPriv":
            secrets = {}
        elif level == "authNoPriv":
            secrets.pop("snmp_priv_password", None)
    secrets = {key: value for key, value in secrets.items() if value}
    return encrypt_secret(json.dumps(secrets)) if secrets else None


def snmp_secret_status(check: Mapping[str, Any]) -> dict[str, bool]:
    """Which secrets a saved SNMP or Synology NAS check holds, for "saved, leave blank to keep" hints."""

    if check.get("check_type") not in SNMP_TYPES:
        return {}
    saved = _stored_snmp_secrets(check.get("settings"))
    return {field: bool(saved.get(field)) for field in SNMP_SECRET_FIELDS}


async def _copied_snmp_details(check_id: Any, *, company_id: int, is_super_admin: bool) -> dict[str, str] | None:
    """Another check's SNMP details as form fields, or None when the user can't edit that check.

    The address comes with them, so that a saved password is only ever sent to
    the device it was saved for."""

    try:
        source = await repo.get_check(int(str(check_id)), with_secrets=True)
    except ValueError:
        return None
    if (not source or source.get("check_type") not in SNMP_TYPES
            or not can_edit(source, company_id=company_id, is_super_admin=is_super_admin)):
        return None
    settings = source.get("settings") or {}
    return {
        "snmp_host": str(source.get("target") or ""), "snmp_port": str(_snmp_port(settings)),
        **{f"snmp_{field}": str(settings.get(field) or "")
           for field in ("version", "username", "security_level", "auth_protocol", "priv_protocol")},
        **{field: "" for field in SNMP_SECRET_FIELDS}, **_stored_snmp_secrets(settings),
    }


def _snmp_connection(check: Mapping[str, Any]) -> dict[str, Any]:
    """The device and its sign-in, decrypted for the agent's config."""

    settings = check.get("settings") or {}
    secrets = _stored_snmp_secrets(settings)
    target: dict[str, Any] = {
        "host": str(check.get("target") or ""), "port": _snmp_port(settings),
        "version": settings.get("version") or "v2c",
    }
    if target["version"] == "v3":
        target.update(
            username=settings.get("username") or "", security_level=settings.get("security_level") or "authPriv",
            auth_protocol=settings.get("auth_protocol") or "SHA", auth_password=secrets.get("snmp_auth_password", ""),
            priv_protocol=settings.get("priv_protocol") or "AES", priv_password=secrets.get("snmp_priv_password", ""),
        )
    else:
        target["community"] = secrets.get("snmp_community", "")
    return target


def _snmp_target(check: Mapping[str, Any]) -> dict[str, Any] | None:
    oid = normalise_oid((check.get("settings") or {}).get("oid"))
    return {**_snmp_connection(check), "oids": [oid]} if oid else None


def _synology_item(check: Mapping[str, Any], report: Mapping[str, Any]) -> dict[str, Any] | None:
    """What the agent read from the NAS for this check.

    Matched by the check as well as the address: checks with different sign-ins
    for one NAS each have their own result."""

    host, port = str(check.get("target") or "").casefold(), _snmp_port(check.get("settings") or {})
    return next((item for item in report.get("snmp_walks") or []
                 if int(check["id"]) in (item.get("checks") or [])
                 and str(item.get("host") or "").casefold() == host and int(item.get("port") or 161) == port), None)


def _snmp_result(check: Mapping[str, Any], report: Mapping[str, Any]) -> tuple[bool, str] | None:
    settings = check.get("settings") or {}
    host = str(check.get("target") or "").casefold()
    port, oid = _snmp_port(settings), normalise_oid(settings.get("oid"))
    item = next((entry for entry in report.get("snmp") or []
                 if str(entry.get("host") or "").casefold() == host
                 and int(entry.get("port") or 161) == port and normalise_oid(entry.get("oid")) == oid), None)
    if item is None:
        return None
    if item.get("error"):
        return True, f"No SNMP answer from {check.get('target')}: {str(item['error'])[:200]}"
    value = str(item.get("value") if item.get("value") is not None else "")[:255]
    shown = f"{oid} = {value}" if value else f"{oid} answered with no value"
    condition = settings.get("condition") or "responds"
    expected = str(settings.get("value") or "")
    if condition == "responds":
        return False, shown
    if condition in ("above", "below"):
        number, limit = _number(value), _number(expected)
        if number is None or limit is None:
            return True, f"{shown} (not a number)"
        problem = number > limit if condition == "above" else number < limit
        return problem, shown
    if condition in ("equals", "not_equals"):
        left, right = _number(value), _number(expected)
        same = left == right if left is not None and right is not None else value.casefold() == expected.casefold()
        return (not same if condition == "equals" else same), shown
    found = expected.casefold() in value.casefold()
    return (not found if condition == "contains" else found), shown


async def save_check(
    *,
    check_id: int | None,
    company_id: int,
    form: Mapping[str, Any],
    user_id: int | None,
    is_super_admin: bool,
) -> int:
    """Create or update a check from the checks page. ``company_id`` is the
    company the technician is working in."""

    errors: dict[str, str] = {}
    existing = await repo.get_check(check_id, with_secrets=True) if check_id is not None else None
    name = str(form.get("name") or "").strip()[:255]
    if not name:
        errors["name"] = "Give the check a name."
    scope = str(form.get("scope") or "company")
    check_company_id: int | None = company_id
    asset_id: int | None = None
    if scope == "global":
        if not is_super_admin:
            errors["scope"] = "Only super admins can add checks for every company."
        check_company_id = None
    elif scope == "asset":
        try:
            asset_id = int(str(form.get("asset_id") or ""))
        except ValueError:
            asset_id = None
        asset = await assets_repo.get_asset_by_id(asset_id) if asset_id else None
        if not asset or int(asset.get("company_id") or 0) != int(company_id):
            errors["asset_id"] = "Choose a device in this company."
    elif scope != "company":
        errors["scope"] = "Choose who the check applies to."
    raw_rules = form.get("target_rules")
    target_mode = str(form.get("target_mode") or ("rules" if raw_rules is not None else "all")).strip().lower()
    target_rules = None
    if target_mode == "rules":
        try:
            if isinstance(raw_rules, str):
                raw_rules = json.loads(raw_rules)
            target_rules = rmm_targeting.validate_rules(raw_rules)
        except (ValueError, TypeError, OverflowError, RecursionError) as exc:
            errors["target_rules"] = str(exc) or "Add at least one valid targeting condition."
    elif target_mode != "all":
        errors["target_mode"] = "Choose all devices in scope or advanced rules."
    check_type = str(form.get("check_type") or "")
    if check_type not in CHECK_TYPES:
        errors["check_type"] = "Choose what to check."
        target, settings, duration = "", {}, 0
    else:
        details: Mapping[str, Any] = form
        copying = check_type in SNMP_TYPES and bool(str(form.get("snmp_same_as") or "").strip())
        copied = (await _copied_snmp_details(form.get("snmp_same_as"), company_id=company_id, is_super_admin=is_super_admin)
                  if copying else None)
        if copied:
            details = {**{key: form.get(key) for key in form}, **copied}
        target, settings, duration, type_errors = parse_settings(check_type, details)
        if check_type in SNMP_TYPES:
            if asset_id is None and target_rules is None and "asset_id" not in errors:
                errors["scope"] = (f"{CHECK_TYPES[check_type]} checks are polled by a device on the same network: add the check to "
                                   "that device, or use advanced rules to choose the devices that poll it.")
            settings["secret_encrypted"] = snmp_secrets(settings, details, None if copied else existing, type_errors)
        if copying:
            # The fields these belong to are hidden while details are copied.
            hidden = [type_errors.pop(field) for field in SNMP_CONNECTION_FIELDS if field in type_errors]
            if copied is None:
                type_errors["snmp_same_as"] = "Choose one of the listed checks, or enter the SNMP details."
            elif hidden:
                type_errors["snmp_same_as"] = f"That check's SNMP details can't be used here. {hidden[0]}"
        errors.update(type_errors)
    legacy_action = str(form.get("action") or "none")
    if not rmm_action_steps.form_list(form, "action_key") and legacy_action not in ACTIONS:
        errors["action"] = "Choose what happens when the check fails."
    actions = await rmm_action_steps.parse_steps(
        form, types=ACTION_TYPES, company_id=check_company_id, existing=rmm_action_steps.steps(existing),
        errors=errors, legacy_action=legacy_action,
    )
    limited = parse_action_results(form.get("action_results"), errors) if actions else []
    if limited:
        settings = {**settings, "action_results": limited}

    check_script: dict[str, Any] | None = None
    check_entries: dict[str, str] = {}
    if check_type == "script":
        try:
            check_script = await rmm_automation._scoped_script(form.get("check_script_id"), check_company_id)
        except RunRequestError as exc:
            errors["check_script_id"] = "; ".join(exc.errors.values())
        if check_script is not None:
            target = str(check_script["id"])
            same = bool(existing) and existing.get("check_script_id") == check_script["id"]
            check_entries = rmm_action_steps.script_entries(
                form, "check_entry:", check_script, (existing or {}).get("check_entries_encrypted"), same)
    if errors:
        raise CheckError(errors)

    # The older single-action columns follow the first action of each kind.
    legacy = rmm_action_steps.legacy_columns(actions, none="none")
    if legacy["package_id"]:
        settings = {**settings, "package_id": legacy["package_id"]}
    if check_script is not None:
        timeout = rmm_scripts.clamp_timeout(form.get("timeout_seconds"),
                                            int(check_script.get("default_timeout_seconds") or 600))
    else:
        timeout = int(legacy["script_timeout_seconds"] or 600)
    values = {
        "name": name,
        "company_id": check_company_id,
        "asset_id": asset_id,
        "target_rules": target_rules,
        "check_type": check_type,
        "target": target,
        "settings": settings,
        "duration_minutes": duration,
        "check_script_id": int(check_script["id"]) if check_script else None,
        "check_entries_encrypted": encrypt_secret(json.dumps(check_entries)) if check_entries else None,
        "check_inputs": rmm_scripts.stored_inputs(check_script, check_entries) if check_script else [],
        "action": legacy["action"],
        "auto_close_when_resolved": legacy["auto_close_when_resolved"],
        "script_id": legacy["script_id"],
        "entries_encrypted": legacy["entries_encrypted"],
        "inputs": legacy["inputs"],
        "timeout_seconds": timeout,
        "cooldown_minutes": _int(form.get("cooldown_minutes"), DEFAULT_COOLDOWN_MINUTES, 0, MAX_COOLDOWN_MINUTES),
        "schedule_mode": legacy["schedule_mode"],
        "delay_minutes": legacy["delay_minutes"],
        "run_time": legacy["run_time"],
        "schedule_timezone": legacy["schedule_timezone"],
        "actions": actions,
        "is_enabled": str(form.get("is_enabled") or "").lower() in {"1", "on", "true", "yes"},
        "user_id": user_id,
    }
    if existing is None:
        return await repo.create_check(values)
    await repo.update_check(int(existing["id"]), values)
    return int(existing["id"])


def script_values(check: Mapping[str, Any] | None, script: Mapping[str, Any] | None, *,
                  own: bool = False, action_key: str | None = None) -> list[dict[str, Any]]:
    """A script's fields with the check's saved values; secrets are never sent back.

    ``own`` reads the values of a script check's own script, else those of the
    action ``action_key`` (the first script action when not given)."""

    if not check or not script:
        return []
    if own:
        return rmm_action_steps.script_values({"entries_encrypted": check.get("check_entries_encrypted")}, script)
    step = (rmm_action_steps.find(check, action_key) if action_key
            else next((item for item in rmm_action_steps.steps(check) if item["type"] in SCRIPT_ACTIONS), None))
    return rmm_action_steps.script_values(step, script)


# --------------------------------------------------------------------------- #
# Recording results and acting on them
# --------------------------------------------------------------------------- #


def check_context(check: Mapping[str, Any], agent: Mapping[str, Any], result: str) -> dict[str, Any]:
    return {"check": {
        "name": str(check.get("name") or ""),
        "type": CHECK_TYPES.get(str(check.get("check_type")), str(check.get("check_type"))),
        "target": str(check.get("target") or ""),
        "result": result,
        "device": rmm_actions.device_label(agent),
    }}


async def _script_name(step: Mapping[str, Any]) -> str:
    if step.get("script_name"):
        return str(step["script_name"])
    names = await rmm_repo.script_names([step.get("script_id")]) if step.get("script_id") else {}
    return names.get(int(step.get("script_id") or 0)) or "the script"


async def _take_action(step: Mapping[str, Any], check: Mapping[str, Any], agent: Mapping[str, Any],
                       state: dict[str, Any], result: str, now: datetime,
                       scheduled: list[tuple[str, datetime]], *, escalating: bool = False) -> str:
    """Take one action; returns what it did, in words.

    A ticket that waits (``escalate_after_minutes``) is only noted as due;
    :func:`_escalate` raises it with ``escalating`` once it is due."""

    check_id, agent_id = int(check["id"]), int(agent["id"])
    device = rmm_actions.device_label(agent)
    kind = step["type"]
    if kind == "run_script":
        run_id, ran, attempted = await rmm_actions.run_script(
            script_id=step.get("script_id"),
            entries_encrypted=step.get("entries_encrypted"),
            inputs=step.get("inputs"),
            timeout_seconds=step.get("timeout_seconds"),
            agent=agent,
            run_source=RUN_SOURCE,
            extra_context=check_context(check, agent, result),
        )
        log_info("RMM check ran a script", check_id=check_id, agent_id=agent_id, run_id=run_id, attempted=attempted,
                 action_key=step["key"])
        return ran if ran.endswith(".") else ran + "."
    if kind == "install_choco":
        from app.services import rmm_software_updates
        try:
            ids = rmm_software_updates.package_ids([step.get("package_id")])
            version = step.get("package_version") or None
            run_id = await rmm_software_updates.queue_apps(dict(agent), ids, "install", None,
                                                           **({"version": version} if version else {}))
            label = f"{ids[0]} {version}" if version else ids[0]
            return f"Queued Chocolatey installation of {label} (run {run_id})."
        except RunRequestError as exc:
            return f"Could not install: {'; '.join(exc.errors.values())}."
    if kind == "schedule_script":
        run_at = rmm_action_steps.scheduled_time(step, now)
        scheduled.append((step["key"], run_at))
        log_info("RMM check scheduled a script", check_id=check_id, agent_id=agent_id, run_at=run_at.isoformat(),
                 action_key=step["key"])
        return f"Scheduled {await _script_name(step)} for {run_at.isoformat(timespec='minutes')} UTC."
    if kind == "create_ticket":
        reference = f"rmm-check:{check_id}:{agent_id}"
        body = (f"<p>Check <strong>{rmm_actions.escape(check['name'])}</strong> is failing on "
                f"{rmm_actions.escape(device)}.</p><p>{rmm_actions.escape(describe(check))}.</p>"
                f"<p><strong>Result:</strong> {rmm_actions.escape(result)}</p>")
        ticket = await rmm_actions.open_ticket(state.get("ticket_id"))
        if ticket:
            await rmm_actions.add_ticket_update(ticket, body=body, reference=reference)
            return f"Updated ticket {rmm_actions.ticket_label(ticket)}."
        wait = rmm_action_steps.escalate_minutes(step)
        if wait and not escalating:
            due = state.get("escalate_at") or now + timedelta(minutes=wait)
            state["escalate_at"] = due
            return f"Will raise a ticket at {due.isoformat(timespec='minutes')} UTC if it is still failing."
        created = await rmm_actions.raise_ticket(
            agent=agent, subject=f"{check['name']}: {device}", description=body, reference=reference)
        state["ticket_id"] = int(created["id"])
        return f"Raised ticket {rmm_actions.ticket_label(created)}."
    return ""


async def _act_on_failure(check: Mapping[str, Any], agent: Mapping[str, Any], state: dict[str, Any],
                          result: str, now: datetime, *, repeat: bool = False) -> list[tuple[str, datetime]]:
    """Take the check's actions in order. Returns the scripts to schedule (action
    key and when), which the caller stores once the device's state row exists.

    ``repeat`` (still failing once the cooldown has passed) only runs scripts
    and installs packages again. One action failing does not stop the next."""

    check_id = int(check["id"])
    done = [f"Failed on {rmm_actions.device_label(agent)}: {result}."]
    scheduled: list[tuple[str, datetime]] = []
    for step in rmm_action_steps.steps(check):
        if repeat and step["type"] not in rmm_action_steps.REPEATABLE_TYPES:
            continue
        try:
            done.append(await _take_action(step, check, agent, state, result, now, scheduled))
        except Exception as exc:  # noqa: BLE001 - the next action still runs
            log_error("RMM check action failed", check_id=check_id, agent_id=agent.get("id"),
                      action=step["type"], action_key=step["key"], error=str(exc))
            done.append(f"{rmm_action_steps.describe(step)} failed.")
        state["last_action_at"] = now
    await repo.record_failure(check_id, " ".join(text for text in done if text), agent=agent)
    return scheduled


async def _escalate(check: Mapping[str, Any], agent: Mapping[str, Any], state: dict[str, Any], result: str,
                    now: datetime) -> None:
    """Raise the ticket a check held back, now that it is still failing when due."""

    state["escalate_at"] = None
    step = next((item for item in rmm_action_steps.steps(check) if item["type"] == "create_ticket"), None)
    if step is None:
        return  # the ticket action was removed while it waited
    device = rmm_actions.device_label(agent)
    wait = rmm_action_steps.escalate_minutes(step)
    try:
        done = await _take_action(step, check, agent, state, result, now, [], escalating=True)
    except Exception as exc:  # noqa: BLE001 - the result is still stored
        log_error("RMM check could not raise its ticket", check_id=check.get("id"), agent_id=agent.get("id"),
                  error=str(exc))
        done = "Creating the ticket failed."
    state["last_action_at"] = now
    await repo.record_failure(int(check["id"]), f"Still failing on {device} after {wait} minutes: {result}. {done}",
                              agent=agent)


def _escalation_due(state: Mapping[str, Any], now: datetime) -> bool:
    due = state.get("escalate_at")
    return due is not None and now >= due


async def _on_recovery(check: Mapping[str, Any], agent: Mapping[str, Any], state: dict[str, Any], result: str) -> None:
    device = rmm_actions.device_label(agent)
    summary = f"Passing again on {device}."
    if state.get("escalate_at") is not None:
        state["escalate_at"] = None
        summary += " It recovered before its ticket was due, so no ticket was raised."
    dropped = await repo.clear_scheduled(int(check["id"]), int(agent["id"]))
    if dropped:
        summary += " Dropped the scheduled script." if dropped == 1 else f" Dropped the {dropped} scheduled scripts."
    ticket_step = next((step for step in rmm_action_steps.steps(check) if step["type"] == "create_ticket"), None)
    ticket = await rmm_actions.open_ticket(state.get("ticket_id")) if ticket_step else None
    if ticket:
        await rmm_actions.add_ticket_update(
            ticket,
            body=(f"<p>Check <strong>{rmm_actions.escape(check['name'])}</strong> is passing again on "
                  f"{rmm_actions.escape(device)}.</p><p><strong>Result:</strong> {rmm_actions.escape(result)}</p>"),
            reference=f"rmm-check:{int(check['id'])}:{int(agent['id'])}",
        )
        summary += f" Noted on ticket {rmm_actions.ticket_label(ticket)}."
        if ticket_step.get("auto_close_when_resolved"):
            from app.repositories import ticket_statuses as ticket_statuses_repo
            from app.repositories import tickets as tickets_repo
            from app.services import tickets as tickets_service

            status = "resolved" if await ticket_statuses_repo.status_exists("resolved") else "closed"
            if str(ticket.get("status") or "").casefold() != "resolved":
                await tickets_repo.set_ticket_status(int(ticket["id"]), status, closed_at=_utcnow())
                await tickets_service.broadcast_ticket_event(action="updated", ticket_id=int(ticket["id"]))
                await tickets_service.emit_ticket_updated_event(int(ticket["id"]), actor_type="system")
                await tickets_service.emit_ticket_closed_event(
                    int(ticket["id"]), before=ticket.get("status"), after=status, actor_type="system"
                )
                summary += f" Automatically moved ticket to {status.title()}."
            # A later failure should raise a fresh ticket rather than reuse a resolved one.
            state["ticket_id"] = None
    await repo.set_summary(int(check["id"]), summary, agent=agent)


def _action_waiting(check: Mapping[str, Any], state: Mapping[str, Any]) -> bool:
    """A failing check that has not acted since it started failing: its result
    did not match the results its actions are limited to until now, or a
    maintenance window held its actions (:mod:`app.services.rmm_maintenance`)."""

    if not rmm_action_steps.steps(check):
        return False
    last, since = state.get("last_action_at"), state.get("changed_at")
    return last is None or (since is not None and last < since)


async def _maintenance_hold(check: Mapping[str, Any], agent: Mapping[str, Any], now: datetime) -> str | None:
    """Why the check's actions are held right now, or ``None`` when they may run."""

    from app.services import rmm_maintenance

    try:
        found = await rmm_maintenance.agent_coverage(agent, check.get("id"), now)
    except Exception as exc:  # noqa: BLE001 - never lose an alert because the lookup failed
        log_error("RMM maintenance window lookup failed", check_id=check.get("id"), error=str(exc))
        return None
    return rmm_maintenance.held_message(found) if found else None


def _blank_state() -> dict[str, Any]:
    return {"status": "pending", "value_text": None, "problem_since": None, "checked_at": None, "changed_at": None,
            "last_action_at": None, "ticket_id": None, "run_id": None, "next_run_at": None, "scheduled_at": None,
            "escalate_at": None, "drives": None}


def _drive_states(results: Iterable[Mapping[str, Any]], before: Mapping[str, Any], now: datetime,
                  duration: timedelta) -> list[dict[str, Any]]:
    """Each drive's status, with how long its own problem has lasted.

    ``before`` is the check's state before this result. While it has no drives
    yet, they start from the check's own times."""

    known = {str(item.get("drive")): item for item in before.get("drives") or []}
    states = []
    for item in results:
        previous = before if before.get("drives") is None else known.get(item["drive"]) or {}
        since = (previous.get("problem_since") or now) if item["problem"] else None
        status = "passing" if since is None else "failing" if now - since >= duration else "warning"
        unchanged = previous.get("status") == status and previous.get("changed_at")
        states.append({"drive": item["drive"], "status": status, "value_text": (item["text"][:1].upper() + item["text"][1:])[:512],
                       "problem_since": since, "changed_at": previous["changed_at"] if unchanged else now})
    return states


async def record_result(check: Mapping[str, Any], agent: Mapping[str, Any], problem: bool, result: str, *,
                        now: datetime | None = None, state: dict[str, Any] | None = None,
                        duration_minutes: int | None = None,
                        drives: Iterable[Mapping[str, Any]] | None = None) -> dict[str, Any]:
    """Store one result for a device and act when the check starts (or keeps) failing.

    ``drives`` are the check's :func:`drive_results`, kept for display."""

    now = now or _utcnow()
    check_id, agent_id = int(check["id"]), int(agent["id"])
    if state is None:
        state = await repo.get_state(check_id, agent_id) or _blank_state()
    state = {**_blank_state(), **state}
    before = dict(state)
    previous = state["status"]
    state["checked_at"] = now
    state["value_text"] = result[:512]
    scheduled: list[tuple[str, datetime]] = []
    duration = timedelta(minutes=int(check.get("duration_minutes") or 0) if duration_minutes is None else duration_minutes)
    if drives is not None:
        state["drives"] = _drive_states(drives, before, now, duration)
    try:
        if problem:
            if state["problem_since"] is None:
                state["problem_since"] = now
            if now - state["problem_since"] >= duration:
                allowed = action_allowed(check, result)
                held = (await _maintenance_hold(check, agent, now)
                        if allowed and rmm_action_steps.steps(check) else None)
                if previous != "failing":
                    state["status"], state["changed_at"] = "failing", now
                    if held:
                        await repo.record_failure(
                            check_id, f"Failed on {rmm_actions.device_label(agent)}: {result}. {held}",
                            agent=agent)
                    elif allowed:
                        scheduled = await _act_on_failure(check, agent, state, result, now)
                    else:
                        await repo.record_failure(check_id, f"Failed on {rmm_actions.device_label(agent)}: {result}. "
                                                            f"No action: the result does not match.", agent=agent)
                elif not allowed:
                    pass  # waits for a result the action is limited to
                elif held:
                    pass  # acts once the maintenance window ends, if still failing
                elif _escalation_due(state, now):
                    await _escalate(check, agent, state, result, now)
                elif _action_waiting(check, state):
                    scheduled = await _act_on_failure(check, agent, state, result, now)
                elif (rmm_action_steps.has_type(check, *rmm_action_steps.REPEATABLE_TYPES)
                      and int(check.get("cooldown_minutes") or 0) > 0):
                    last = state.get("last_action_at")
                    if last is None or now - last >= timedelta(minutes=int(check["cooldown_minutes"])):
                        await _act_on_failure(check, agent, state, result, now, repeat=True)
            elif previous != "warning":
                state["status"], state["changed_at"] = "warning", now
        else:
            state["problem_since"] = None
            if previous != "passing":
                state["status"], state["changed_at"] = "passing", now
                if previous == "failing":
                    await _on_recovery(check, agent, state, result)
    except Exception as exc:  # noqa: BLE001 - a failed action must not lose the result
        log_error("RMM check action failed", check_id=check_id, agent_id=agent_id, error=str(exc))
    # Results that change nothing are only written now and then, so checks
    # judged every few seconds (agent offline) do not write every time.
    unchanged = all(state[key] == before.get(key) for key in state if key != "checked_at")
    last_written = before.get("checked_at")
    if unchanged and last_written is not None and now - last_written < UNCHANGED_WRITE_INTERVAL:
        state["checked_at"] = last_written
        return state
    await repo.save_state(check_id, agent_id, state)
    for action_key, run_at in scheduled:
        try:
            if await repo.schedule_step(check_id, agent_id, action_key, run_at):
                current = state.get("scheduled_at")
                state["scheduled_at"] = run_at if current is None else min(current, run_at)
        except Exception as exc:  # noqa: BLE001 - the result is already stored
            log_error("RMM check could not schedule its script", check_id=check_id, agent_id=agent_id,
                      action_key=action_key, error=str(exc))
    return state


# --------------------------------------------------------------------------- #
# What the agent measures
# --------------------------------------------------------------------------- #


def agent_config_for(checks: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    kinds = {check["check_type"] for check in checks}
    pings: list[str] = []
    files: list[str] = []
    processes: dict[str, str] = {}
    programs: dict[str, str] = {}
    services: dict[str, dict[str, str]] = {}
    snmp: dict[tuple[Any, ...], dict[str, Any]] = {}
    walks: dict[tuple[Any, ...], dict[str, Any]] = {}
    certificates: dict[tuple[str, str], dict[str, str]] = {}
    oid_count = 0
    for check in checks:
        if check["check_type"] == "certificate":
            source = str((check.get("settings") or {}).get("source") or "endpoint")
            key = (source, str(check.get("target") or ""))
            if key not in certificates and len(certificates) < MAX_CERTIFICATES:
                certificates[key] = {"source": key[0], "target": key[1]}
            continue
        if check["check_type"] == "snmp" and oid_count < MAX_SNMP:
            polled = _snmp_target(check)
            if polled is not None:
                # One request per device and credentials, asking for every OID.
                key = tuple(sorted((name, str(value)) for name, value in polled.items() if name != "oids"))
                current = snmp.setdefault(key, {**polled, "oids": []})
                if polled["oids"][0] not in current["oids"]:
                    current["oids"].append(polled["oids"][0])
                    oid_count += 1
            continue
        if check["check_type"] == "synology":
            connection = _snmp_connection(check)
            key = tuple(sorted((name, str(value)) for name, value in connection.items()))
            if key in walks or len(walks) < MAX_SNMP_WALKS:
                current = walks.setdefault(key, {**connection, "checks": [], "roots": []})
                current["checks"].append(int(check["id"]))
                current["roots"] += [root for root in rmm_synology.roots(str((check.get("settings") or {}).get("condition")))
                                     if root not in current["roots"]]
            continue
        if check["check_type"] == "ping" and check["target"] not in pings and len(pings) < MAX_PINGS:
            pings.append(check["target"])
        elif check["check_type"] == "file" and check["target"] not in files and len(files) < MAX_FILES:
            files.append(check["target"])
        elif check["check_type"] == "process" and len(processes) < MAX_PROCESSES:
            processes.setdefault(check["target"].casefold(), check["target"])
        elif check["check_type"] == "program" and len(programs) < MAX_PROGRAMS:
            programs.setdefault(check["target"].casefold(), check["target"])
        elif check["check_type"] == "service" and len(services) < MAX_SERVICES:
            settings = check.get("settings") or {}
            current = services.get(check["target"].casefold())
            fix = settings.get("fix") or "none"
            # Two checks for one service: the one that does something wins.
            if current is None or (current["fix"] == "none" and fix != "none"):
                services[check["target"].casefold()] = {
                    "name": check["target"], "expected": settings.get("expected") or "running", "fix": fix,
                }
    return {
        "enabled": bool(kinds & set(AGENT_TYPES)),
        "interval_seconds": REPORT_INTERVAL_SECONDS,
        "config_seconds": CONFIG_REFRESH_SECONDS,
        "cpu": "cpu" in kinds,
        "memory": "memory" in kinds,
        "disks": "disk" in kinds,
        "network": "network" in kinds,
        "pings": pings,
        "services": list(services.values()),
        "files": files,
        "processes": list(processes.values()),
        "programs": list(programs.values()),
        "proxmox": "proxmox" in kinds,
        "snmp": list(snmp.values()),
        # Older agents ignore this, which leaves the checks waiting for measurements.
        "snmp_walks": list(walks.values()),
        "disk_health": "disk_health" in kinds,
        "certificates": list(certificates.values()),
    }


async def agent_config(agent: Mapping[str, Any]) -> dict[str, Any]:
    """What the device's RMM agent measures and reports."""

    return agent_config_for(await checks_for_agent(agent))


def _disk_name(value: Any) -> str:
    return normalise_drive(value).casefold()


def _format_gb(value: float) -> str:
    return f"{_round(value / GB)} GB"


def _format_size(value: float) -> str:
    for unit, size in (("GB", GB), ("MB", 1024 ** 2), ("KB", 1024)):
        if value >= size:
            return f"{_round(value / size)} {unit}"
    return f"{int(value)} byte{'s' if int(value) != 1 else ''}"


def _file_result(item: Mapping[str, Any]) -> str:
    if not item.get("exists"):
        return "Not found"
    found = str(item.get("found") or "")
    text = f"Found {found[:255]}" if found else "Found"
    details = []
    if item.get("kind") == "folder":
        details.append("folder")
    elif _number(item.get("size_bytes")) is not None:
        details.append(_format_size(float(item["size_bytes"])))
    if item.get("modified_utc"):
        details.append(f"modified {str(item['modified_utc'])[:20].replace('T', ' ').rstrip('Z')} UTC")
    return text + (f" ({', '.join(details)})" if details else "")


def _disk_health_result(target: str, settings: Mapping[str, Any],
                        disks: list[Mapping[str, Any]] | None) -> tuple[bool, str] | None:
    """Disk health: SMART failure, wear, temperature and bad sectors on each disk."""

    if disks is None:
        return None
    if target:
        wanted = target.casefold()
        disks = [disk for disk in disks if any(wanted in str(disk.get(field) or "").casefold()
                                               for field in ("name", "model", "serial"))]
        if not disks:
            return True, f"{target} was not found on the device"
    if not disks:
        return None
    readable = [disk for disk in disks if not disk.get("error") or disk.get("healthy") is not None]
    if not readable:
        return True, f"Unknown: {str(disks[0].get('error'))[:200]}"
    wear_limit = float(settings.get("wear_percent") or DEFAULT_DISK_WEAR)
    max_temperature = _number(settings.get("max_temperature_c"))
    problems: list[str] = []
    for disk in readable:
        label = str(disk.get("model") or disk.get("name") or "Disk")[:80]
        found: list[str] = []
        if disk.get("healthy") is False:
            found.append(str(disk.get("status") or "SMART predicts failure")[:120])
        wear = _number(disk.get("wear_percent"))
        if wear is not None and wear >= wear_limit:
            found.append(f"{_round(wear)}% wear")
        temperature = _number(disk.get("temperature_c"))
        if max_temperature and temperature is not None and temperature > max_temperature:
            found.append(f"{_round(temperature)} °C")
        if settings.get("bad_sectors"):
            reallocated = int(_number(disk.get("reallocated_sectors")) or 0)
            pending = int(_number(disk.get("pending_sectors")) or 0)
            if reallocated or pending:
                found.append(f"{reallocated} reallocated and {pending} pending sectors")
        if found:
            problems.append(f"{label}: {', '.join(found)}")
    if problems:
        return True, "; ".join(problems)
    wears = [value for value in (_number(disk.get("wear_percent")) for disk in readable) if value is not None]
    text = f"{len(readable)} disk{'s' if len(readable) != 1 else ''} healthy"
    if wears:
        text += f", highest wear {_round(max(wears))}%"
    return False, text


def _parse_utc(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def _common_name(subject: str) -> str:
    match = re.search(r"CN=([^,]+)", subject)
    return (match.group(1) if match else subject or "Certificate").strip()[:120]


def _certificate_result(check: Mapping[str, Any], reports: list[Mapping[str, Any]] | None,
                        now: datetime | None = None) -> tuple[bool, str] | None:
    """Certificate expiry: the soonest-expiring certificate found at the check's target."""

    settings = check.get("settings") or {}
    source = str(settings.get("source") or "endpoint")
    target = str(check.get("target") or "")
    item = next((entry for entry in reports or []
                 if entry.get("source") == source and str(entry.get("target") or "") == target), None)
    if item is None:
        return None
    if item.get("error"):
        return True, f"Could not check it: {str(item['error'])[:200]}"
    found = [(expiry, cert) for cert in item.get("certificates") or []
             if (expiry := _parse_utc(cert.get("not_after_utc"))) is not None]
    if not found:
        return True, "No matching certificate found"
    now = now or _utcnow()
    warn_days = int(settings.get("warn_days") or DEFAULT_CERTIFICATE_DAYS)
    found.sort(key=lambda pair: pair[0])
    expiry, cert = found[0]
    days = math.floor((expiry - now).total_seconds() / 86400)
    name = _common_name(str(cert.get("subject") or ""))
    when = expiry.strftime("%Y-%m-%d")
    if days < 0:
        text = f"{name} expired {-days} day{'s' if days != -1 else ''} ago ({when})"
    else:
        text = f"{name} expires in {days} day{'s' if days != 1 else ''} ({when})"
    expiring = sum(1 for item_expiry, _ in found if (item_expiry - now).total_seconds() < warn_days * 86400)
    if len(found) > 1:
        text = f"Soonest: {text}" + (f"; {expiring} of {len(found)} expire within {warn_days} days" if expiring > 1 else "")
    return days < warn_days, text


def _drives_checked(target: str, items: Iterable[Mapping[str, Any]], field: str) -> list[Mapping[str, Any]]:
    """The reported drives a disk space check watches: its own, or every one."""

    if target in ("", "*"):
        return list(items)
    return [item for item in items if _disk_name(item.get(field)) == target.casefold()]


def drive_results(check: Mapping[str, Any], report: Mapping[str, Any]) -> list[dict[str, Any]] | None:
    """Each drive's own result for a disk space check, or each volume's for a
    Synology NAS's; None for other checks.

    ``value`` orders the drives, lowest first: free space, or days until full."""

    if check["check_type"] == "synology" and (check.get("settings") or {}).get("condition") == "space":
        item = _synology_item(check, report)
        return rmm_synology.volume_results(check["settings"], item) if item else []
    if check["check_type"] != "disk":
        return None
    settings = check.get("settings") or {}
    target = check.get("target") or ""
    found: list[tuple[str, bool, float, str]] = []
    if settings.get("metric") == "days_left":
        today = _utcnow().date()
        limit = float(settings.get("threshold") or DEFAULT_DAYS_LEFT)
        for item in _drives_checked(target, report.get("disk_forecasts") or [], "drive"):
            days = rmm_disk_trend.days_left(item, today)
            drive = str(item.get("drive") or "")
            found.append((drive, days is not None and days <= limit, math.inf if days is None else days,
                          rmm_disk_trend.describe(item, today).removeprefix(f"{drive} ")))
    else:
        percent = (settings.get("metric") or "free_percent") == "free_percent"
        limit = float(settings.get("threshold") or 0)
        for disk in _drives_checked(target, report.get("disks") or [], "name"):
            free, total = float(disk.get("free_bytes") or 0), float(disk.get("total_bytes") or 0)
            if total <= 0:
                continue
            value = 100 * free / total if percent else free / GB
            problem = value < limit if (settings.get("operator") or "below") == "below" else value > limit
            found.append((normalise_drive(disk.get("name")), problem, value,
                          f"{_format_gb(free)} free ({_round(100 * free / total)}%)"))
    return [{"drive": drive, "problem": problem, "value": value, "text": text} for drive, problem, value, text in found]


def _disk_result(target: str, settings: Mapping[str, Any], report: Mapping[str, Any],
                 drives: list[dict[str, Any]]) -> tuple[bool, str] | None:
    """A disk space check's one result for the device, from its drives."""

    forecast = settings.get("metric") == "days_left"
    if not drives:
        # A forecast waits for readings; a named drive that is not reported is a problem.
        if forecast or target in ("", "*") or report.get("disks") is None:
            return None
        return True, f"{target} was not found on the device"
    labels = [f"{item['drive']} {item['text']}" for item in drives]
    order = sorted(range(len(drives)), key=lambda index: drives[index]["value"])
    bad = [index for index in (order if forecast else range(len(drives))) if drives[index]["problem"]]
    if bad:
        return True, "; ".join(labels[index] for index in bad)
    if len(drives) == 1:
        return False, labels[0]
    if forecast and drives[order[0]]["value"] == math.inf:
        return False, f"No drive is filling up within {rmm_disk_trend.HORIZON_DAYS} days"
    return False, f"{'Soonest' if forecast else 'Lowest'}: {labels[order[0]]}"


def evaluate(check: Mapping[str, Any], report: Mapping[str, Any]) -> tuple[bool, str] | None:
    """Whether a report shows a problem for the check, and the result in words.

    None when the report has nothing for it."""

    kind = check["check_type"]
    settings = check.get("settings") or {}
    target = check.get("target") or ""

    def compare(value: float, operator: str, limit: float) -> bool:
        return value < limit if operator == "below" else value > limit

    if kind == "disk":
        return _disk_result(target, settings, report, drive_results(check, report) or [])
    if kind == "snmp":
        return _snmp_result(check, report)
    if kind == "synology":
        return rmm_synology.evaluate(target, settings, _synology_item(check, report))
    if kind == "disk_health":
        return _disk_health_result(target, settings, report.get("disk_health"))
    if kind == "certificate":
        return _certificate_result(check, report.get("certificates"))
    if kind == "ping":
        ping = next((item for item in report.get("pings") or []
                     if str(item.get("target") or "").casefold() == target.casefold()), None)
        if not ping or not int(ping.get("sent") or 0):
            return None
        sent, received = int(ping["sent"]), int(ping.get("received") or 0)
        loss = 100 * (sent - min(received, sent)) / sent
        average = _number(ping.get("avg_ms"))
        text = f"{received}/{sent} replies" + (f", {_round(average)} ms" if received and average is not None else "")
        if ping.get("error") and not received:
            text += f" ({str(ping['error'])[:200]})"
        latency = settings.get("max_latency_ms")
        slow = bool(latency and received and average is not None and average > float(latency))
        return loss >= float(settings.get("max_loss_percent") or 100) or slow, text
    if kind == "cpu":
        value = _number(report.get("cpu_percent"))
        if value is None:
            return None
        return value > float(settings.get("threshold") or 100), f"{_round(value)}% CPU"
    if kind == "memory":
        memory = report.get("memory") or {}
        total, available = _number(memory.get("total_bytes")), _number(memory.get("available_bytes"))
        if not total or available is None:
            return None
        percent = 100 * available / total
        value = percent if settings.get("metric") == "free_percent" else available / GB
        return value < float(settings.get("threshold") or 0), f"{_format_gb(available)} free ({_round(percent)}%)"
    if kind == "service":
        service = next((item for item in report.get("services") or []
                        if str(item.get("name") or "").casefold() == target.casefold()), None)
        if not service:
            return None
        status = str(service.get("status") or "unknown").lower()
        expected = settings.get("expected") or "running"
        text = "Not installed" if status == "missing" else f"{status.replace('_', ' ').capitalize()}"
        if service.get("action"):
            text += f"; the agent {str(service['action'])[:200]}"
        if service.get("error"):
            text += f" ({str(service['error'])[:200]})"
        if expected == "exists":
            return status == "missing" or status in _SERVICE_UNKNOWN, text
        if expected == "missing":
            return status != "missing", text
        # A service the agent had to fix still counts as a problem this time.
        return bool(service.get("action")) or status != expected, text
    if kind == "file":
        item = next((item for item in report.get("files") or [] if str(item.get("path") or "") == target), None)
        if not item:
            return None
        if item.get("error"):
            return True, f"Could not check it: {str(item['error'])[:200]}"
        wanted = (settings.get("expected") or "exists") == "exists"
        return bool(item.get("exists")) != wanted, _file_result(item)
    if kind == "process":
        item = next((item for item in report.get("processes") or []
                     if str(item.get("name") or "").casefold() == target.casefold()), None)
        if not item:
            return None
        if item.get("error"):
            return True, f"Could not list processes: {str(item['error'])[:200]}"
        count = max(0, int(item.get("count") or 0))
        text = "Not running" if not count else f"Running ({count} process{'es' if count != 1 else ''})"
        wanted = (settings.get("expected") or "running") == "running"
        return (count > 0) != wanted, text
    if kind == "program":
        item = next((item for item in report.get("programs") or []
                     if str(item.get("name") or "").casefold() == target.casefold()), None)
        if item is None:
            return None
        if item.get("error"):
            return True, f"Unknown: {str(item['error'])[:200]}"
        installed = bool(item.get("installed"))
        wanted = settings.get("expected", "installed") == "installed"
        versions = item.get("versions") or []
        text = "Installed" + (f" ({', '.join(versions)})" if versions else "") if installed else "Not installed"
        if installed != wanted:
            return True, text
        operator = settings.get("version_operator", "none")
        if not installed or operator == "none":
            return False, text
        from app.services.chocolatey_catalog import version_key
        required = version_key(str(settings.get("version") or ""))
        found = [version_key(str(version)) for version in versions]
        if required is None or not found or any(version is None for version in found):
            return True, f"Unknown: could not compare installed version ({', '.join(versions) or 'not reported'})"
        matches = {"eq": lambda v: v == required, "ne": lambda v: v != required,
                   "lt": lambda v: v < required, "le": lambda v: v <= required,
                   "gt": lambda v: v > required, "ge": lambda v: v >= required}
        # Every installed instance must satisfy the requirement.
        bad = operator not in matches or not all(matches[operator](version) for version in found)
        return bad, f"Version mismatch: {text}" if bad else text
    if kind == "proxmox":
        return rmm_proxmox.evaluate(str(settings.get("condition") or ""), target, settings, report.get("proxmox"))
    if kind == "network":
        interfaces = report.get("network")
        if interfaces is None:
            return None
        if target:
            interfaces = [item for item in interfaces if str(item.get("name") or "").casefold() == target.casefold()]
            if not interfaces:
                return True, f"{target} was not found on the device"
        received = sum(float(item.get("rx_bps") or 0) for item in interfaces) * 8 / 1_000_000
        sent = sum(float(item.get("tx_bps") or 0) for item in interfaces) * 8 / 1_000_000
        direction = settings.get("direction") or "total"
        value = received if direction == "in" else sent if direction == "out" else received + sent
        text = f"{_round(received)} Mbps received, {_round(sent)} Mbps sent"
        return compare(value, settings.get("operator") or "above", float(settings.get("threshold_mbps") or 0)), text
    return None


def samples_from(agent: Mapping[str, Any], report: Mapping[str, Any], kinds: set[str],
                 now: datetime) -> list[dict[str, Any]]:
    """The values in a report worth keeping for the device's charts."""

    rows: list[tuple[str, str, float]] = []
    if "cpu" in kinds and _number(report.get("cpu_percent")) is not None:
        rows.append(("cpu_percent", "", float(report["cpu_percent"])))
    memory = report.get("memory") or {}
    if "memory" in kinds and _number(memory.get("total_bytes")) and _number(memory.get("available_bytes")) is not None:
        total, available = float(memory["total_bytes"]), float(memory["available_bytes"])
        rows += [("memory_used_percent", "", 100 * (total - available) / total), ("memory_free_bytes", "", available)]
    if "disk" in kinds:
        for disk in report.get("disks") or []:
            total = _number(disk.get("total_bytes"))
            free = _number(disk.get("free_bytes"))
            if total and free is not None:
                name = normalise_drive(disk.get("name"))[:255]
                rows += [("disk_free_percent", name, 100 * free / total), ("disk_free_bytes", name, free)]
    if "network" in kinds:
        for item in report.get("network") or []:
            name = str(item.get("name") or "")[:255]
            rows += [("net_in_bps", name, float(_number(item.get("rx_bps")) or 0) * 8),
                     ("net_out_bps", name, float(_number(item.get("tx_bps")) or 0) * 8)]
    if "ping" in kinds:
        for ping in report.get("pings") or []:
            sent = int(ping.get("sent") or 0)
            if not sent:
                continue
            target = str(ping.get("target") or "")[:255]
            received = min(int(ping.get("received") or 0), sent)
            rows.append(("ping_loss_percent", target, 100 * (sent - received) / sent))
            if received and _number(ping.get("avg_ms")) is not None:
                rows.append(("ping_ms", target, float(ping["avg_ms"])))
    sampled_at = _sample_time(now)
    return [{
        "company_id": agent.get("company_id"), "asset_id": agent.get("asset_id"), "agent_id": int(agent["id"]),
        "metric": metric, "instance": instance, "value": round(value, 3), "sampled_at": sampled_at,
    } for metric, instance, value in rows if math.isfinite(value)]


async def ingest_report(agent: Mapping[str, Any], report: Mapping[str, Any]) -> dict[str, int]:
    """Check an agent's report against its checks and keep its stats."""

    now = _utcnow()
    checks = await checks_for_agent(agent, with_secrets=True)
    states = await repo.list_states_for_agent(int(agent["id"]))
    results = {"checked": 0, "failing": 0, "stored": 0}
    if any(check["check_type"] == "disk" and (check.get("settings") or {}).get("metric") == "days_left"
           for check in checks):
        report = {**report, "disk_forecasts": await disk_forecasts_repo.list_for_agent(int(agent["id"]))}
    for check in checks:
        if check["check_type"] not in AGENT_TYPES:
            continue
        outcome = evaluate(check, report)
        if outcome is None:
            continue
        state = await record_result(check, agent, outcome[0], outcome[1], now=now,
                                    state=states.get(int(check["id"])) or _blank_state(),
                                    drives=drive_results(check, report))
        results["checked"] += 1
        results["failing"] += 1 if state["status"] == "failing" else 0
    kinds = {check["check_type"] for check in checks} & set(STATS_TYPES)
    if kinds and await stats_db.ensure_connected():
        try:
            results["stored"] = await stats_repo.insert_samples(samples_from(agent, report, kinds, now))
        except Exception as exc:  # noqa: BLE001 - checks still count without history
            log_error("Could not store RMM device stats", agent_id=agent.get("id"), error=str(exc))
    return results


# --------------------------------------------------------------------------- #
# Checks run by the server: agent offline and scripts
# --------------------------------------------------------------------------- #


def _ago(delta: timedelta) -> str:
    minutes = int(delta.total_seconds() // 60)
    if minutes < 120:
        return f"{minutes} minute{'s' if minutes != 1 else ''}"
    hours = minutes // 60
    if hours < 48:
        return f"{hours} hours"
    return f"{hours // 24} days"


def _offline_result(check: Mapping[str, Any], agent: Mapping[str, Any], now: datetime) -> tuple[bool, str]:
    last_seen = agent.get("last_seen_utc")
    if last_seen is None:
        return True, "Has never checked in"
    away = now - last_seen
    problem = away >= timedelta(minutes=int(check.get("duration_minutes") or 30))
    return problem, f"Last checked in {_ago(away)} ago" if away >= timedelta(minutes=1) else "Checked in just now"


async def evaluate_offline(now: datetime | None = None) -> int:
    """Check every agent's last check-in against its offline checks. Returns how many results were recorded."""

    now = now or _utcnow()
    checks = await repo.list_checks_of_types(["offline"], with_secrets=True)
    if not checks:
        return 0
    recorded = 0
    agents = await repo.list_active_agents()
    selected = await targeted_checks_for_agents(checks, agents)
    states_by_agent = await repo.list_states_for_agents(
        agent_id for agent_id, applicable in selected.items() if applicable
    )
    for agent in agents:
        applicable = selected[int(agent["id"])]
        if not applicable:
            continue
        states = states_by_agent[int(agent["id"])]
        for check in applicable:
            problem, result = _offline_result(check, agent, now)
            await record_result(check, agent, problem, result, now=now,
                                state=states.get(int(check["id"])) or _blank_state(),
                                duration_minutes=0)
            recorded += 1
    return recorded


_RUN_WAITING = ("queued", "dispatched", "running")


def script_outcome(check: Mapping[str, Any], run: Mapping[str, Any]) -> tuple[bool, str]:
    settings = check.get("settings") or {}
    expect = settings.get("expect") or "exit_code"
    wanted = str(settings.get("value") if settings.get("value") not in (None, "") else "0")
    output = str(run.get("stdout") or "").strip()
    first_line = output.splitlines()[0][:200] if output else ""
    status = str(run.get("status") or "")
    if status in ("timed_out", "expired", "cancelled", "aborted") or (run.get("exit_code") is None and status != "completed"):
        reason = {"timed_out": "timed out", "expired": "did not reach the device in time",
                  "cancelled": "was cancelled", "aborted": "was aborted"}.get(status, "did not finish")
        return True, f"The script {reason}" + (f": {run['error_message']}"[:300] if run.get("error_message") else "")
    code = run.get("exit_code")
    text = f"Exit code {code}" + (f": {first_line}" if first_line else "")
    if expect == "exit_code":
        try:
            return int(code) != int(wanted), text
        except (TypeError, ValueError):
            return True, text
    if expect == "output_equals":
        return output != wanted, text
    found = wanted.casefold() in output.casefold()
    return (not found if expect == "output_contains" else found), text


async def run_due_script_checks(now: datetime | None = None) -> int:
    """Queue script checks that are due on each device. Returns how many runs were queued."""

    now = now or _utcnow()
    checks = await repo.list_checks_of_types(["script"], with_secrets=True)
    if not checks:
        return 0
    queued = 0
    agents = await repo.list_active_agents()
    selected = await targeted_checks_for_agents(checks, agents)
    states_by_agent = await repo.list_states_for_agents(
        agent_id for agent_id, applicable in selected.items() if applicable
    )
    for agent in agents:
        applicable = selected[int(agent["id"])]
        if not applicable:
            continue
        states = states_by_agent[int(agent["id"])]
        full_agent = None
        for check in applicable:
            state = {**_blank_state(), **(states.get(int(check["id"])) or {})}
            if state["next_run_at"] is not None and state["next_run_at"] > now:
                continue
            try:
                full_agent = full_agent or await rmm_repo.get_agent(int(agent["id"]))
                if await _queue_script_check(check, full_agent or agent, state, now):
                    queued += 1
            except Exception as exc:  # noqa: BLE001 - one device must not stop the others
                log_error("RMM script check failed", check_id=check["id"], agent_id=agent["id"], error=str(exc))
    return queued


async def _queue_script_check(check: Mapping[str, Any], agent: Mapping[str, Any], state: dict[str, Any],
                              now: datetime) -> bool:
    """Queue a script check's script on the device and start its interval again from ``now``.

    Nothing is queued while the last run is still waiting on the device.
    Returns whether a run was queued."""

    if state["run_id"]:
        run = await rmm_repo.get_run(int(state["run_id"]))
        if run and run.get("status") in _RUN_WAITING:
            return False  # still waiting for the last run
        if run:  # finished without reporting here (expired or cancelled)
            state["run_id"] = None
            state.update(await record_result(check, agent, *script_outcome(check, run), now=now, state=state))
    interval = timedelta(minutes=int((check.get("settings") or {}).get("interval_minutes")
                                     or DEFAULT_SCRIPT_INTERVAL))
    state["next_run_at"] = now + interval
    run_id, summary, _attempted = await rmm_actions.run_script(
        script_id=check.get("check_script_id"),
        entries_encrypted=check.get("check_entries_encrypted"),
        inputs=check.get("check_inputs"),
        timeout_seconds=check.get("timeout_seconds"),
        agent=agent,
        run_source=RUN_SOURCE,
        extra_context=check_context(check, agent, ""),
    )
    state["run_id"] = run_id
    if run_id is None:
        await repo.set_summary(int(check["id"]), summary, agent=agent)
    await repo.save_state(int(check["id"]), int(agent["id"]), state)
    return run_id is not None


async def run_finished(run_id: int) -> int:
    """Judge a script check's run once the agent reports it. Returns how many checks it answered."""

    states = await repo.list_states_for_run(run_id)
    if not states:
        return 0
    run = await rmm_repo.get_run(run_id)
    if not run:
        return 0
    agents = {}
    for agent_id in {int(state["agent_id"]) for state in states}:
        agent = await rmm_repo.get_agent(agent_id)
        if agent:
            agents[agent_id] = agent
    candidates = await repo.list_checks_of_types(["script"], with_secrets=True)
    existing_check_ids = {int(check["id"]) for check in candidates}
    selected = await targeted_checks_for_agents(candidates, agents.values())
    applicable = {agent_id: {int(check["id"]): check for check in checks}
                  for agent_id, checks in selected.items()}
    answered = 0
    for state in states:
        check_id, agent_id = int(state["check_id"]), int(state["agent_id"])
        check = applicable.get(agent_id, {}).get(check_id)
        agent = agents.get(agent_id)
        if not agent or check_id not in existing_check_ids:
            continue  # removed or changed since the run was queued
        state["run_id"] = None
        if not check:
            # A run queued under earlier inventory cannot trigger actions
            # after the device leaves the check's target or is overridden.
            await repo.save_state(check_id, agent_id, state)
            continue
        await record_result(check, agent, *script_outcome(check, run), state=state)
        answered += 1
    return answered


async def run_due_scheduled_checks(now: datetime | None = None) -> int:
    """Run the scripts check actions scheduled for now or earlier. Returns how many were queued."""

    now = now or _utcnow()
    pending_checks = await repo.due_scheduled(now)
    if not pending_checks:
        return 0
    agents = {}
    for agent_id in {int(pending["agent_id"]) for pending in pending_checks}:
        try:
            agent = await rmm_repo.get_agent(agent_id)
            if agent:
                agents[agent_id] = agent
        except Exception as exc:  # noqa: BLE001 - one device must not stop the others
            log_error("RMM check scheduled device lookup failed", agent_id=agent_id, error=str(exc))
    candidates = await repo.list_checks_of_types(CHECK_TYPES, with_secrets=True)
    selected = await targeted_checks_for_agents(candidates, agents.values())
    applicable = {agent_id: {int(check["id"]): check for check in checks}
                  for agent_id, checks in selected.items()}
    queued = 0
    for pending in pending_checks:
        check_id, agent_id = int(pending["check_id"]), int(pending["agent_id"])
        action_key = pending.get("action_key")
        if not await repo.claim_scheduled(check_id, agent_id, now, action_key):
            continue  # another instance took it
        try:
            check = applicable.get(agent_id, {}).get(check_id)
            agent = agents.get(agent_id)
            # A run scheduled by an earlier release belongs to the first scheduled script.
            step = (rmm_action_steps.find(check, action_key) if action_key is not None
                    else rmm_action_steps.first_scheduled(check))
            if (not check or not check.get("is_enabled") or not step or step["type"] != "schedule_script" or not agent
                    or pending.get("status") != "failing"):
                continue  # no longer applicable, changed, passing again or removed
            run_id, summary, attempted = await rmm_actions.run_script(
                script_id=step.get("script_id"),
                entries_encrypted=step.get("entries_encrypted"),
                inputs=step.get("inputs"),
                timeout_seconds=step.get("timeout_seconds"),
                agent=agent,
                run_source=RUN_SOURCE,
                extra_context=check_context(check, agent, str(pending.get("value_text") or "")),
            )
            if run_id is not None:
                queued += 1
                summary += " as scheduled."
            await repo.set_summary(check_id, summary, agent=agent)
            log_info("RMM check ran its scheduled script", check_id=check_id, agent_id=agent_id, run_id=run_id,
                     attempted=attempted, action_key=step["key"])
        except Exception as exc:  # noqa: BLE001 - one failure must not stop the others
            log_error("RMM check scheduled run failed", check_id=check_id, agent_id=agent_id, error=str(exc))
    return queued


async def check_now(check: Mapping[str, Any], *, company_id: int, asset_id: int | None = None,
                    requested_by_user_id: int | None = None, now: datetime | None = None) -> dict[str, int]:
    """Run ``check`` straight away on the company's devices it applies to (or one device),
    rather than waiting for its interval.

    A script check queues its script now and starts its interval again; an
    agent offline check is judged now; the agent measures every other type,
    so each device is sent a task to measure and report its checks now.
    The check's duration and actions apply to the result as usual.
    Returns how many ``devices`` it applies to, how many tasks were ``queued``
    and how many results were ``recorded``."""

    now = now or _utcnow()
    kind = str(check.get("check_type") or "")
    agents = [agent for agent in await repo.list_active_agents()
              if agent.get("company_id") is not None and int(agent["company_id"]) == int(company_id)
              and (asset_id is None or (agent.get("asset_id") is not None and int(agent["asset_id"]) == int(asset_id)))]
    outcome = {"devices": 0, "queued": 0, "recorded": 0}
    if not agents or not check.get("is_enabled") or kind not in CHECK_TYPES:
        return outcome
    candidates = await repo.list_checks_of_types([kind], with_secrets=True)
    selected = await targeted_checks_for_agents(candidates, agents)
    check_id = int(check["id"])
    targets = []
    for agent in agents:
        current = next((item for item in selected[int(agent["id"])] if int(item["id"]) == check_id), None)
        if current is not None:
            targets.append((agent, current))
    outcome["devices"] = len(targets)
    if not targets:
        return outcome
    states_by_agent = await repo.list_states_for_agents(int(agent["id"]) for agent, _current in targets)
    for agent, current in targets:
        state = {**_blank_state(), **(states_by_agent[int(agent["id"])].get(check_id) or {})}
        try:
            if kind == "offline":
                await record_result(current, agent, *_offline_result(current, agent, now), now=now, state=state,
                                    duration_minutes=0)
                outcome["recorded"] += 1
                continue
            full_agent = await rmm_repo.get_agent(int(agent["id"]))
            if not full_agent:
                continue
            if kind == "script":
                queued = await _queue_script_check(current, full_agent, state, now)
            else:
                await rmm_commands.queue_checks_now(full_agent, requested_by_user_id)
                queued = True
            outcome["queued"] += int(queued)
        except Exception as exc:  # noqa: BLE001 - one device must not stop the others
            log_error("RMM check now failed", check_id=check_id, agent_id=agent["id"], error=str(exc))
    return outcome


async def tick() -> None:
    """Server-side checks; called by the RMM automation loop on one instance at a time."""

    await evaluate_offline()
    await run_due_script_checks()
    await run_due_scheduled_checks()


async def prune_stats() -> int:
    """Delete device stats older than ``STATS_RETENTION_DAYS`` (0 keeps them all)."""

    days = get_settings().stats_retention_days
    if days <= 0 or not await stats_db.ensure_connected():
        return 0
    removed = await stats_repo.prune_samples(_utcnow() - timedelta(days=days))
    if removed:
        logger.info("Pruned {count} RMM device stats samples older than {days} days", count=removed, days=days)
    return removed
