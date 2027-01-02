"""RMM checks (:mod:`app.services.rmm_checks`).

Technician side (company scoped, ``menu.rmm_scripts``; changing checks needs
write access, and checks for every company need a super admin):

* ``GET /rmm/checks`` the checks reaching the company's devices; ``?check={id}``
  edits one, ``?new=1`` (optionally ``&asset_id={id}`` and ``&type={type}``, and
  ``&metric=days_left`` for a disk space forecast) adds one, and ``?new=1&asset_id={id}&from={check}`` copies a check as the device's
  own, which replaces it on that device
* ``POST /rmm/checks`` and ``/rmm/checks/{id}`` save a check and return to the
  list, or stay on it while a newly chosen script's values need filling in
* ``POST /rmm/checks/{id}/enabled`` and ``/delete``
* ``POST /rmm/checks/{id}/run`` checks now on the company's devices it applies
  to (or one device, with ``return_asset_id``) instead of waiting for its interval
* ``GET /api/rmm/checks/{id}/devices?status=failing`` the company's devices a
  check is failing (or ``warning``) on, with their latest values, for the
  checks page's device list
* each asset page's Checks and Machine stats sections (:func:`asset_checks_context`)

Agent side (``Authorization: Bearer`` token):

* ``GET /api/rmm/agent/checks/config`` what to measure
* ``POST /api/rmm/agent/checks/report`` the measurements
"""

from __future__ import annotations

import json
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field, field_validator

from loguru import logger

from app.repositories import network_devices as network_devices_repo
from app.repositories import rmm as rmm_repo
from app.repositories import rmm_checks as checks_repo
from app.repositories import rmm_automation as automation_repo
from app.repositories import rmm_targeting as targeting_repo
from app.security.flash import flash_redirect
from app.services import audit as audit_service
from app.services import rmm_action_steps, rmm_checks, rmm_proxmox
from app.services import rmm_scripts
from app.services import rmm_stats
from app.services import rmm_synology
from app.services import rmm_targeting

from .routes import _assets_routes, _context, _serialise, get_current_rmm_agent

router = APIRouter(tags=["RMM checks"])

PAGE_PATH = "/rmm/checks"

# The form's own fields for each type, with their defaults.
FORM_DEFAULTS: dict[str, Any] = {
    "disk_drive": "*", "disk_metric": "free_percent", "disk_operator": "below", "disk_threshold": "10",
    "ping_target": "", "ping_loss": "100", "ping_latency": "",
    "cpu_threshold": "80",
    "memory_metric": "free_percent", "memory_threshold": "10",
    "service_name": "", "service_expected": "running", "service_fix": "none",
    "network_interface": "", "network_direction": "total", "network_operator": "above", "network_threshold": "100",
    "file_path": "", "file_expected": "exists",
    "process_name": "", "process_expected": "running",
    "program_name": "", "program_expected": "installed", "program_version_operator": "none", "program_version": "",
    "proxmox_condition": "guest", "proxmox_target": "", "proxmox_threshold": "85",
    "snmp_host": "", "snmp_port": "161", "snmp_version": "v2c", "snmp_preset": "uptime",
    "snmp_oid": rmm_checks.SNMP_PRESETS["uptime"]["oid"], "snmp_condition": "responds", "snmp_value": "",
    "snmp_username": "", "snmp_security_level": "authPriv", "snmp_auth_protocol": "SHA", "snmp_priv_protocol": "AES",
    "snmp_same_as": "",
    "synology_condition": "space", "synology_volume": "", "synology_metric": "free_percent",
    "synology_threshold": rmm_checks._round(rmm_synology.DEFAULT_SPACE_PERCENT),
    "synology_temperature": rmm_checks._round(rmm_synology.DEFAULT_TEMPERATURE),
    "disk_health_disk": "", "disk_health_wear": str(rmm_checks.DEFAULT_DISK_WEAR), "disk_health_temperature": "",
    "disk_health_bad_sectors": True,
    "certificate_source": "endpoint", "certificate_target": "",
    "certificate_days": str(rmm_checks.DEFAULT_CERTIFICATE_DAYS),
    "script_expect": "exit_code", "script_value": "0", "script_interval": str(rmm_checks.DEFAULT_SCRIPT_INTERVAL),
}
DEFAULT_DURATIONS = {"cpu": 30, "memory": 15, "network": 15, "offline": 30, "synology": 5}


def check_summary(check: dict[str, Any], *, counts: dict[str, int] | None = None) -> dict[str, Any]:
    """A check as the checks page and the asset page list it."""

    if check.get("asset_id") is not None:
        scope = f"Device: {check.get('asset_name') or 'Asset ' + str(check['asset_id'])}"
    elif check.get("company_id") is not None:
        scope = f"Company: {check.get('company_name') or check['company_id']}"
    else:
        scope = "Every company"
    actions = rmm_action_steps.steps(check)
    action = rmm_action_steps.describe_all(actions) or rmm_checks.ACTIONS["none"]
    limit = rmm_checks.describe_action_results(check)
    if limit:
        action = f"{action}, {limit}"
    return {
        **(_serialise(check) or {}),
        "type_label": rmm_checks.CHECK_TYPES.get(check.get("check_type"), check.get("check_type")),
        "scope_label": scope,
        "action_label": action,
        "action_steps": [rmm_action_steps.describe(step) for step in actions],
        "action_types": [step["type"] for step in actions],
        "action_limit": limit,
        "repeats": any(step["type"] in rmm_action_steps.REPEATABLE_TYPES for step in actions),
        "description": rmm_checks.describe(check),
        "counts": counts or {},
    }


def form_values(check: dict[str, Any]) -> dict[str, Any]:
    """A saved check as the form's fields."""

    values = {**FORM_DEFAULTS}
    settings = check.get("settings") or {}
    kind = check.get("check_type")
    target = check.get("target") or ""
    if kind == "disk":
        values.update(disk_drive=target or "*", disk_metric=settings.get("metric"), disk_operator=settings.get("operator"),
                      disk_threshold=rmm_checks._round(float(settings.get("threshold") or 0)))
    elif kind == "ping":
        values.update(ping_target=target, ping_loss=settings.get("max_loss_percent") or 100,
                      ping_latency=settings.get("max_latency_ms") or "")
    elif kind == "cpu":
        values.update(cpu_threshold=rmm_checks._round(float(settings.get("threshold") or 0)))
    elif kind == "memory":
        values.update(memory_metric=settings.get("metric"),
                      memory_threshold=rmm_checks._round(float(settings.get("threshold") or 0)))
    elif kind == "service":
        values.update(service_name=target, service_expected=settings.get("expected"), service_fix=settings.get("fix"))
    elif kind == "file":
        values.update(file_path=target, file_expected=settings.get("expected") or "exists")
    elif kind == "process":
        values.update(process_name=target, process_expected=settings.get("expected") or "running")
    elif kind == "program":
        values.update(program_name=target, program_expected=settings.get("expected", "installed"),
                      program_version_operator=settings.get("version_operator", "none"), program_version=settings.get("version", ""))
    elif kind == "disk_health":
        temperature = settings.get("max_temperature_c")
        values.update(disk_health_disk=target, disk_health_wear=str(settings.get("wear_percent") or rmm_checks.DEFAULT_DISK_WEAR),
                      disk_health_temperature=rmm_checks._round(float(temperature)) if temperature else "",
                      disk_health_bad_sectors=bool(settings.get("bad_sectors")))
    elif kind == "certificate":
        values.update(certificate_source=settings.get("source") or "endpoint",
                      certificate_target="" if target == "*" else target,
                      certificate_days=str(settings.get("warn_days") or rmm_checks.DEFAULT_CERTIFICATE_DAYS))
    elif kind == "proxmox":
        values.update(proxmox_condition=settings.get("condition") or "guest", proxmox_target=target,
                      proxmox_threshold=rmm_checks._round(float(settings.get("threshold") or 85)))
    elif kind == "network":
        values.update(network_interface=target, network_direction=settings.get("direction"),
                      network_operator=settings.get("operator"),
                      network_threshold=rmm_checks._round(float(settings.get("threshold_mbps") or 0)))
    elif kind in rmm_checks.SNMP_TYPES:
        if kind == "snmp":
            values.update(
                snmp_preset=settings.get("preset") or "custom", snmp_oid=settings.get("oid") or "",
                snmp_condition=settings.get("condition") or "responds", snmp_value=settings.get("value") or "",
            )
        else:
            volume = settings.get("volume") or "*"
            values.update(synology_condition=settings.get("condition") or "space",
                          synology_volume="" if volume == "*" else volume)
            if settings.get("condition") == "space":
                values.update(synology_metric=settings.get("metric") or "free_percent",
                              synology_threshold=rmm_checks._round(float(settings.get("threshold") or 0)))
            if settings.get("max_temperature_c"):
                values.update(synology_temperature=rmm_checks._round(float(settings["max_temperature_c"])))
        values.update(
            snmp_host=target, snmp_port=str(settings.get("port") or 161), snmp_version=settings.get("version") or "v2c",
            snmp_username=settings.get("username") or "", snmp_security_level=settings.get("security_level") or "authPriv",
            snmp_auth_protocol=settings.get("auth_protocol") or "SHA", snmp_priv_protocol=settings.get("priv_protocol") or "AES",
        )
        # Secrets are never sent back; the form only says which are saved.
        values["snmp_saved"] = rmm_checks.snmp_secret_status(check)
    elif kind == "script":
        values.update(script_expect=settings.get("expect"), script_value=settings.get("value"),
                      script_interval=settings.get("interval_minutes") or rmm_checks.DEFAULT_SCRIPT_INTERVAL)
    if check.get("asset_id") is not None:
        scope = "asset"
    elif check.get("company_id") is None and check.get("id") is not None:
        scope = "global"
    else:
        scope = check.get("scope") or "company"
    return {
        "id": check.get("id"), "name": check.get("name") or "", "scope": scope, "asset_id": check.get("asset_id"),
        "target_mode": "rules" if check.get("target_rules") is not None else "all",
        "target_rules": check.get("target_rules"),
        "check_type": kind, "duration_minutes": check.get("duration_minutes") or 0,
        "check_script_id": check.get("check_script_id"),
        "actions": rmm_action_steps.form_steps(rmm_action_steps.steps(check)),
        "timeout_seconds": check.get("timeout_seconds") or 600,
        "cooldown_minutes": check.get("cooldown_minutes") if check.get("cooldown_minutes") is not None
        else rmm_checks.DEFAULT_COOLDOWN_MINUTES,
        "is_enabled": bool(check.get("is_enabled")),
        "action_results": "\n".join(rmm_checks.action_results(check)), **values,
    }


async def discovered_nas(request: Request, user: dict[str, Any], company_id: int,
                         checks: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Synology NAS devices the network scanner found, for filling in a check.

    ``asset_id`` is the device that found the NAS, when its RMM agent can poll
    it. Empty for people who can't see network devices."""

    main_module = _assets_routes()._main()
    if not user.get("is_super_admin"):
        membership = await main_module._get_effective_company_membership(request, int(user["id"]), company_id)
        if not main_module._membership_menu_can(user, membership, "menu.network_devices"):
            return []
    found = [device for device in await network_devices_repo.list_for_company(company_id) if rmm_synology.is_synology(device)]
    if not found:
        return []
    with_agent = {agent["asset_id"] for agent in await rmm_repo.list_company_agents(company_id) if agent.get("asset_id")}
    watched = {str(check.get("target") or "").casefold() for check in checks or [] if check.get("check_type") == "synology"}
    rows = []
    for device in found:
        host = str(device["ip_address"])
        scanner = device.get("scanner_asset_name") or device.get("scanner_hostname")
        label = f"{device['hostname']} ({host})" if device.get("hostname") else host
        label += f", seen by {scanner}" if scanner else ""
        label += ", already has a check" if host.casefold() in watched else ""
        rows.append({"id": int(device["id"]), "host": host, "label": label,
                     "asset_id": device.get("scanner_asset_id") if device.get("scanner_asset_id") in with_agent else None})
    return rows


def _blank_check(asset_id: int | None, check_type: str | None, metric: str | None = None) -> dict[str, Any]:
    kind = check_type if check_type in rmm_checks.CHECK_TYPES else "disk"
    return {
        **form_values({"check_type": kind, "is_enabled": True, "asset_id": asset_id,
                       "scope": "asset" if asset_id else "company"}),
        # A new check has no settings yet, so start from the defaults rather than zeros.
        **FORM_DEFAULTS,
        **({"disk_metric": "days_left", "disk_threshold": str(rmm_checks.DEFAULT_DAYS_LEFT)}
           if kind == "disk" and metric == "days_left" else {}),
        "duration_minutes": DEFAULT_DURATIONS.get(kind, 0),
        "target_mode": "all", "target_rules": {"operator": "and", "children": []},
    }


def _posted(form: Any, check_id: int | None) -> dict[str, Any]:
    def number(name: str) -> int | None:
        try:
            return int(str(form.get(name) or ""))
        except ValueError:
            return None

    try:
        rules = json.loads(str(form.get("target_rules") or "null"))
    except (ValueError, TypeError, RecursionError):
        rules = {}
    # Keep ordinary invalid values editable, while bounding data embedded in
    # the error page and recursively rendered by the browser's rule editor.
    pending = [(rules, 0)]
    remaining = rmm_targeting.MAX_NODES * 8
    if not isinstance(rules, dict):
        rules = {}
        pending = []
    while pending:
        value, depth = pending.pop()
        remaining -= 1
        if remaining < 0 or depth > rmm_targeting.MAX_DEPTH * 2 + 4:
            rules = {}
            break
        if isinstance(value, dict):
            pending.extend((item, depth + 1) for item in value.values())
        elif isinstance(value, list):
            pending.extend((item, depth + 1) for item in value)
        elif isinstance(value, str) and len(value) > rmm_targeting.MAX_VALUE_LENGTH:
            rules = {}
            break

    return {
        **{key: str(form.get(key) if form.get(key) is not None else default) for key, default in FORM_DEFAULTS.items()},
        "id": check_id, "name": str(form.get("name") or ""), "scope": str(form.get("scope") or "company"),
        "asset_id": number("asset_id"), "check_type": str(form.get("check_type") or ""),
        "target_mode": str(form.get("target_mode") or "all"), "target_rules": rules,
        "duration_minutes": form.get("duration_minutes") or 0, "check_script_id": number("check_script_id"),
        "actions": rmm_action_steps.posted_steps(form, rmm_checks.ACTION_TYPES,
                                                 legacy_action=str(form.get("action") or "none")),
        "timeout_seconds": form.get("timeout_seconds") or 600,
        "cooldown_minutes": form.get("cooldown_minutes") or rmm_checks.DEFAULT_COOLDOWN_MINUTES,
        "is_enabled": bool(form.get("is_enabled")),
        "action_results": str(form.get("action_results") or "")[:8192],
    }


async def _render(
    request: Request,
    *,
    user: dict[str, Any],
    company: Any,
    company_id: int,
    can_edit: bool,
    editing: dict[str, Any] | None,
    errors: dict[str, str] | None = None,
    status_code: int = 200,
):
    is_super_admin = bool(user.get("is_super_admin"))
    checks = await rmm_action_steps.with_script_names(await checks_repo.list_checks_for_company(company_id))
    counts = await checks_repo.count_states((int(check["id"]) for check in checks), company_id=company_id)
    rows = []
    for check in checks:
        summary = check_summary(check, counts=counts.get(int(check["id"])))
        summary["can_edit"] = can_edit and rmm_checks.can_edit(check, company_id=company_id, is_super_admin=is_super_admin)
        summary["replaced"] = bool(rmm_checks.replaced_by(check, checks)) and check.get("asset_id") is None
        rows.append(summary)
    stored = await checks_repo.get_check(int(editing["id"]), with_secrets=True) if editing and editing.get("id") else None
    check_script = None
    check_fields: list[dict[str, Any]] = []
    if editing and editing.get("check_script_id"):
        check_script = await rmm_repo.get_script(int(editing["check_script_id"]))
        if stored and stored.get("check_script_id") == editing.get("check_script_id"):
            check_fields = rmm_checks.script_values(stored, check_script, own=True)
    step_scripts = await rmm_action_steps.script_details((editing or {}).get("actions") or [], stored)
    variables = [{"group": "Check", "label": label, "token": token} for label, token in rmm_checks.CHECK_VARIABLES]
    variables += await rmm_scripts.available_variables()
    response = await _assets_routes()._main()._render_template(
        "rmm/checks.html",
        request,
        user,
        extra={
            "title": "Checks",
            "company": company,
            "checks": rows,
            "editing": editing,
            "errors": errors or {},
            "check_types": rmm_checks.CHECK_TYPES,
            "actions": {kind: rmm_action_steps.TYPES[kind] for kind in rmm_checks.ACTION_TYPES},
            "schedule_modes": rmm_action_steps.SCHEDULE_MODES,
            "step_scripts": step_scripts,
            "blank_actions": rmm_action_steps.blank_steps(rmm_checks.ACTION_TYPES),
            "add_action_key": rmm_action_steps.new_key(step["key"] for step in (editing or {}).get("actions") or []),
            "max_actions": rmm_action_steps.MAX_STEPS,
            "disk_metrics": rmm_checks.DISK_METRICS,
            "memory_metrics": rmm_checks.MEMORY_METRICS,
            "comparisons": rmm_checks.COMPARISONS,
            "network_directions": rmm_checks.NETWORK_DIRECTIONS,
            "service_states": rmm_checks.SERVICE_STATES,
            "service_fixes": rmm_checks.SERVICE_FIXES,
            "file_states": rmm_checks.FILE_STATES,
            "process_states": rmm_checks.PROCESS_STATES,
            "program_states": rmm_checks.PROGRAM_STATES,
            "certificate_sources": rmm_checks.CERTIFICATE_SOURCES,
            "proxmox_conditions": rmm_proxmox.CONDITIONS,
            "snmp_versions": rmm_checks.SNMP_VERSIONS,
            "snmp_security_levels": rmm_checks.SNMP_SECURITY_LEVELS,
            "snmp_auth_protocols": rmm_checks.SNMP_AUTH_PROTOCOLS,
            "snmp_priv_protocols": rmm_checks.SNMP_PRIV_PROTOCOLS,
            "snmp_conditions": rmm_checks.SNMP_CONDITION_LABELS,
            "snmp_presets": rmm_checks.SNMP_PRESETS,
            "snmp_types": rmm_checks.SNMP_TYPES,
            # Checks whose SNMP details can be copied: those the user could open and change.
            "snmp_sources": [{"id": row["id"], "label": f"{row['name']} ({row['target']})"} for row in rows
                             if row["check_type"] in rmm_checks.SNMP_TYPES and row["can_edit"]
                             and row["id"] != (editing or {}).get("id")],
            "synology_conditions": rmm_synology.CONDITIONS,
            "synology_metrics": rmm_synology.METRICS,
            "synology_found": await discovered_nas(request, user, company_id, checks) if editing else [],
            "version_operators": rmm_checks.VERSION_OPERATORS,
            "script_expectations": rmm_checks.SCRIPT_EXPECTATIONS,
            "result_examples": rmm_checks.RESULT_EXAMPLES,
            "statuses": rmm_checks.STATUSES,
            "devices": [agent for agent in await rmm_repo.list_company_agents(company_id) if agent.get("asset_id")],
            "scripts": await rmm_repo.list_scripts(company_id=company_id),
            "check_script": check_script,
            "check_script_fields": check_fields,
            "variables": variables,
            "can_edit": can_edit,
            "is_super_admin": is_super_admin,
            "targeting_fields": rmm_targeting.field_catalogue(),
        },
    )
    response.status_code = status_code
    return response


async def _load(request: Request, *, write: bool = False):
    context = await _context(request)
    if isinstance(context, RedirectResponse):
        return context
    user, company, company_id, can_edit = context
    if write and not can_edit:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Permission to run scripts is required")
    return user, company, company_id, can_edit


async def _editable_check(check_id: int, user: dict[str, Any], company_id: int) -> dict[str, Any]:
    check = await checks_repo.get_check(check_id)
    if not check or (check.get("company_id") is not None and int(check["company_id"]) != int(company_id)):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Check not found")
    if not rmm_checks.can_edit(check, company_id=company_id, is_super_admin=bool(user.get("is_super_admin"))):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only super admins can change checks for every company")
    return check


DEVICE_STATUSES = ("failing", "warning")


@router.get("/api/rmm/checks/{check_id}/devices", summary="Devices a check is failing or seeing a problem on")
async def check_devices(request: Request, check_id: int, status_filter: str | None = Query(default=None, alias="status")):
    _user, _company, company_id, _can_edit = await _context(request, api=True)
    check = await checks_repo.get_check(check_id)
    if not check or (check.get("company_id") is not None and int(check["company_id"]) != int(company_id)):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Check not found")
    if status_filter is not None and status_filter not in DEVICE_STATUSES:
        raise HTTPException(status_code=422, detail="Choose failing or warning devices")
    check = (await rmm_action_steps.with_script_names([check]))[0]
    states = await checks_repo.list_check_devices(
        check_id, company_id, [status_filter] if status_filter else DEVICE_STATUSES
    )
    devices = []
    for state in states:
        row = _serialise(state) or {}
        devices.append({
            "agent_id": row.get("agent_id"),
            "asset_id": row.get("asset_id"),
            "name": row.get("asset_name") or row.get("hostname") or f"Agent {row.get('agent_id')}",
            "hostname": row.get("hostname"),
            "status": row.get("status"),
            "status_label": rmm_checks.STATUSES.get(row.get("status"), row.get("status")),
            "value_text": row.get("value_text"),
            "problem_since": row.get("problem_since"),
            "checked_at": row.get("checked_at"),
            "ticket_id": row.get("ticket_id"),
            "scheduled_at": row.get("scheduled_at"),
        })
    summary = check_summary(check)
    return {
        "check": {"id": check["id"], "name": check.get("name"), "type_label": summary["type_label"],
                  "description": summary["description"]},
        "status": status_filter,
        "devices": devices,
    }


class TargetingPreviewRequest(BaseModel):
    scope: str = Field(default="company", max_length=16)
    asset_id: int | None = Field(default=None, ge=1)
    rules: dict[str, Any]
    script_id: int | None = Field(default=None, ge=1)


@router.get("/api/rmm/targeting/fields")
@router.get("/api/rmm/checks/targeting/fields", summary="Check targeting fields and operators")
async def targeting_fields(request: Request):
    await _context(request, api=True)
    return {"fields": rmm_targeting.field_catalogue()}


@router.post("/api/rmm/targeting/preview")
@router.post("/api/rmm/checks/targeting/preview", summary="Preview devices matching check rules")
async def targeting_preview(request: Request, payload: TargetingPreviewRequest):
    user, _company, company_id, _can_edit = await _context(request, write=True, api=True)
    if payload.scope not in {"global", "company", "asset"}:
        raise HTTPException(status_code=422, detail="Choose a company or device scope")
    if payload.scope == "global" and not user.get("is_super_admin"):
        raise HTTPException(status_code=403, detail="Only super admins can preview device rules for every company")
    if payload.scope == "asset":
        from app.repositories import assets as assets_repo
        asset = await assets_repo.get_asset_by_id(payload.asset_id) if payload.asset_id else None
        if not asset or int(asset.get("company_id") or 0) != int(company_id) or asset.get("archived_at"):
            raise HTTPException(status_code=404, detail="Device not found in this company")
    try:
        matches = rmm_targeting.compile_rules(payload.rules)
    except ValueError as exc:
        logger.debug("Check targeting rules rejected", error=str(exc))
        return JSONResponse({"detail": "The targeting rules are invalid.",
                            "errors": {"target_rules": "The targeting rules are invalid."}}, status_code=400)
    agents = await automation_repo.list_active_agents(company_id=None if payload.scope == "global" else company_id)
    if payload.scope == "asset":
        agents = [agent for agent in agents if agent.get("asset_id") == payload.asset_id]
    if payload.script_id is not None:
        script = await rmm_repo.get_script(payload.script_id)
        if (not script or not rmm_repo.script_available_to(script, company_id)
                or (payload.scope == "global" and script.get("company_id") is not None)):
            raise HTTPException(status_code=404, detail="Script not found")
        agents = [agent for agent in agents if rmm_repo.script_available_to(script, int(agent["company_id"]))
                  and rmm_scripts.platform_allowed(script, agent)]
    contexts = await targeting_repo.contexts_for_agents(agents)
    matched = [agent for agent in agents if int(agent["id"]) in contexts
               and matches(contexts[int(agent["id"])])]
    return {
        "matched_count": len(matched), "eligible_count": len(contexts), "truncated": len(matched) > 100,
        "agents": [{"id": agent["id"], "asset_id": agent.get("asset_id"), "hostname": agent.get("hostname"),
                    "company_name": contexts[int(agent["id"])]["company"].get("name")} for agent in matched[:100]],
    }


def _asset_back(form: Any) -> str | None:
    value = str(form.get("return_asset_id") or "")
    return f"/assets/{int(value)}#checks" if value.isdigit() else None


@router.get(PAGE_PATH, response_class=HTMLResponse, summary="RMM checks")
async def checks_page(
    request: Request,
    check: int | None = Query(default=None, ge=1),
    new: bool = Query(default=False),
    asset_id: int | None = Query(default=None, ge=1),
    check_type: str | None = Query(default=None, alias="type", max_length=16),
    copy_of: int | None = Query(default=None, alias="from", ge=1),
    metric: str | None = Query(default=None, max_length=16),
    discovered: int | None = Query(default=None, ge=1),
):
    context = await _load(request)
    if isinstance(context, RedirectResponse):
        return context
    user, company, company_id, can_edit = context
    editing = None
    if can_edit and check is not None:
        editing = form_values(await _editable_check(check, user, company_id))
    elif can_edit and new and copy_of is not None and asset_id is not None:
        # The device's own copy of a company or every-company check replaces it there.
        original = await checks_repo.get_check(copy_of)
        if not original or (original.get("company_id") is not None and int(original["company_id"]) != int(company_id)):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Check not found")
        editing = form_values({**original, "id": None, "asset_id": asset_id})
    elif can_edit and new:
        editing = _blank_check(asset_id, check_type, metric)
        if discovered is not None and check_type == "synology":
            # Opened from Network devices: the device that found the NAS polls it.
            nas = next((item for item in await discovered_nas(request, user, company_id) if item["id"] == discovered), None)
            if nas is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Discovered device not found")
            editing.update(snmp_host=nas["host"], scope="asset", asset_id=nas["asset_id"])
    return await _render(request, user=user, company=company, company_id=company_id, can_edit=can_edit, editing=editing)


async def _save(request: Request, check_id: int | None):
    context = await _load(request, write=True)
    if isinstance(context, RedirectResponse):
        return context
    user, company, company_id, can_edit = context
    previous = await _editable_check(check_id, user, company_id) if check_id is not None else None
    form = await request.form()
    try:
        saved_id = await rmm_checks.save_check(
            check_id=check_id, company_id=company_id, form=form,
            user_id=user.get("id"), is_super_admin=bool(user.get("is_super_admin")),
        )
    except rmm_checks.CheckError as exc:
        return await _render(request, user=user, company=company, company_id=company_id, can_edit=can_edit,
                             editing=_posted(form, check_id), errors=exc.errors, status_code=400)
    saved = await checks_repo.get_check(saved_id)
    await audit_service.record(
        action="rmm.check.save",
        request=request,
        user_id=user.get("id"),
        entity_type="rmm_check",
        entity_id=saved_id,
        metadata={
            "name": saved["name"], "check_type": saved["check_type"], "target": saved["target"],
            "settings": {key: value for key, value in (saved["settings"] or {}).items() if key != "secret_encrypted"},
            "action": saved["action"],
            "actions": [{key: value for key, value in step.items() if key in ("key", "type", "script_id", "package_id")}
                        for step in rmm_action_steps.steps(saved)],
            "company_id": saved.get("company_id"),
            "asset_id": saved.get("asset_id"), "script_id": saved.get("script_id"),
            "check_script_id": saved.get("check_script_id"), "enabled": saved["is_enabled"],
            "auto_close_when_resolved": saved["auto_close_when_resolved"],
        },
    )
    message = f"Saved {saved['name']}."
    if await _needs_script_values(saved, previous):
        message += " Fill in the script's values below."
        return flash_redirect(f"{PAGE_PATH}?check={saved_id}#rmm-check-form", message, "success")
    return flash_redirect(f"{PAGE_PATH}#rmm-checks-all", message, "success")


async def _needs_script_values(saved: dict[str, Any], previous: dict[str, Any] | None) -> bool:
    """Whether the save chose a script with parameters, which are only shown to fill in once saved."""

    if await rmm_action_steps.script_changed(rmm_action_steps.steps(saved), rmm_action_steps.steps(previous)):
        return True
    script_id = saved.get("check_script_id")
    if not script_id or (previous and previous.get("check_script_id") == script_id):
        return False
    script = await rmm_repo.get_script(int(script_id))
    return bool(script and rmm_scripts.script_fields(script))


@router.post(PAGE_PATH, response_class=HTMLResponse, summary="Add an RMM check")
async def create_check(request: Request):
    return await _save(request, None)


@router.post(PAGE_PATH + "/{check_id:int}", response_class=HTMLResponse, summary="Update an RMM check")
async def update_check(check_id: int, request: Request):
    return await _save(request, check_id)


@router.post(PAGE_PATH + "/{check_id:int}/enabled", response_class=HTMLResponse, summary="Turn an RMM check on or off")
async def set_check_enabled(check_id: int, request: Request):
    context = await _load(request, write=True)
    if isinstance(context, RedirectResponse):
        return context
    user, _company, company_id, _can_edit = context
    check = await _editable_check(check_id, user, company_id)
    form = await request.form()
    enabled = str(form.get("enabled") or "") == "1"
    await checks_repo.set_check_enabled(check_id, enabled, user.get("id"))
    await audit_service.record(
        action="rmm.check.enabled", request=request, user_id=user.get("id"),
        entity_type="rmm_check", entity_id=check_id, metadata={"enabled": enabled},
    )
    return flash_redirect(_asset_back(form) or PAGE_PATH, f"{check['name']} turned {'on' if enabled else 'off'}.", "success")


def _check_now_message(check: dict[str, Any], outcome: dict[str, int], *, one_device: bool) -> tuple[str, str]:
    name = check["name"]
    if not outcome["devices"]:
        where = "this device" if one_device else "any of this company's devices with the RMM agent"
        return f"{name} does not apply to {where}, so there is nothing to check.", "warning"
    devices = "this device" if one_device else f"{outcome['devices']} device{'s' if outcome['devices'] != 1 else ''}"
    if check.get("check_type") == "offline":
        return f"Checked {name} on {devices} now.", "success"
    if not outcome["queued"]:
        return (f"{name} is already running on {devices}; its result will show when it finishes."
                if check.get("check_type") == "script" else f"{name} could not be started on {devices}."), "warning"
    tasks = outcome["queued"]
    return (f"Checking {name} now on {devices} ({tasks} task{'s' if tasks != 1 else ''} queued). "
            "Results show here as the devices report back."), "success"


@router.post(PAGE_PATH + "/{check_id:int}/run", response_class=HTMLResponse,
             summary="Run an RMM check now instead of waiting for its interval")
async def run_check_now(check_id: int, request: Request):
    context = await _load(request, write=True)
    if isinstance(context, RedirectResponse):
        return context
    user, _company, company_id, _can_edit = context
    check = await checks_repo.get_check(check_id)
    if not check or (check.get("company_id") is not None and int(check["company_id"]) != int(company_id)):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Check not found")
    form = await request.form()
    back = _asset_back(form)
    if not check.get("is_enabled"):
        return flash_redirect(back or PAGE_PATH, f"Turn {check['name']} on before checking it now.", "warning")
    asset_value = str(form.get("return_asset_id") or "")
    asset_id = int(asset_value) if asset_value.isdigit() else None
    outcome = await rmm_checks.check_now(check, company_id=company_id, asset_id=asset_id,
                                         requested_by_user_id=user.get("id"))
    await audit_service.record(
        action="rmm.check.run_now", request=request, user_id=user.get("id"),
        entity_type="rmm_check", entity_id=check_id,
        metadata={"name": check["name"], "company_id": company_id, "asset_id": asset_id, **outcome},
    )
    message, kind = _check_now_message(check, outcome, one_device=asset_id is not None)
    return flash_redirect(back or PAGE_PATH, message, kind)


@router.post(PAGE_PATH + "/{check_id:int}/delete", response_class=HTMLResponse, summary="Delete an RMM check")
async def delete_check(check_id: int, request: Request):
    context = await _load(request, write=True)
    if isinstance(context, RedirectResponse):
        return context
    user, _company, company_id, _can_edit = context
    check = await _editable_check(check_id, user, company_id)
    form = await request.form()
    await checks_repo.delete_check(check_id)
    await audit_service.record(
        action="rmm.check.delete", request=request, user_id=user.get("id"),
        entity_type="rmm_check", entity_id=check_id, metadata={"name": check["name"]},
    )
    return flash_redirect(_asset_back(form) or PAGE_PATH, f"Deleted {check['name']}.", "success")


def _drive_rows(check: dict[str, Any], summary: dict[str, Any], state: dict[str, Any] | None) -> list[dict[str, Any]]:
    """A disk space check as one row for each drive (or NAS volume) it tested."""

    rows = []
    for item in (state or {}).get("drives") or []:
        problem = item["status"] != "passing"
        rows.append({
            **summary, "drive": item["drive"], "status_label": rmm_checks.STATUSES.get(item["status"]),
            "description": rmm_checks.describe_drive(check, item["drive"]),
            "state": _serialise({**state, **item, "drives": None,
                                 "scheduled_at": state.get("scheduled_at") if problem else None}),
        })
    return rows


async def asset_checks_context(company_id: int, asset_id: int, *, can_edit: bool, is_super_admin: bool,
                               stats_range: str | None = None, stats_type: str | None = None,
                               stats_hardware: str | None = None) -> dict[str, Any]:
    """The asset page's Checks and Machine stats sections."""

    checks = await rmm_action_steps.with_script_names(await checks_repo.list_checks_for_device(company_id, asset_id))
    agent = await rmm_repo.get_asset_agent(asset_id)
    if agent and agent.get("company_id") is not None and int(agent["company_id"]) != int(company_id):
        agent = None
    # Only checks meant for this device are listed: those whose target rules
    # (such as a Server tag) do not match it are left out. Without an agent
    # there is no inventory to match rules against, so only checks without
    # rules are listed.
    if agent:
        relevant = (await rmm_checks.matching_checks_for_agents(checks, [agent]))[int(agent["id"])]
    else:
        relevant = [check for check in checks
                    if check.get("target_rules") is None and rmm_checks._in_scope(check, company_id, asset_id)]
    applied = {int(check["id"]) for check in rmm_checks.effective_checks(relevant, company_id, asset_id)}
    states = await checks_repo.list_states_for_agent(int(agent["id"]), with_schedules=True) if agent else {}
    rows = []
    for check in relevant:
        state = states.get(int(check["id"])) if int(check["id"]) in applied else None
        summary = check_summary(check)
        summary.update(
            can_edit=can_edit and rmm_checks.can_edit(check, company_id=company_id, is_super_admin=is_super_admin),
            applies=int(check["id"]) in applied,
            replaced=bool(check["is_enabled"]) and int(check["id"]) not in applied,
            state=_serialise(state) if state else None,
            status_label=rmm_checks.STATUSES.get((state or {}).get("status") or "pending"),
            drive=None,
        )
        rows += _drive_rows(check, summary, state) or [summary]
    order = {"failing": 0, "warning": 1, "pending": 2, "passing": 3}
    rows.sort(key=lambda row: (not row["applies"], order.get((row["state"] or {}).get("status") or "pending", 2),
                               row["name"].casefold(), row["id"], (row["drive"] or "").casefold()))
    return {
        "checks": rows,
        "failing": sum(1 for row in rows if (row["state"] or {}).get("status") == "failing"),
        "has_agent": agent is not None,
        "can_edit": can_edit,
        "check_types": rmm_checks.CHECK_TYPES,
        "stats": await rmm_stats.asset_stats_context(asset_id, stats_range, stats_type, stats_hardware,
                                                     temperatures=(agent or {}).get("os") != "windows",
                                                     agent_id=int(agent["id"]) if agent else None),
    }


# --------------------------------------------------------------------------- #
# Agent API
# --------------------------------------------------------------------------- #


@router.get("/api/rmm/agent/checks/config", summary="What the RMM agent measures for checks")
async def agent_checks_config(agent: dict = Depends(get_current_rmm_agent)):
    return await rmm_checks.agent_config(agent)


class AgentDisk(BaseModel):
    name: str = Field(max_length=255)
    total_bytes: float = Field(ge=0)
    free_bytes: float = Field(ge=0)


class AgentMemory(BaseModel):
    total_bytes: float = Field(ge=0)
    available_bytes: float = Field(ge=0)


class AgentInterface(BaseModel):
    name: str = Field(max_length=255)
    rx_bps: float = Field(default=0, ge=0)
    tx_bps: float = Field(default=0, ge=0)


class AgentPing(BaseModel):
    target: str = Field(max_length=255)
    sent: int = Field(ge=0, le=100)
    received: int = Field(ge=0, le=100)
    avg_ms: float | None = Field(default=None, ge=0)
    error: str | None = Field(default=None, max_length=1000)


class AgentService(BaseModel):
    name: str = Field(max_length=256)
    status: str = Field(max_length=32)
    action: str | None = Field(default=None, max_length=255)
    error: str | None = Field(default=None, max_length=1000)


class AgentFile(BaseModel):
    path: str = Field(max_length=255)
    exists: bool = False
    found: str | None = Field(default=None, max_length=4096)
    kind: str | None = Field(default=None, max_length=16)
    size_bytes: float | None = Field(default=None, ge=0)
    modified_utc: str | None = Field(default=None, max_length=64)
    error: str | None = Field(default=None, max_length=1000)


class AgentProcess(BaseModel):
    name: str = Field(max_length=255)
    count: int = Field(default=0, ge=0)
    error: str | None = Field(default=None, max_length=1000)


class AgentProgram(BaseModel):
    name: str = Field(max_length=255)
    installed: bool
    versions: list[Annotated[str, Field(max_length=255)]] = Field(default_factory=list, max_length=100)
    error: str | None = Field(default=None, max_length=1000)


class AgentSnmp(BaseModel):
    host: str = Field(max_length=255)
    port: int = Field(default=161, ge=1, le=65535)
    oid: str = Field(max_length=1400)
    value: str | None = Field(default=None, max_length=4096)
    type: str | None = Field(default=None, max_length=32)
    error: str | None = Field(default=None, max_length=1000)


class AgentSnmpWalkValue(BaseModel):
    oid: str = Field(max_length=1400)
    value: str | None = Field(default=None, max_length=4096)


class AgentSnmpWalk(BaseModel):
    checks: list[int] = Field(default_factory=list, max_length=1000)
    host: str = Field(max_length=255)
    port: int = Field(default=161, ge=1, le=65535)
    values: list[AgentSnmpWalkValue] = Field(default_factory=list, max_length=rmm_synology.MAX_VALUES)
    error: str | None = Field(default=None, max_length=1000)


class AgentDiskHealth(BaseModel):
    name: str = Field(max_length=255)
    model: str | None = Field(default=None, max_length=255)
    serial: str | None = Field(default=None, max_length=255)
    healthy: bool | None = None
    status: str | None = Field(default=None, max_length=255)
    wear_percent: float | None = Field(default=None, ge=0, le=1000)
    temperature_c: float | None = Field(default=None, ge=-100, le=1000)
    reallocated_sectors: int | None = Field(default=None, ge=0)
    pending_sectors: int | None = Field(default=None, ge=0)
    power_on_hours: int | None = Field(default=None, ge=0)
    error: str | None = Field(default=None, max_length=1000)


class AgentCertificateInfo(BaseModel):
    subject: str = Field(default="", max_length=2048)
    issuer: str = Field(default="", max_length=2048)
    not_after_utc: str = Field(max_length=64)
    thumbprint: str | None = Field(default=None, max_length=128)


class AgentCertificate(BaseModel):
    source: str = Field(max_length=16)
    target: str = Field(default="", max_length=255)
    certificates: list[AgentCertificateInfo] = Field(default_factory=list, max_length=50)
    error: str | None = Field(default=None, max_length=1000)

    @field_validator("certificates", mode="before")
    @classmethod
    def _null_is_empty(cls, value: Any) -> Any:
        return [] if value is None else value


class AgentCheckReport(BaseModel):
    cpu_percent: float | None = Field(default=None, ge=0, le=100)
    memory: AgentMemory | None = None
    disks: list[AgentDisk] | None = Field(default=None, max_length=64)
    network: list[AgentInterface] | None = Field(default=None, max_length=64)
    pings: list[AgentPing] = Field(default_factory=list, max_length=rmm_checks.MAX_PINGS)
    services: list[AgentService] = Field(default_factory=list, max_length=rmm_checks.MAX_SERVICES)
    files: list[AgentFile] = Field(default_factory=list, max_length=rmm_checks.MAX_FILES)
    processes: list[AgentProcess] = Field(default_factory=list, max_length=rmm_checks.MAX_PROCESSES)
    programs: list[AgentProgram] = Field(default_factory=list, max_length=rmm_checks.MAX_PROGRAMS)
    snmp: list[AgentSnmp] = Field(default_factory=list, max_length=rmm_checks.MAX_SNMP)
    snmp_walks: list[AgentSnmpWalk] = Field(default_factory=list, max_length=rmm_checks.MAX_SNMP_WALKS)
    # Cleaned and capped by rmm_proxmox.normalise when a check reads it.
    proxmox: dict[str, Any] | None = None
    # None when the agent was not asked for it (or is older than the check).
    disk_health: list[AgentDiskHealth] | None = Field(default=None, max_length=32)
    certificates: list[AgentCertificate] = Field(default_factory=list, max_length=rmm_checks.MAX_CERTIFICATES)

    @field_validator("pings", "services", "files", "processes", "programs", "snmp", "snmp_walks", "certificates", mode="before")
    @classmethod
    def _null_is_empty(cls, value: Any) -> Any:
        # Go agents send an empty list as null when nothing was measured.
        return [] if value is None else value


@router.post("/api/rmm/agent/checks/report", summary="Send the RMM agent's measurements for checks")
async def agent_checks_report(payload: AgentCheckReport, agent: dict = Depends(get_current_rmm_agent)):
    return await rmm_checks.ingest_report(agent, payload.model_dump())
