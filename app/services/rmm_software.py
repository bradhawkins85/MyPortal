"""RMM software deployment beyond Chocolatey: winget, apt, dnf and Homebrew.

A catalog entry (:mod:`app.repositories.rmm_software`) is one application with
its package ID for each package manager. Deploying it installs, upgrades or
uninstalls it on chosen devices: Windows devices run the built-in
``software.ps1`` (winget, machine-wide), Linux and macOS devices run
``software.sh`` (apt, dnf or yum, or Homebrew as the user who owns it). Each
device gets an ordinary script run (``run_source`` ``software``) so its output
shows in run history, and the deployment keeps which run went to which device,
or why a device was skipped (no ID for its platform, an inactive agent).

Package IDs are validated here and again by the scripts, and only ever reach
the package manager as separate arguments through environment variables.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable, Mapping

from app.repositories import rmm as rmm_repo
from app.repositories import rmm_software as repo
from app.security.encryption import encrypt_secret
from app.services import rmm_scripts

RUN_SOURCE = "software"
TIMEOUT_SECONDS = 3600
MAX_DEVICES = 500
ACTIONS = {"install": "Install", "upgrade": "Upgrade", "uninstall": "Uninstall"}
MANAGERS = {
    "winget": "Windows (winget)",
    "apt": "Linux (apt)",
    "dnf": "Linux (dnf / yum)",
    "brew": "macOS (Homebrew)",
}
_BUILTIN = Path(__file__).parent / "rmm_builtin"
_WINGET = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.+_-]{0,127}$")
_PACKAGE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.+_@/-]{0,127}$")
_FIELDS = {"winget_id": _WINGET, "apt_package": _PACKAGE, "dnf_package": _PACKAGE, "brew_package": _PACKAGE}
_TRUE = {"1", "on", "true", "yes"}


class PackageError(Exception):
    """A catalog entry or deployment that cannot be saved; ``errors`` by field."""

    def __init__(self, errors: dict[str, str]):
        super().__init__("; ".join(errors.values()))
        self.errors = errors


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


@lru_cache(maxsize=None)
def _content(file_name: str) -> str:
    return (_BUILTIN / file_name).read_text(encoding="utf-8")


def _script(file_name: str, language: str, name: str) -> dict[str, Any]:
    content = _content(file_name)
    return {"id": None, "name": name[:255], "path": f"builtin/{file_name}", "language": language,
            "content": content, "content_sha256": hashlib.sha256(content.encode("utf-8")).hexdigest()}


# --------------------------------------------------------------------------- #
# Catalog
# --------------------------------------------------------------------------- #


def parse_package(form: Mapping[str, Any], *, company_id: int, is_super_admin: bool) -> dict[str, Any]:
    """A catalog entry from the form, or :class:`PackageError`."""

    errors: dict[str, str] = {}
    name = str(form.get("name") or "").strip()
    if not name or len(name) > 255 or re.search(r"[\x00-\x1f]", name):
        errors["name"] = "Enter the application's name, up to 255 characters."
    scope = str(form.get("scope") or "company")
    if scope == "all" and not is_super_admin:
        errors["scope"] = "Only super admins can add software for every company."
    elif scope not in ("company", "all"):
        errors["scope"] = "Choose who can deploy it."
    values: dict[str, Any] = {
        "company_id": None if scope == "all" else company_id,
        "name": name[:255],
        "description": str(form.get("description") or "").strip()[:2000] or None,
        "brew_cask": str(form.get("brew_cask") or "").lower() in _TRUE,
    }
    for field, pattern in _FIELDS.items():
        value = str(form.get(field) or "").strip()
        if value and not pattern.match(value):
            errors[field] = ("Use the exact winget ID, such as Mozilla.Firefox." if field == "winget_id"
                             else "Use the exact package name, such as firefox.")
        values[field] = value or None
    if not errors and not any(values[field] for field in _FIELDS):
        errors["winget_id"] = "Enter the package ID for at least one platform."
    if errors:
        raise PackageError(errors)
    return values


def can_edit(package: Mapping[str, Any], *, company_id: int, is_super_admin: bool) -> bool:
    if package.get("company_id") is None:
        return is_super_admin
    return int(package["company_id"]) == int(company_id)


def reachable(package: Mapping[str, Any] | None, company_id: int) -> bool:
    return bool(package) and (package.get("company_id") is None or int(package["company_id"]) == int(company_id))


def platforms(package: Mapping[str, Any]) -> list[dict[str, str]]:
    """The managers an entry has an ID for, as chips."""

    found = []
    for manager, field in (("winget", "winget_id"), ("apt", "apt_package"), ("dnf", "dnf_package"),
                           ("brew", "brew_package")):
        if package.get(field):
            value = str(package[field]) + (" (cask)" if manager == "brew" and package.get("brew_cask") else "")
            found.append({"manager": manager, "label": MANAGERS[manager], "value": value})
    return found


# --------------------------------------------------------------------------- #
# Deploying
# --------------------------------------------------------------------------- #


def plan(package: Mapping[str, Any], agent: Mapping[str, Any], action: str) -> dict[str, Any]:
    """What one device runs: ``manager``, ``script`` and ``env``, or ``skipped`` with the reason."""

    label = ACTIONS.get(action, action)
    if str(agent.get("status") or "active") != "active":
        return {"skipped": "The device's RMM agent is not active."}
    platform = rmm_scripts.normalise_platform(agent.get("os"))
    if platform == "windows":
        if not package.get("winget_id"):
            return {"skipped": "No winget ID for Windows."}
        env = {"MYPORTAL_SOFTWARE_ACTION": action, "MYPORTAL_SOFTWARE_WINGET": str(package["winget_id"])}
        return {"manager": "winget", "env": env,
                "script": _script("software.ps1", "powershell", f"{label} {package['name']} (winget)")}
    if platform == "darwin":
        if not package.get("brew_package"):
            return {"skipped": "No Homebrew package for macOS."}
        env = {"MYPORTAL_SOFTWARE_ACTION": action, "MYPORTAL_SOFTWARE_BREW": str(package["brew_package"]),
               "MYPORTAL_SOFTWARE_BREW_CASK": "1" if package.get("brew_cask") else "0"}
        return {"manager": "brew", "env": env,
                "script": _script("software.sh", "bash", f"{label} {package['name']} (Homebrew)")}
    if platform == "linux":
        if not package.get("apt_package") and not package.get("dnf_package"):
            return {"skipped": "No apt or dnf package for Linux."}
        env = {"MYPORTAL_SOFTWARE_ACTION": action, "MYPORTAL_SOFTWARE_APT": str(package.get("apt_package") or ""),
               "MYPORTAL_SOFTWARE_DNF": str(package.get("dnf_package") or "")}
        return {"manager": "linux", "env": env,
                "script": _script("software.sh", "bash", f"{label} {package['name']} (Linux)")}
    return {"skipped": "The device's platform is not supported."}


def _device_name(agent: Mapping[str, Any]) -> str:
    return str(agent.get("asset_name") or agent.get("hostname") or f"Agent {agent.get('id')}")


async def deploy(package: Mapping[str, Any], agents: Iterable[Mapping[str, Any]], *, action: str, company_id: int,
                 user_id: int | None) -> dict[str, Any]:
    """Queue ``action`` for ``package`` on each of ``agents`` (already limited to the company)."""

    if action not in ACTIONS:
        raise PackageError({"action": "Choose install, upgrade or uninstall."})
    chosen = list(agents)
    if not chosen:
        raise PackageError({"asset_ids": "Choose at least one device."})
    if len(chosen) > MAX_DEVICES:
        raise PackageError({"asset_ids": f"Deploy to at most {MAX_DEVICES} devices at once."})
    deployment_id = await repo.create_deployment(package=dict(package), company_id=company_id, action=action,
                                                 user_id=user_id)
    queued = skipped = 0
    notify: set[int] = set()
    for agent in chosen:
        step = plan(package, agent, action)
        problem = step.get("skipped")
        if not problem:
            problem = rmm_scripts.device_problem(step["script"], agent)
        if problem:
            skipped += 1
            await repo.add_target(deployment_id, agent_id=agent.get("id"), asset_id=agent.get("asset_id"),
                                  device_name=_device_name(agent), manager=step.get("manager"), run_id=None,
                                  skipped_reason=problem)
            continue
        script = step["script"]
        value = next(iter(value for key, value in step["env"].items() if key != "MYPORTAL_SOFTWARE_ACTION" and value))
        run_id = await rmm_repo.create_run(
            script=script, content=script["content"], agent_id=int(agent["id"]), company_id=company_id,
            asset_id=agent.get("asset_id"), requested_by_user_id=user_id,
            inputs=[{"key": "action", "label": "Action", "value": ACTIONS[action]},
                    {"key": "package", "label": "Package", "value": value}],
            payload_encrypted=encrypt_secret(json.dumps(
                {"parameters": {}, "parameter_order": [], "env": step["env"], "files": []})),
            timeout_seconds=TIMEOUT_SECONDS, expires_at=_utcnow() + rmm_scripts.QUEUE_LIFETIME,
            run_source=RUN_SOURCE,
        )
        await repo.add_target(deployment_id, agent_id=int(agent["id"]), asset_id=agent.get("asset_id"),
                              device_name=_device_name(agent), manager=step["manager"], run_id=run_id,
                              skipped_reason=None)
        notify.add(int(agent["id"]))
        queued += 1
    for agent_id in notify:
        rmm_scripts.notify_agent(agent_id)
    return {"deployment_id": deployment_id, "queued": queued, "skipped": skipped}


def target_status(target: Mapping[str, Any]) -> tuple[str, str]:
    """A device's result as (pill variant, words)."""

    if target.get("skipped_reason"):
        return "neutral", "Skipped"
    status = str(target.get("run_status") or "")
    if status in ("queued", "dispatched"):
        return "info", "Waiting"
    if status == "running":
        return "info", "Running"
    if status == "completed" and target.get("exit_code") in (0, None):
        return "success", "Done"
    if status in ("completed", "failed"):
        code = target.get("exit_code")
        return "danger", "Failed" + (f" (exit {code})" if code not in (None, "") else "")
    if status in ("timed_out", "expired"):
        return "warning", "Timed out" if status == "timed_out" else "Expired"
    if status in ("cancelled", "aborted"):
        return "neutral", "Cancelled"
    return "neutral", "Unknown"


def summarise(deployment: Mapping[str, Any], targets: list[Mapping[str, Any]]) -> dict[str, Any]:
    """A deployment with each device's status and counts for the page."""

    devices = []
    counts = {"success": 0, "danger": 0, "info": 0, "warning": 0, "neutral": 0}
    for target in targets:
        variant, label = target_status(target)
        counts[variant] += 1
        devices.append({**dict(target), "status_variant": variant, "status_label": label})
    return {**dict(deployment), "action_label": ACTIONS.get(str(deployment.get("action")), "Install"),
            "devices": devices, "counts": counts, "total": len(devices)}
