"""Scoped, inventory-targeted Windows, Chocolatey and Microsoft Store patching through built-in RMM jobs."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping

from loguru import logger
from app.repositories import rmm as rmm_repo, rmm_automation as automation_repo, rmm_patching as repo
from app.security.encryption import encrypt_secret
from app.services import rmm_automation as automation, rmm_device_targeting as targeting, rmm_patch_scripts, rmm_scripts, rmm_targeting
from app.repositories import rmm_targeting as targeting_repo
from app.services.rmm_scripts import RunRequestError
from app.services import chocolatey_sources
from app.services.rmm_inventory import PACKAGE_FAMILY

POLICY_KINDS = {"windows": "Windows Update", "chocolatey": "Chocolatey", "store": "Microsoft Store"}

# How a policy's installed application name is compared with device inventory.
DISPLAY_NAME_MATCHES = {"is": "Is exactly", "starts_with": "Starts with", "contains": "Contains"}
PACKAGE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")
# A Chocolatey package version a technician pinned, such as 13.1.4413.46.
VERSION = re.compile(r"^[0-9][0-9A-Za-z.+-]{0,63}$")
UPDATE_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
QUALITY_CATEGORIES = ("Security Updates", "Critical Updates", "Update Rollups", "Updates", "Definition Updates")
# Driver updates are opt-in: a policy installs them only when "Drivers" is selected.
CATEGORIES = {*QUALITY_CATEGORIES, "Drivers"}
DEFAULTS = {"name": "", "scope": "company", "kind": "windows", "package_id": "", "display_name": "",
            "display_name_match": "is",
            "cron": "0 2 * * 0", "timezone": "", "target_mode": "all", "target_rules": None,
            "is_enabled": True, "categories": ["Security Updates", "Critical Updates"], "deferral_days": 0,
            "reboot_mode": "never", "active_start": 8, "active_end": 18, "reboot_delay_minutes": 15,
            "install_missing": False, "ignore_pending_reboots": False, "ignore_checksums": False,
            "target_release": "", "deployment_window_minutes": 0}

# Starting every device at once can saturate a site's internet connection, so a
# policy can spread each company's devices over a window after the scheduled time.
DEPLOYMENT_WINDOW_MAX_MINUTES = 720
DEPLOYMENT_WINDOW_OPTIONS = [(0, "Start every device at once"), (15, "15 minutes"), (30, "30 minutes"),
                             (60, "1 hour"), (120, "2 hours"), (180, "3 hours"), (240, "4 hours"),
                             (360, "6 hours"), (480, "8 hours"), (720, "12 hours")]

# Without a feature upgrade or policy scripts, a patch job may run this long.
JOB_TIMEOUT_SECONDS = 7200

# Microsoft publishes the minimum cumulative update for each enablement package.
# These baselines apply to enablement offers; the update source can also offer a full upgrade.
FEATURE_RELEASES = (
    {"version": "24H2", "build": 26100, "full_upgrade_prerequisite_builds": [22621, 22631],
     "full_upgrade_minimum_ubr": 3672, "full_upgrade_prerequisite_kb": "KB5037853"},
    {"version": "25H2", "build": 26200, "enablement_kb": "KB5054156", "prerequisite_versions": ["24H2"],
     "minimum_ubr": 5074, "prerequisite_kb": "KB5064081"},
    # KB5124010 shipped as builds 26100.9550 and 26200.9550.
    {"version": "26H2", "build": 26300, "enablement_kb": "KB5121794", "prerequisite_versions": ["24H2", "25H2"],
     "minimum_ubr": 9550, "prerequisite_kb": "KB5124010"},
)
FEATURE_RELEASE_OPTIONS = [{"version": release["version"], "label": f"Windows 11 {release['version']}"}
                           for release in FEATURE_RELEASES]

POLICY_TEMPLATES = {
    "security-updates": {
        "name": "Security updates",
        "description": "Install security, critical and definition updates weekly. Leave restarts to users.",
        "values": {"categories": ["Security Updates", "Critical Updates", "Definition Updates"]},
    },
    "workstation-maintenance": {
        "name": "Workstation maintenance",
        "description": "Install quality updates weekly after a 7-day deferral. Restart after hours when no one is signed in.",
        "values": {"categories": sorted(QUALITY_CATEGORIES), "deferral_days": 7, "reboot_mode": "no_users"},
    },
    "windows-feature-rollout": {
        "name": "Windows 11 feature rollout",
        "description": "Check daily for Windows 11 26H2 and its prerequisites. Restart after hours when no one is signed in.",
        "values": {"target_release": "26H2", "cron": "0 2 * * *", "reboot_mode": "no_users"},
    },
}


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def flag(value: Any) -> bool:
    return value is True or str(value).lower() in {"1", "true", "on"}


def validate(payload: Mapping[str, Any], company_id: int, super_admin: bool) -> dict[str, Any]:
    errors: dict[str, str] = {}
    name = str(payload.get("name") or "").strip()
    if not name or len(name) > 255:
        errors["name"] = "Enter a policy name (up to 255 characters)."
    scope = payload.get("scope", "company")
    if scope not in {"company", "global"} or (scope == "global" and not super_admin):
        errors["scope"] = "Only super admins can manage policies for every company."
    kind = payload.get("kind", "windows")
    if kind not in POLICY_KINDS:
        errors["kind"] = "Choose Windows Update, Chocolatey or Microsoft Store."
    package = str(payload.get("package_id") or "").strip().lower() if kind == "chocolatey" else ""
    display_name = str(payload.get("display_name") or "").strip()
    if kind == "store":
        # The editor posts both application sections, so Store fields have their own names.
        package = str(payload.get("store_package_id", payload.get("package_id")) or "").strip()
        display_name = str(payload.get("store_display_name", payload.get("display_name")) or "").strip()
        if not PACKAGE_FAMILY.fullmatch(package):
            errors["package_id"] = "Choose a Microsoft Store app, or enter its package family name, such as Microsoft.PowerShell_8wekyb3d8bbwe."
        if len(display_name) > 255:
            errors["display_name"] = "Enter an application name up to 255 characters."
    if kind == "chocolatey" and not PACKAGE.fullmatch(package):
        errors["package_id"] = "Enter an exact Chocolatey package ID, such as googlechrome."
    if kind == "chocolatey" and len(display_name) > 255:
        errors["display_name"] = "Enter an installed application name up to 255 characters."
    elif kind == "chocolatey" and not display_name and flag(payload.get("install_missing")):
        errors["display_name"] = "Enter the installed application name to install it where it is missing."
    display_match = str(payload.get("display_name_match") or "is")
    if kind == "chocolatey" and display_match not in DISPLAY_NAME_MATCHES:
        errors["display_name_match"] = "Choose how the application name should be matched."
    if payload.get("target_mode", "all") not in {"all", "rules"}:
        errors["target_mode"] = "Choose all devices or advanced rules."
    rules = targeting.parse_rules(payload, errors)
    settings: dict[str, Any] = {}
    if kind == "windows":
        target_release = str(payload.get("target_release") or "").strip().upper()
        if target_release:
            if not any(release["version"] == target_release for release in FEATURE_RELEASES):
                errors["target_release"] = "Choose a supported Windows 11 release."
            else:
                settings["target_release"] = target_release
        categories = payload.get("categories", DEFAULTS["categories"])
        if (not isinstance(categories, list) or any(not isinstance(c, str) or c not in CATEGORIES for c in categories)
                or (not categories and not settings.get("target_release"))):
            errors["categories"] = "Select an update category or a target Windows release."
        settings["categories"] = categories
        for key, low, high in (("deferral_days", 0, 90), ("active_start", 0, 23), ("active_end", 0, 23),
                               ("reboot_delay_minutes", 5, 120)):
            try:
                number = int(str(payload.get(key, DEFAULTS[key])))
                if not low <= number <= high:
                    raise ValueError()
                settings[key] = number
            except (ValueError, TypeError):
                errors[key] = f"Enter a whole number from {low} to {high}."
        mode = payload.get("reboot_mode", "never")
        if mode not in {"never", "no_users", "always"}:
            errors["reboot_mode"] = "Choose a reboot mode."
        elif mode == "never" and settings.get("target_release"):
            errors["reboot_mode"] = "Allow policy restarts to complete Windows feature upgrades."
        if settings.get("active_start") == settings.get("active_end"):
            errors["active_end"] = "Active hours must have different start and end hours."
        settings["reboot_mode"] = mode
    elif kind == "store":
        settings = {"display_name": display_name}
    else:
        settings = {"display_name": display_name, "install_missing": flag(payload.get("install_missing"))}
        # Stored only when not an exact match, so earlier policies stay valid.
        if display_name and display_match in DISPLAY_NAME_MATCHES and display_match != "is":
            settings["display_name_match"] = display_match
        # Stored only when on, so policies saved before these options existed stay valid.
        for key in ("ignore_pending_reboots", "ignore_checksums"):
            if flag(payload.get(key)):
                settings[key] = True
    window = None
    try:
        window = int(str(payload.get("deployment_window_minutes", 0) or 0))
        if not 0 <= window <= DEPLOYMENT_WINDOW_MAX_MINUTES:
            raise ValueError()
    except (ValueError, TypeError):
        errors["deployment_window_minutes"] = "Choose how long to spread devices over, up to 12 hours."
    # Stored only when set, so policies saved before deployment windows existed stay valid.
    if window:
        settings["deployment_window_minutes"] = window
    try:
        cron = automation.validate_cron(payload.get("cron"))
        tz = automation.validate_timezone(payload.get("timezone"))
        upcoming = automation.next_runs(cron, tz, count=2)
        next_at = upcoming[0] if upcoming else None
        if next_at is None:
            errors["cron"] = "This schedule has no future run."
        elif window and len(upcoming) == 2 and upcoming[1] - upcoming[0] <= timedelta(minutes=window):
            errors["deployment_window_minutes"] = (
                "The deployment window must end before the next scheduled run. Choose a shorter window.")
    except RunRequestError as exc:
        errors.update(exc.errors)
        cron, tz, next_at = "", "", None
    if errors:
        raise RunRequestError(errors)
    enabled = flag(payload.get("is_enabled"))
    return {"name": name, "company_id": None if scope == "global" else company_id, "kind": kind,
            "package_id": package, "settings": settings, "target_rules": rules, "cron": cron, "timezone": tz,
            "is_enabled": enabled, "next_run_at": next_at if enabled else None}


def valid_saved(policy: Mapping[str, Any]) -> bool:
    try:
        checked = validate({**policy, **policy["settings"],
                            "scope": "global" if policy.get("company_id") is None else "company",
                            "target_mode": "rules" if policy.get("target_rules") is not None else "all"},
                           int(policy.get("company_id") or 1), True)
        return (checked["settings"] == policy["settings"] and checked["package_id"] == policy["package_id"]
                and rmm_patch_scripts.valid(policy.get("scripts")))
    except (RunRequestError, KeyError, TypeError, ValueError, RecursionError):
        return False


async def effective_for_agents(policies: list[dict[str, Any]], agents: list[dict[str, Any]]) -> dict[int, list[dict[str, Any]]]:
    """Load inventory and compile rule trees once for a fleet, including disabled overrides."""
    contexts = await targeting_repo.contexts_for_agents(agents) if any(
        p.get("target_rules") is not None for p in policies) else {}
    prepared = []
    for policy in sorted(policies, key=lambda p: (p.get("company_id") is not None, int(p["id"]))):
        try:
            matches = rmm_targeting.compile_rules(policy["target_rules"]) if policy.get("target_rules") is not None else None
        except (ValueError, TypeError, OverflowError, RecursionError):
            continue
        prepared.append((policy, matches, valid_saved(policy)))
    results = {}
    for agent in agents:
        winners: dict[tuple[str, str], tuple[dict[str, Any], bool]] = {}
        if str(agent.get("os") or "").lower() == "windows" and agent.get("status") == "active":
            for policy, matches, valid in prepared:
                if policy.get("company_id") not in {None, agent.get("company_id")}:
                    continue
                if matches is not None and not matches(contexts.get(int(agent["id"]))):
                    continue
                winners[(policy["kind"], policy["package_id"].lower())] = (policy, valid)
        results[int(agent["id"])] = [p for p, valid in winners.values() if p["is_enabled"] and valid]
    return results


async def effective(policies: list[dict[str, Any]], agent: Mapping[str, Any]) -> list[dict[str, Any]]:
    return (await effective_for_agents(policies, [dict(agent)]))[int(agent["id"])]


def stamp(policy: Mapping[str, Any]) -> dict[str, int]:
    return {"id": int(policy["id"]), "revision": int(policy["revision"])}


def plan(policies: list[dict[str, Any]], selected: set[int]) -> dict[str, Any]:
    windows = next((p for p in policies if p["kind"] == "windows"), None)
    windows_settings = windows["settings"] if windows and int(windows["id"]) in selected else None
    store_apps = [{"package_id": p["package_id"], "display_name": p["settings"].get("display_name", "")}
                  for p in policies if p["kind"] == "store" and int(p["id"]) in selected]
    config = {
        "windows": windows_settings,
        "apps": [{"package_id": p["package_id"], **p["settings"]} for p in policies
                 if p["kind"] == "chocolatey" and int(p["id"]) in selected],
        **({"store_apps": store_apps} if store_apps else {}),
        "reboot": windows["settings"] if windows else {"reboot_mode": "never"},
        "policies": [stamp(p) for p in policies if int(p["id"]) in selected],
        "reboot_policy": stamp(windows) if windows else None,
    }
    if windows_settings and windows_settings.get("target_release"):
        config["feature_upgrade"] = {"target": windows_settings["target_release"], "releases": FEATURE_RELEASES}
    return config


def script_allowance(config: Mapping[str, Any], policies: list[dict[str, Any]]) -> int:
    """Seconds added to the job's time limit for the policies' own scripts.

    A feature upgrade job already has the longest limit an agent accepts."""
    if config.get("feature_upgrade"):
        return 0
    return min(rmm_patch_scripts.total_seconds(policies), rmm_scripts.MAX_TIMEOUT_SECONDS - JOB_TIMEOUT_SECONDS)


def script_content() -> str:
    # Windows Update functions skip blocked updates and report the device's new
    # update status after installing (see app.services.rmm_windows_updates).
    builtin = Path(__file__).parent / "rmm_builtin"
    files = ("windows_updates.ps1", "windows_feature_upgrade.ps1", "store_apps.ps1", "patch_scripts.ps1", "patch.ps1")
    catalog = f"$myPortalFeatureReleases = '{json.dumps(FEATURE_RELEASES)}' | ConvertFrom-Json"
    return "\n".join([chocolatey_sources.script(), catalog] + [
        (builtin / name).read_text(encoding="utf-8") for name in files
    ])


def chosen_updates_current(agent: Mapping[str, Any], config: Mapping[str, Any]) -> bool:
    """A job installing updates a technician chose still applies at dispatch on
    a Windows device; the device skips any update since installed or blocked."""

    manual = config.get("manual_windows")
    return (str(agent.get("os") or "").lower() == "windows" and isinstance(manual, Mapping)
            and bool(manual.get("update_ids"))
            and all(UPDATE_ID.fullmatch(str(value or "")) for value in manual["update_ids"])
            and not config.get("apps") and config.get("windows") is None)


def manual_apps_current(agent: Mapping[str, Any], config: Mapping[str, Any]) -> bool:
    """A job managing apps a technician chose still applies at
    dispatch: the device is an active Windows agent and the plan holds only
    the packages that were chosen (see app.services.rmm_software_updates)."""

    manual = config["manual_apps"]
    ids = manual.get("package_ids") or []
    apps = config.get("apps") or []
    return bool(agent.get("status") == "active" and str(agent.get("os") or "").lower() == "windows"
                and manual.get("mode") in {"install", "upgrade", "uninstall"} and apps
                and isinstance(manual.get("force", False), bool)
                and isinstance(manual.get("ignore_pending_reboots", True), bool)
                and isinstance(manual.get("ignore_checksums", False), bool)
                and (manual.get("version") is None
                     or (manual["mode"] != "uninstall" and len(ids) == 1
                         and VERSION.fullmatch(str(manual["version"])) is not None))
                and all(PACKAGE.fullmatch(str(i)) for i in ids)
                and all(a.get("package_id") in ids and a.get("display_name")
                        and (manual["mode"] == "install" or not a.get("install_missing")) for a in apps)
                and config.get("windows") is None and config.get("reboot") == {"reboot_mode": "never"})


def deployment_window(policies: list[dict[str, Any]], selected: set[int]) -> int:
    """Minutes to spread a run over: the longest window among the policies it runs."""
    return max((int(p["settings"].get("deployment_window_minutes") or 0) for p in policies
                if int(p["id"]) in selected), default=0)


def window_label(minutes: int) -> str:
    label = dict(DEPLOYMENT_WINDOW_OPTIONS).get(minutes)
    if label and minutes:
        return label
    hours, rest = divmod(minutes, 60)
    parts = ([f"{hours} hour{'s' if hours != 1 else ''}"] if hours else []) + ([f"{rest} minutes"] if rest else [])
    return " ".join(parts) or "0 minutes"


def stagger(windows: Mapping[int, tuple[int, int]]) -> dict[int, timedelta]:
    """Evenly spaced start offsets per company, from ``{agent_id: (company_id, window minutes)}``.

    Devices of one company usually share an internet connection, so each company's
    devices are spread across the window independently of other companies."""
    by_company: dict[int, list[int]] = {}
    for agent_id, (company_id, _) in windows.items():
        by_company.setdefault(company_id, []).append(agent_id)
    offsets: dict[int, timedelta] = {}
    for agent_ids in by_company.values():
        agent_ids.sort()
        for index, agent_id in enumerate(agent_ids):
            window = windows[agent_id][1]
            offsets[agent_id] = timedelta(seconds=int(window * 60 * index / len(agent_ids)))
    return offsets


async def queue_fleet(agents: list[dict[str, Any]], applied_by_agent: Mapping[int, list[dict[str, Any]]],
                      selected: set[int], now: datetime, expires_at: datetime | None,
                      user_id: int | None = None) -> list[int]:
    """Queue ``selected`` policies on each agent, staggered by their deployment window.

    With ``expires_at`` None, each run stays collectable for 15 minutes after its start."""
    windows = {}
    for agent in agents:
        applied = applied_by_agent.get(int(agent["id"])) or []
        if any(int(p["id"]) in selected for p in applied):
            windows[int(agent["id"])] = (int(agent["company_id"]), deployment_window(applied, selected))
    offsets = stagger(windows)
    run_ids = []
    for agent in agents:
        if int(agent["id"]) not in offsets:
            continue
        start = now + offsets[int(agent["id"])]
        try:
            run_id = await queue(agent, applied_by_agent[int(agent["id"])], selected,
                                 expires_at or start + timedelta(minutes=15), user_id,
                                 scheduled_for=start if start > now else None)
        except Exception:
            logger.exception("Could not queue patches for agent {}", agent["id"])
            continue
        if run_id:
            run_ids.append(run_id)
    return run_ids


async def queue(agent: Mapping[str, Any], policies: list[dict[str, Any]], selected: set[int],
                expires_at: datetime, user_id: int | None = None,
                scheduled_for: datetime | None = None) -> int | None:
    config = plan(policies, selected)
    if not config["policies"] or await repo.has_active_run(int(agent["id"])):
        return None
    if config["apps"]:
        config["sources"] = await chocolatey_sources.for_company(int(agent["company_id"]), secrets=True)
    chosen = [p for p in policies if int(p["id"]) in selected]
    allowance = script_allowance(config, chosen)
    if allowance:
        config["script_seconds"] = allowance
    content = script_content()
    script = {"id": None, "name": "Patch management", "path": "builtin/patch.ps1", "language": "powershell",
              "content_sha256": hashlib.sha256(content.encode()).hexdigest()}
    problem = rmm_scripts.device_problem(script, agent)
    if problem:
        raise RunRequestError({"device": problem})
    inputs = [{"key": "policies", "label": "Policies",
               "value": ", ".join(p["name"] for p in chosen)}, *rmm_patch_scripts.run_inputs(chosen)]
    feature_upgrade = config.get("feature_upgrade")
    if feature_upgrade:
        inputs.append({"key": "target_release", "label": "Target Windows release",
                       "value": f"Windows 11 {feature_upgrade['target']}"})
    run_id = await rmm_repo.create_run(script=script, content=content, agent_id=int(agent["id"]),
        company_id=int(agent["company_id"]), asset_id=agent.get("asset_id"), requested_by_user_id=user_id,
        inputs=inputs,
        payload_encrypted=encrypt_secret(json.dumps({"env": {"MYPORTAL_PATCH_PLAN": json.dumps(config)}})),
        timeout_seconds=rmm_scripts.MAX_TIMEOUT_SECONDS if feature_upgrade else JOB_TIMEOUT_SECONDS + allowance,
        expires_at=expires_at, run_source="patch", scheduled_for=scheduled_for)
    rmm_scripts.notify_agent(int(agent["id"]))
    return run_id


# Checks for one-off jobs planned by other modules, by the key that marks their plans.
_JOB_CHECKS: dict[str, Callable[[Mapping[str, Any], Mapping[str, Any]], Awaitable[bool]]] = {}


def register_job_check(key: str, check: Callable[[Mapping[str, Any], Mapping[str, Any]], Awaitable[bool]]) -> None:
    """Have ``check`` decide at dispatch whether plans holding ``key`` still apply."""
    _JOB_CHECKS[key] = check


async def job_is_current(agent: Mapping[str, Any], job: Mapping[str, Any]) -> bool:
    """Re-evaluate inventory, scopes and revisions immediately before dispatch."""
    try:
        config = json.loads(job["env"]["MYPORTAL_PATCH_PLAN"])
        if "manual_windows" in config:
            return chosen_updates_current(agent, config)
        if "manual_apps" in config:
            return manual_apps_current(agent, config)
        for key, check in _JOB_CHECKS.items():
            if key in config:
                return await check(agent, config)
        if "manual_upgrade" in config:
            from app.services import rmm_software_updates
            from app.services.chocolatey_catalog import CatalogUnavailable
            try:
                return await rmm_software_updates.is_current(dict(agent), config)
            except CatalogUnavailable:
                return False
        policies = await effective(await repo.list_policies(int(agent["company_id"])), agent)
        current = [stamp(p) for p in policies]
        return bool(config["policies"]) and all(p in current for p in config["policies"]) and (
            config["reboot_policy"] == next((stamp(p) for p in policies if p["kind"] == "windows"), None))
    except (ValueError, KeyError, TypeError):
        return False


async def attach_scripts(agent: Mapping[str, Any], job: dict[str, Any]) -> None:
    """Add the policies' pre and post scripts to a job that :func:`job_is_current`."""
    config = json.loads(job["env"]["MYPORTAL_PATCH_PLAN"])
    policies = [await repo.get_policy(int(item["id"])) for item in config.get("policies") or []]
    await rmm_patch_scripts.attach(agent, [policy for policy in policies if policy], job)


async def tick() -> None:
    now = utcnow()
    policies = await repo.list_policies()
    due = set()
    # A window's run stays collectable until the policy's next window, so an
    # offline device catches up once and never builds a backlog of repeats.
    deadlines: list[datetime] = []
    for p in policies:
        next_at = p.get("next_run_at")
        if isinstance(next_at, str):
            next_at = datetime.fromisoformat(next_at)
        if p["is_enabled"] and next_at and next_at <= now:
            following = automation.next_run_after(p["cron"], p["timezone"], after=now)
            if await repo.claim(p, following):
                due.add(int(p["id"]))
                deadlines.append(following or now + timedelta(days=1))
    if not due:
        return
    expires_at = min(deadlines)
    agents = await automation_repo.list_active_agents(company_id=None)
    applied_by_agent = await effective_for_agents(policies, agents)
    await queue_fleet(agents, applied_by_agent, due, now, expires_at)
