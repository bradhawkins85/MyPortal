"""RMM scripting pages and APIs.

Technician side (company scoped, ``menu.rmm_scripts``; write access runs scripts):

* ``GET /rmm/scripts`` script library, devices and run history; ``?script={id}``
  opens one script: its description, AI summary, inputs, runs and source
* ``GET /api/rmm/scripts`` and ``/api/rmm/scripts/{id}`` scripts and their fields
* ``POST /api/rmm/scripts/{id}/summary`` (re)generate a script's AI summary
* ``GET/PUT /api/rmm/scripts/{id}/files`` list/set associated Gitea files
* ``POST /api/rmm/scripts/{id}/runs`` push a script to devices
* ``PUT /api/rmm/scripts/{id}/default-offboarding`` mark the script the
  Uninstall agents dialog preselects (super admin)
* ``POST /api/rmm/assets/{id}/tray-repair`` repair the device's tray agent
* ``POST /api/rmm/assets/{id}/uninstall`` remove the tray and RMM agent from the
  device, after an optional offboarding script (super admin)
* ``GET /api/rmm/runs`` / ``/api/rmm/runs/{id}``, ``POST /api/rmm/runs/{id}/cancel``
  (not yet collected) and ``/abort`` (stop a run the device is executing)
* ``POST /rmm/scripts/sync`` load scripts from Gitea (super admin)
* ``GET /api/rmm/gitea/identity`` who to sign in to Gitea as (asked by nginx
  for every ``/gitea/`` request; ``menu.rmm_script_editing``)
* ``POST /api/webhooks/gitea`` Gitea push webhook (signed); refreshes the
  script library or the Private-Files list in the background

Schedules and onboarding live in :mod:`.automation_routes`.

Agent side (``Authorization: Bearer`` token):

* ``POST /api/rmm/agent/enrol`` with the tray device's token
* ``POST /api/rmm/agent/checkin``, ``GET /api/rmm/agent/jobs`` (long poll; the
  agent lists the runs it is executing and is told which of them to stop)
* ``POST /api/rmm/agent/runs/{id}/started`` and ``/result``
* ``GET /api/rmm/agent/runs/{id}/files/{index}`` assigned immutable file downloads
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, Field, model_validator

from loguru import logger

from app.api.dependencies.auth import get_current_tray_device, get_optional_user
from app.repositories import assets as assets_repo
from app.repositories import rmm as rmm_repo
from app.repositories import rmm_live as rmm_live_repo
from app.repositories import rmm_script_result_rules as result_rules_repo
from app.repositories import rmm_remote_control as rmm_remote_control_repo
from app.security.action_confirmation import require_confirmation
from app.security.client_ip import get_client_ip
from app.security.flash import flash_redirect
from app.services import audit as audit_service
from app.services import gitea
from app.services import gitea_sign_in
from app.services import gitea_webhooks
from app.services import rmm_agent_deploy
from app.services import rmm_agent_key
from app.services import rmm_agent_uninstall
from app.services import rmm_automation
from app.services import rmm_checks
from app.services import rmm_commands
from app.services import rmm_findings
from app.services import rmm_live
from app.services import rmm_remote_control
from app.services import rmm_script_parser as parser
from app.services import rmm_script_result_rules
from app.services import rmm_script_draft
from app.services import rmm_script_review
from app.services import rmm_script_summary
from app.services import rmm_script_usage
from app.services import rmm_script_files
from app.services import rmm_scripts
from app.services import rmm_rustdesk_conversion
from app.services import rmm_tray_repair
from app.services import rmm_vulnerability_patching
from app.services import tray as tray_service

router = APIRouter(tags=["RMM scripts"])

PERMISSION = "menu.rmm_scripts"
_AGENT_PUBLIC_FIELDS = ("id", "hostname", "os", "os_version", "arch", "agent_version", "shells", "last_seen_utc", "status", "thermal", "live_tools_supported")


def _assets_routes():
    from app.features.assets import routes

    return routes


async def _context(request: Request, *, write: bool = False, api: bool = False, asset_id: int | None = None):
    """Return ``(user, company, company_id, can_run)`` or a redirect / raise.

    Calls made from a device's page pass its ``asset_id`` so they resolve
    against the device's company even when another company is selected.
    """

    routes = _assets_routes()
    main_module = routes._main()
    user, membership, company, company_id, redirect = await routes._load_asset_context(
        request, PERMISSION, asset_id=asset_id
    )
    if redirect:
        if api:
            if user is None:
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="RMM scripts access required")
        return redirect
    can_run = bool(user.get("is_super_admin")) or main_module._membership_menu_can(
        user, membership, PERMISSION, write=True
    )
    if write and not can_run:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Permission to run scripts is required")
    return user, company, company_id, can_run


async def confirm_if_many(request: Request, devices: int) -> None:
    """Changing several devices at once needs the person to confirm it's them."""
    if devices > 1:
        await require_confirmation(request)


def _iso(value: Any) -> Any:
    return value.isoformat() if hasattr(value, "isoformat") else value


def _serialise(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {key: _iso(value) for key, value in row.items()}


def _script_summary(script: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": script["id"],
        "name": script["name"],
        "path": script["path"],
        "folder": script.get("folder") or "",
        # Common scripts run anywhere; company scripts only on that company's devices.
        "scope": "company" if script.get("company_id") is not None else "common",
        "language": script["language"],
        "language_label": parser.LANGUAGE_LABELS.get(script["language"], script["language"]),
        "description": script.get("description") or "",
        "parameter_count": len(script.get("parameters") or []),
        "env_count": len(script.get("env_vars") or []),
        "default_timeout_seconds": script.get("default_timeout_seconds") or 600,
        "default_queue_timeout_seconds": script.get("default_queue_timeout_seconds") or 0,
        "platforms": script.get("platforms", rmm_repo.default_script_platforms(script.get("language"))),
        "platform_labels": [rmm_scripts.SCRIPT_PLATFORMS.get(item, item) for item in script.get("platforms", rmm_repo.default_script_platforms(script.get("language")))],
        "allow_parallel": bool(script.get("allow_parallel")),
        "execution_mode": rmm_repo.script_execution_mode(script),
        "default_run_as": "user" if script.get("default_run_as") == "user" else "system",
        "is_default_offboarding": bool(script.get("is_default_offboarding")),
        "synced_at": _iso(script.get("synced_at")),
        "files": script.get("files") or [],
    }


def _group_scripts(scripts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for script in scripts:
        groups.setdefault(script.get("folder") or "", []).append(_script_summary(script))
    return [{"folder": folder, "scripts": groups[folder]} for folder in sorted(groups, key=str.casefold)]


def _script_tree(groups: list[dict[str, Any]]) -> dict[str, Any]:
    """Nest the folder groups into a tree for the page's folder navigation:
    ``Common/disk`` becomes ``Common`` > ``disk``. Each node has its ``name``,
    full ``path``, sub-``folders``, own ``scripts`` and the ``count`` of every
    script beneath it."""

    root: dict[str, Any] = {"name": "", "path": "", "folders": {}, "scripts": [], "count": 0}
    for group in groups:
        node = root
        node["count"] += len(group["scripts"])
        path = ""
        for part in (part for part in str(group["folder"] or "").split("/") if part):
            path = f"{path}/{part}" if path else part
            node = node["folders"].setdefault(
                part, {"name": part, "path": path, "folders": {}, "scripts": [], "count": 0}
            )
            node["count"] += len(group["scripts"])
        node["scripts"].extend(group["scripts"])

    def finish(node: dict[str, Any]) -> dict[str, Any]:
        node["folders"] = [finish(node["folders"][name]) for name in sorted(node["folders"], key=str.casefold)]
        return node

    return finish(root)


async def _attach_remote_sessions(runs: list[dict[str, Any]], providers: set[str]) -> None:
    """Give each remote control activation run its session, so the table can offer Connect."""

    run_ids = [int(run["id"]) for run in runs if run.get("run_source") == rmm_remote_control.RUN_SOURCE]
    sessions = await rmm_remote_control_repo.sessions_for_runs(run_ids)
    for run in runs:
        session = sessions.get(int(run["id"])) if run.get("run_source") == rmm_remote_control.RUN_SOURCE else None
        if session and session.get("provider") in providers:
            run["remote_session"] = {
                "id": int(session["id"]),
                "provider": session["provider"],
                "mode": session.get("mode") or "remote",
            }


async def asset_rmm_context(company_id: int, asset_id: int, *, can_run: bool) -> dict[str, Any]:
    """The asset page's Scripts card: the device's RMM agent and its script run history."""

    await rmm_repo.expire_stale_runs()
    agent = await rmm_repo.get_asset_agent(asset_id)
    if agent and agent.get("company_id") is not None and int(agent["company_id"]) != int(company_id):
        agent = None
    # Without an agent, technicians can push one through the device's tray app.
    deploy = _serialise(await rmm_agent_deploy.asset_deploy_state(asset_id, company_id))
    runs = [
        _serialise(run)
        for run in rmm_scripts.mark_run_next(
            await rmm_repo.list_runs(company_id=company_id, asset_id=asset_id, limit=rmm_repo.ASSET_RUN_HISTORY_LIMIT)
        )
    ]
    remote_control = await rmm_remote_control.enabled_providers(company_id) if can_run and agent else []
    if remote_control:
        await _attach_remote_sessions(runs, {item["provider"] for item in remote_control})
    # Shown in the RustDesk submenu, so only looked up when that is offered.
    rustdesk_action = None
    if any(item["provider"] == "rustdesk" for item in remote_control):
        rustdesk_action = await rmm_rustdesk_conversion.available_action(agent)
    return {
        "agent": _serialise({key: agent.get(key) for key in _AGENT_PUBLIC_FIELDS}) if agent else None,
        "deploy": deploy,
        "can_push_agent": bool(can_run and deploy and deploy.get("supported")),
        "install_history": [
            _serialise(attempt) for attempt in await rmm_agent_deploy.asset_install_history(asset_id, limit=10)
        ],
        "runs": runs,
        "runs_truncated": len(runs) >= rmm_repo.ASSET_RUN_HISTORY_LIMIT,
        "can_run": can_run,
        "agent_state": rmm_scripts.agent_state(agent),
        # RustDesk and MeshCentral are switched on through the agent, so they need one.
        "remote_control": remote_control,
        "command_languages": rmm_commands.languages_for(agent) if can_run and agent else [],
        "rustdesk_convert": rustdesk_action == "convert",
        "rustdesk_recheck": rustdesk_action == "recheck",
        "tray_repair": bool(can_run and rmm_tray_repair.supported(agent)),
        "uninstall": bool(can_run and rmm_agent_uninstall.supported(agent)),
        # Live tools need a connected agent that advertises support.
        "live_tools": bool(can_run and agent and agent.get("live_tools_supported")),
    }


async def company_agent_states(company_id: int) -> dict[int, str]:
    """``connected`` or ``offline`` for each of a company's assets with an RMM agent.

    Assets missing from the result have no agent installed."""

    agents = await rmm_repo.list_company_asset_agents(company_id)
    return {asset_id: rmm_scripts.agent_state(agent) for asset_id, agent in agents.items()}


async def company_agent_details(company_id: int) -> dict[int, dict[str, Any]]:
    """State, reported version and operating system of each of a company's assets
    with an RMM agent, plus the shells and tray repair the Assets list offers for it."""

    agents = await rmm_repo.list_company_asset_agents(company_id)
    return {
        asset_id: {
            "state": rmm_scripts.agent_list_state(
                agent, stale_after=timedelta(days=rmm_findings.STALE_AGENT_DAYS)
            ),
            "version": agent.get("agent_version"),
            "os": str(agent.get("os") or "").lower(),
            "command_languages": rmm_commands.languages_for(agent),
            "tray_repair": rmm_tray_repair.supported(agent),
            "uninstall": rmm_agent_uninstall.supported(agent),
            "agent_id": agent.get("id"),
        }
        for asset_id, agent in agents.items()
    }


async def _script_detail(script_id: int, company_id: int, *, is_super_admin: bool = False) -> dict[str, Any] | None:
    """Everything the Scripts page shows for one script, or None when the company cannot use it.

    Super admins see its runs and links across every company; others see
    those that reach the selected company's devices."""

    script = await rmm_repo.get_script(script_id, with_content=True)
    if not rmm_repo.script_available_to(script, company_id):
        return None
    usage_company = None if is_super_admin else company_id
    return {
        **_script_summary(script),
        "content": script.get("content") or "",
        "content_sha256": script.get("content_sha256") or "",
        "line_count": len((script.get("content") or "").splitlines()),
        "fields": rmm_scripts.script_fields(script),
        "source_url": await rmm_scripts.script_source_url(script),
        "ai": rmm_script_summary.summary_state(script),
        "review": rmm_script_review.review(script.get("content") or ""),
        "runs": [
            _serialise(run)
            for run in await rmm_repo.list_script_runs(script["id"], company_id=usage_company, limit=25)
        ],
        "usage": await rmm_script_usage.script_usage(
            script, company_id=usage_company, is_super_admin=is_super_admin
        ),
    }


@router.get("/rmm/scripts", response_class=HTMLResponse, summary="Browse RMM scripts and their runs")
async def scripts_page(request: Request, script: int | None = Query(default=None, ge=1)):
    context = await _context(request)
    if isinstance(context, RedirectResponse):
        return context
    user, company, company_id, can_run = context
    await rmm_repo.expire_stale_runs()
    scripts = await rmm_repo.list_scripts(company_id=company_id)
    agents = await rmm_repo.list_company_agents(company_id)
    runs = [
        _serialise(run)
        for run in rmm_scripts.mark_run_next(await rmm_repo.list_runs(company_id=company_id, limit=200))
    ]
    is_super_admin = bool(user.get("is_super_admin"))
    selected = await _script_detail(script, company_id, is_super_admin=is_super_admin) if script else None
    if selected:
        selected["result_rules"] = [
            {**rmm_script_result_rules.rule_summary(rule), "can_edit": can_run and rmm_script_result_rules.can_edit(
                rule, company_id=company_id, is_super_admin=is_super_admin)}
            for rule in await result_rules_repo.list_rules_for_company(company_id, script_id=selected["id"])
        ]
    groups = _group_scripts(scripts)
    gitea_ready = True
    gitea_message = ""
    gitea_url = ""
    try:
        settings = await gitea.load_settings()
        # Only technicians who can sign in to Gitea get the link.
        if await gitea_sign_in.access_level(user) != "none":
            gitea_url = gitea.repository_url(settings)
    except gitea.GiteaError as exc:
        gitea_ready = False
        gitea_message = str(exc)
    summary = {
        "scripts": len(scripts),
        "agents": len(agents),
        "running": sum(1 for run in runs if run["status"] in rmm_repo.ACTIVE_RUN_STATUSES),
        "failed": sum(1 for run in runs if run["status"] in {"failed", "timed_out", "expired", "aborted"}),
    }
    return await _assets_routes()._main()._render_template(
        "rmm/scripts.html",
        request,
        user,
        extra={
            "title": "Scripts",
            "script_platforms": rmm_scripts.SCRIPT_PLATFORMS,
            "company": company,
            "script_groups": groups,
            "script_tree": _script_tree(groups),
            "agents": [_serialise(agent) for agent in agents],
            "runs": runs,
            "summary": summary,
            "selected_script": selected,
            "script_not_found": bool(script) and selected is None,
            "can_run": can_run,
            "can_sync": bool(user.get("is_super_admin")),
            "can_edit_files": await gitea_sign_in.access_level(user) == "write",
            "is_super_admin": bool(user.get("is_super_admin")),
            "gitea_ready": gitea_ready,
            "gitea_message": gitea_message,
            "gitea_url": gitea_url,
        },
    )


@router.post("/rmm/scripts/sync", response_class=HTMLResponse, summary="Load scripts from Gitea")
async def sync_scripts(request: Request):
    context = await _context(request)
    if isinstance(context, RedirectResponse):
        return context
    user = context[0]
    if not user.get("is_super_admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Super admin privileges required")
    try:
        summary = await rmm_scripts.sync_from_gitea()
    except gitea.GiteaError as exc:
        return flash_redirect("/rmm/scripts", str(exc), "error")
    await audit_service.record(
        action="rmm.scripts.sync",
        request=request,
        user_id=user.get("id"),
        entity_type="rmm_script",
        metadata=summary.to_dict(),
    )
    return flash_redirect("/rmm/scripts", summary.message(), "warning" if summary.skipped else "success")


@router.get("/downloads", include_in_schema=False)
async def public_downloads() -> Response:
    """Public downloads are available without RMM permissions or sign-in."""
    try:
        settings = gitea.public_settings(await gitea.load_settings())
    except gitea.GiteaError as exc:
        raise HTTPException(status_code=503, detail="Public downloads are unavailable.") from exc
    return RedirectResponse(gitea.repository_url(settings), status_code=302, headers={"Cache-Control": "no-store"})


@router.get("/api/rmm/gitea/identity", include_in_schema=False)
async def gitea_identity(request: Request) -> Response:
    """Tell nginx who to sign in to Gitea as. Always 204: without the user
    headers Gitea shows its own sign-in page."""

    headers = {"Cache-Control": "no-store"}
    user = await get_optional_user(request)
    account = await gitea_sign_in.identity(user) if user else None
    if account:
        headers["X-MyPortal-Gitea-User"] = account.login
        if account.email:
            headers["X-MyPortal-Gitea-Email"] = account.email
        if account.full_name:
            headers["X-MyPortal-Gitea-Name"] = account.full_name
    return Response(status_code=204, headers=headers)


@router.post(
    gitea_webhooks.WEBHOOK_PATH,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Gitea push webhook",
    description=(
        "Called by Gitea when scripts or Private-Files change. The body must be "
        "signed in the X-Gitea-Signature header; MyPortal registers the hook itself."
    ),
)
async def gitea_push_webhook(request: Request) -> JSONResponse:
    body = await request.body()
    if len(body) > gitea_webhooks.MAX_PAYLOAD_BYTES:
        raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail="Payload too large")
    if not gitea_webhooks.signature_valid(body, request.headers.get(gitea_webhooks.SIGNATURE_HEADER)):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid signature")
    payload = gitea_webhooks.parse_payload(body)
    if payload is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid JSON payload")
    try:
        settings = await gitea.load_settings()
    except gitea.GiteaError:
        return JSONResponse({"status": "ignored", "reason": "Gitea is not configured"}, status_code=status.HTTP_202_ACCEPTED)
    target = gitea_webhooks.push_target(payload, settings)
    if target is None:
        return JSONResponse({"status": "ignored"}, status_code=status.HTTP_202_ACCEPTED)
    rmm_scripts.queue_push_sync(target)
    return JSONResponse({"status": "queued", "target": target}, status_code=status.HTTP_202_ACCEPTED)


@router.get("/api/rmm/scripts", summary="List RMM scripts")
async def list_scripts_api(request: Request, asset_id: int | None = Query(default=None, ge=1)):
    _user, _company, company_id, _can_run = await _context(request, api=True, asset_id=asset_id)
    scripts = await rmm_repo.list_scripts(company_id=company_id)
    if asset_id is not None:
        asset = await assets_repo.get_asset_by_id(asset_id)
        if not asset or int(asset.get("company_id") or 0) != company_id:
            raise HTTPException(status_code=404, detail="Device not found")
        agent = await rmm_repo.get_asset_agent(asset_id)
        if agent:
            if int(agent.get("company_id") or 0) != company_id:
                raise HTTPException(status_code=404, detail="Device not found")
            scripts = [script for script in scripts if not rmm_scripts.device_problem(script, agent)]
    default_id = await rmm_repo.default_offboarding_script_id(company_id)
    if default_id not in {int(script["id"]) for script in scripts}:
        default_id = None
    return {
        "scripts": [_script_summary(script) for script in scripts],
        # Preselected in the Uninstall agents dialog; technicians can change it.
        "default_offboarding_script_id": default_id,
    }


@router.get("/api/rmm/scripts/{script_id:int}", summary="Get a script, its fields and the variables techs can use")
async def get_script_api(script_id: int, request: Request, asset_id: int | None = Query(default=None, ge=1)):
    _user, _company, company_id, can_run = await _context(request, api=True, asset_id=asset_id)
    script = await rmm_repo.get_script(script_id, with_content=True)
    if not rmm_repo.script_available_to(script, company_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Script not found")
    agents = await rmm_repo.list_script_targets(company_id)
    return {
        "script": {**_script_summary(script), "content": script.get("content") or ""},
        "fields": rmm_scripts.script_fields(script),
        "variables": await rmm_scripts.available_variables(),
        "agents": [_serialise(agent) for agent in agents if not rmm_scripts.device_problem(script, agent)],
        "source_url": await rmm_scripts.script_source_url(script),
        "can_run": can_run,
    }


@router.post("/api/rmm/scripts/{script_id:int}/summary", summary="Generate the AI summary of a script")
async def summarise_script_api(script_id: int, request: Request):
    user, _company, company_id, _can_run = await _context(request, write=True, api=True)
    script = await rmm_repo.get_script(script_id, with_content=True)
    if not rmm_repo.script_available_to(script, company_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Script not found")
    try:
        state = await rmm_script_summary.generate_summary(script)
    except rmm_script_summary.SummaryUnavailable as exc:
        detail = rmm_script_summary.MESSAGES.get(exc.code, rmm_script_summary.MESSAGES["unusable"])
        return JSONResponse({"detail": detail}, status_code=status.HTTP_503_SERVICE_UNAVAILABLE)
    await audit_service.record(
        action="rmm.script.summarise",
        request=request,
        user_id=user.get("id"),
        entity_type="rmm_script",
        entity_id=script_id,
        metadata={"script": script["name"], "model": state["model"]},
    )
    return state


class ScriptDraftRequest(BaseModel):
    request: str = Field(min_length=10, max_length=2000)
    language: str = Field(max_length=16)


@router.post("/api/rmm/scripts/draft", summary="Draft a script from a description")
async def draft_script_api(payload: ScriptDraftRequest, request: Request):
    """A script to review and commit to Gitea. It is neither saved nor run."""

    user, _company, _company_id, _can_run = await _context(request, write=True, api=True)
    try:
        draft = await rmm_script_draft.write(payload.request, payload.language)
    except rmm_script_draft.DraftUnavailable as exc:
        detail = rmm_script_draft.MESSAGES.get(exc.code, rmm_script_draft.MESSAGES["unusable"])
        return JSONResponse({"detail": detail}, status_code=status.HTTP_503_SERVICE_UNAVAILABLE)
    await audit_service.record(
        action="rmm.script.draft", request=request, user_id=user.get("id"), entity_type="rmm_script",
        metadata={"name": draft["name"], "language": payload.language},
    )
    return draft


def _policy_timeout(raw: Any) -> int:
    try:
        minutes = int(str(raw))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Enter whole minutes, or 0 for forever") from None
    if minutes < 0 or minutes > rmm_scripts.MAX_QUEUE_TIMEOUT_SECONDS // 60:
        raise HTTPException(status_code=400, detail="Choose a valid timeout in minutes")
    return minutes * 60


@router.post("/rmm/scripts/{script_id:int}/queue-timeout", summary="Save a script's offline wait timeout")
async def update_script_queue_timeout(script_id: int, request: Request):
    user, _company, company_id, _can_run = await _context(request, api=True)
    if not user.get("is_super_admin"):
        raise HTTPException(status_code=403, detail="Super admin privileges required")
    script = await rmm_repo.get_script(script_id)
    if not rmm_repo.script_available_to(script, company_id):
        raise HTTPException(status_code=404, detail="Script not found")
    form = await request.form()
    seconds = _policy_timeout(form.get("queue_timeout_minutes"))
    await rmm_repo.set_script_queue_timeout(script_id, seconds)
    await audit_service.record(action="rmm.script.queue_timeout.update", request=request, user_id=user.get("id"),
                               entity_type="rmm_script", entity_id=script_id,
                               metadata={"queue_timeout_seconds": seconds})
    return flash_redirect(f"/rmm/scripts?script={script_id}", "Offline wait timeout saved.", "success")


class ScriptDefaultOffboardingRequest(BaseModel):
    is_default_offboarding: bool


async def _save_default_offboarding(request: Request, script_id: int, enabled: bool) -> None:
    user, _company, company_id, _can_run = await _context(request, api=True)
    if not user.get("is_super_admin"):
        raise HTTPException(status_code=403, detail="Super admin privileges required")
    script = await rmm_repo.get_script(script_id)
    if not rmm_repo.script_available_to(script, company_id):
        raise HTTPException(status_code=404, detail="Script not found")
    owner = script.get("company_id")
    await rmm_repo.set_default_offboarding_script(
        script_id, owner_company_id=int(owner) if owner is not None else None, enabled=enabled,
    )
    await audit_service.record(
        action="rmm.script.default_offboarding.update", request=request, user_id=user.get("id"),
        entity_type="rmm_script", entity_id=script_id, metadata={"is_default_offboarding": enabled},
    )


@router.put("/api/rmm/scripts/{script_id:int}/default-offboarding",
            summary="Set or clear a script as the default offboarding script for Uninstall agents")
async def update_script_default_offboarding_api(script_id: int, payload: ScriptDefaultOffboardingRequest, request: Request):
    await _save_default_offboarding(request, script_id, payload.is_default_offboarding)
    return {"is_default_offboarding": payload.is_default_offboarding}


@router.post("/rmm/scripts/{script_id:int}/default-offboarding", summary="Save whether a script is the default offboarding script")
async def update_script_default_offboarding(script_id: int, request: Request):
    form = await request.form()
    enabled = form.get("is_default_offboarding") == "on"
    await _save_default_offboarding(request, script_id, enabled)
    message = "Default offboarding script saved." if enabled else "No longer the default offboarding script."
    return flash_redirect(f"/rmm/scripts?script={script_id}", message, "success")


@router.post("/rmm/scripts/{script_id:int}/timeout", summary="Save a script's execution timeout")
async def update_script_timeout(script_id: int, request: Request):
    user, _company, company_id, _can_run = await _context(request, api=True)
    if not user.get("is_super_admin"):
        raise HTTPException(status_code=403, detail="Super admin privileges required")
    script = await rmm_repo.get_script(script_id)
    if not rmm_repo.script_available_to(script, company_id):
        raise HTTPException(status_code=404, detail="Script not found")
    form = await request.form()
    try:
        minutes = int(str(form.get("timeout_minutes")))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Enter whole minutes") from None
    if not 1 <= minutes <= rmm_scripts.MAX_TIMEOUT_SECONDS // 60:
        raise HTTPException(status_code=400, detail="Choose between 1 and 240 minutes")
    seconds = minutes * 60
    await rmm_repo.set_script_timeout(script_id, seconds)
    await audit_service.record(action="rmm.script.timeout.update", request=request, user_id=user.get("id"),
                               entity_type="rmm_script", entity_id=script_id,
                               metadata={"timeout_seconds": seconds})
    return flash_redirect(f"/rmm/scripts?script={script_id}", "Execution timeout saved.", "success")


@router.post("/rmm/scripts/{script_id:int}/platforms", summary="Save a script's allowed platforms")
async def update_script_platforms(script_id: int, request: Request):
    user, _company, company_id, _can_run = await _context(request, api=True)
    if not user.get("is_super_admin"):
        raise HTTPException(status_code=403, detail="Super admin privileges required")
    script = await rmm_repo.get_script(script_id)
    if not rmm_repo.script_available_to(script, company_id):
        raise HTTPException(status_code=404, detail="Script not found")
    form = await request.form()
    platforms = list(dict.fromkeys(str(item) for item in form.getlist("platforms")))
    if any(item not in rmm_scripts.SCRIPT_PLATFORMS for item in platforms):
        raise HTTPException(status_code=400, detail="Choose valid platforms")
    await rmm_repo.set_script_platforms(script_id, platforms)
    # Tray menus hide rmm_script items by platform; refresh devices' cached menus.
    await tray_service.broadcast_config_changed()
    await audit_service.record(action="rmm.script.platforms.update", request=request, user_id=user.get("id"),
                               entity_type="rmm_script", entity_id=script_id, metadata={"platforms": platforms})
    return flash_redirect(f"/rmm/scripts?script={script_id}", "Script platforms saved.", "success")


class ScriptExecutionRequest(BaseModel):
    # Keep the existing boolean API for clients using the first two modes.
    allow_parallel: bool | None = Field(default=None, strict=True)
    execution_mode: Literal["sequential", "parallel", "run_anyway"] | None = None

    @model_validator(mode="after")
    def validate_mode(self):
        if self.execution_mode is None and self.allow_parallel is None:
            raise ValueError("Choose an execution mode")
        if self.execution_mode is not None and self.allow_parallel is not None:
            if self.allow_parallel != (self.execution_mode == "parallel"):
                raise ValueError("Conflicting execution settings")
        return self

    @property
    def resolved_mode(self) -> str:
        return self.execution_mode or ("parallel" if self.allow_parallel else "sequential")


async def _save_script_execution(request: Request, script_id: int, execution_mode: str) -> None:
    user, _company, company_id, _can_run = await _context(request, api=True)
    if not user.get("is_super_admin"):
        raise HTTPException(status_code=403, detail="Super admin privileges required")
    script = await rmm_repo.get_script(script_id)
    if not rmm_repo.script_available_to(script, company_id):
        raise HTTPException(status_code=404, detail="Script not found")
    if execution_mode not in {"sequential", "parallel", "run_anyway"}:
        raise HTTPException(status_code=400, detail="Choose a valid execution mode")
    await rmm_repo.set_script_execution(script_id, execution_mode)
    await audit_service.record(
        action="rmm.script.execution.update", request=request, user_id=user.get("id"),
        entity_type="rmm_script", entity_id=script_id, metadata={"execution_mode": execution_mode},
    )


@router.put("/api/rmm/scripts/{script_id:int}/execution", summary="Set a script's execution mode")
async def update_script_execution_api(script_id: int, payload: ScriptExecutionRequest, request: Request):
    await _save_script_execution(request, script_id, payload.resolved_mode)
    return {"allow_parallel": payload.resolved_mode == "parallel", "execution_mode": payload.resolved_mode}


@router.post("/rmm/scripts/{script_id:int}/execution", summary="Save a script's execution mode")
async def update_script_execution(script_id: int, request: Request):
    form = await request.form()
    execution_mode = str(form.get("execution_mode") or ("parallel" if form.get("allow_parallel") == "on" else "sequential"))
    await _save_script_execution(request, script_id, execution_mode)
    return flash_redirect(f"/rmm/scripts?script={script_id}", "Script execution setting saved.", "success")


class ScriptRunAsRequest(BaseModel):
    run_as: Literal["system", "user"]


async def _save_script_run_as(request: Request, script_id: int, run_as: str) -> None:
    user, _company, company_id, _can_run = await _context(request, api=True)
    if not user.get("is_super_admin"):
        raise HTTPException(status_code=403, detail="Super admin privileges required")
    script = await rmm_repo.get_script(script_id)
    if not rmm_repo.script_available_to(script, company_id):
        raise HTTPException(status_code=404, detail="Script not found")
    if run_as not in rmm_scripts.RUN_AS_OPTIONS:
        raise HTTPException(status_code=400, detail="Choose System or Logged in user")
    await rmm_repo.set_script_run_as(script_id, run_as)
    await audit_service.record(
        action="rmm.script.run_as.update", request=request, user_id=user.get("id"),
        entity_type="rmm_script", entity_id=script_id, metadata={"run_as": run_as},
    )


@router.put("/api/rmm/scripts/{script_id:int}/run-as", summary="Set the account a script runs as by default")
async def update_script_run_as_api(script_id: int, payload: ScriptRunAsRequest, request: Request):
    await _save_script_run_as(request, script_id, payload.run_as)
    return {"default_run_as": payload.run_as}


@router.post("/rmm/scripts/{script_id:int}/run-as", summary="Save the account a script runs as by default")
async def update_script_run_as(script_id: int, request: Request):
    form = await request.form()
    await _save_script_run_as(request, script_id, str(form.get("run_as") or ""))
    return flash_redirect(f"/rmm/scripts?script={script_id}", "Default Run As saved.", "success")


@router.post("/rmm/scripts/{script_id:int}/settings", summary="Save a script's settings in one step")
async def update_script_settings(script_id: int, request: Request):
    """Save the script page's settings form: only changed values are written and audited."""
    user, _company, company_id, _can_run = await _context(request, api=True)
    if not user.get("is_super_admin"):
        raise HTTPException(status_code=403, detail="Super admin privileges required")
    script = await rmm_repo.get_script(script_id)
    if not rmm_repo.script_available_to(script, company_id):
        raise HTTPException(status_code=404, detail="Script not found")
    form = await request.form()

    # Validate every value before saving any, so a bad field changes nothing.
    try:
        timeout_minutes = int(str(form.get("timeout_minutes")))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Enter the execution timeout in whole minutes") from None
    if not 1 <= timeout_minutes <= rmm_scripts.MAX_TIMEOUT_SECONDS // 60:
        raise HTTPException(status_code=400, detail="Choose an execution timeout between 1 and 240 minutes")
    timeout_seconds = timeout_minutes * 60
    queue_seconds = _policy_timeout(form.get("queue_timeout_minutes"))
    platforms = list(dict.fromkeys(str(item) for item in form.getlist("platforms")))
    if any(item not in rmm_scripts.SCRIPT_PLATFORMS for item in platforms):
        raise HTTPException(status_code=400, detail="Choose valid platforms")
    execution_mode = str(form.get("execution_mode") or "")
    if execution_mode not in {"sequential", "parallel", "run_anyway"}:
        raise HTTPException(status_code=400, detail="Choose a valid execution mode")
    run_as = str(form.get("run_as") or "")
    if run_as not in rmm_scripts.RUN_AS_OPTIONS:
        raise HTTPException(status_code=400, detail="Choose System or Logged in user")
    is_default_offboarding = form.get("is_default_offboarding") == "on"

    async def audit(action: str, metadata: dict) -> None:
        await audit_service.record(action=action, request=request, user_id=user.get("id"),
                                   entity_type="rmm_script", entity_id=script_id, metadata=metadata)

    changed = False
    if timeout_seconds != script.get("default_timeout_seconds"):
        await rmm_repo.set_script_timeout(script_id, timeout_seconds)
        await audit("rmm.script.timeout.update", {"timeout_seconds": timeout_seconds})
        changed = True
    if queue_seconds != int(script.get("default_queue_timeout_seconds") or 0):
        await rmm_repo.set_script_queue_timeout(script_id, queue_seconds)
        await audit("rmm.script.queue_timeout.update", {"queue_timeout_seconds": queue_seconds})
        changed = True
    if set(platforms) != set(script.get("platforms") or []):
        await rmm_repo.set_script_platforms(script_id, platforms)
        # Tray menus hide rmm_script items by platform; refresh devices' cached menus.
        await tray_service.broadcast_config_changed()
        await audit("rmm.script.platforms.update", {"platforms": platforms})
        changed = True
    if execution_mode != script.get("execution_mode"):
        await rmm_repo.set_script_execution(script_id, execution_mode)
        await audit("rmm.script.execution.update", {"execution_mode": execution_mode})
        changed = True
    if run_as != script.get("default_run_as"):
        await rmm_repo.set_script_run_as(script_id, run_as)
        await audit("rmm.script.run_as.update", {"run_as": run_as})
        changed = True
    if is_default_offboarding != bool(script.get("is_default_offboarding")):
        owner = script.get("company_id")
        await rmm_repo.set_default_offboarding_script(
            script_id, owner_company_id=int(owner) if owner is not None else None, enabled=is_default_offboarding,
        )
        await audit("rmm.script.default_offboarding.update", {"is_default_offboarding": is_default_offboarding})
        changed = True
    message = "Script settings saved." if changed else "No changes to save."
    return flash_redirect(f"/rmm/scripts?script={script_id}", message, "success" if changed else "info")


async def _editable_script_files(request: Request, script_id: int) -> tuple[dict, dict, int]:
    user, _company, company_id, _can_run = await _context(request, api=True)
    if await gitea_sign_in.access_level(user) != "write":
        raise HTTPException(status_code=403, detail="Script editing write access is required")
    script = await rmm_repo.get_script(script_id, with_content=True)
    if not rmm_repo.script_available_to(script, company_id):
        raise HTTPException(status_code=404, detail="Script not found")
    return user, script, company_id


class ScriptFileAssociation(BaseModel):
    source_path: str = Field(min_length=1, max_length=1024)
    destination: str = Field(min_length=1, max_length=1024)


class ScriptFilesRequest(BaseModel):
    files: list[ScriptFileAssociation] = Field(default_factory=list, max_length=rmm_script_files.MAX_FILES)


@router.get("/api/rmm/scripts/{script_id:int}/files", summary="List associated and available Gitea files")
async def script_files_api(script_id: int, request: Request):
    _user, script, company_id = await _editable_script_files(request, script_id)
    try:
        available, warning = await rmm_script_files.file_choices(script, company_id)
    except gitea.GiteaError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {"files": script.get("files") or [], "available": available, "warning": warning}


# Fixed explanations keyed by ScriptFileError.code, so responses never echo exception text.
_SCRIPT_FILE_ERRORS = {
    "too_many": f"A script can have at most {rmm_script_files.MAX_FILES} files.",
    "source": "Choose a Private-Files file under Common or Companies.",
    "destination": (
        "Enter an absolute endpoint file path including the filename, such as C:\\Tools\\setup.exe or "
        "/opt/tools/setup.sh. Use a local drive rather than a network share, and avoid '..' and characters "
        "Windows does not allow in file names."
    ),
    "duplicate": "Another file of this script already uses that endpoint file path.",
    "unavailable": (
        "The file is missing from Private-Files or unavailable to this script. Company scripts use Common and "
        "their company's folder; Common scripts use Common and Companies/{company}/."
    ),
    "too_large": "The file is larger than 50 MB, the most a script file can be.",
}
_SCRIPT_FILE_SERVICE_ERROR = "Could not reach the Private-Files repository in Gitea. Try again shortly."


async def _save_script_files(
    request: Request, user: dict, script: dict, files: list[dict], *, changed: set[str] | None = None,
) -> list[dict]:
    validated = await rmm_script_files.validate_sources(script, files, changed=changed)
    await rmm_repo.set_script_files(int(script["id"]), validated)
    await audit_service.record(
        action="rmm.script.files.update", request=request, user_id=user.get("id"),
        entity_type="rmm_script", entity_id=script["id"], metadata={"files": validated},
    )
    return validated


@router.put("/api/rmm/scripts/{script_id:int}/files", summary="Set a script's Gitea files and endpoint paths")
async def update_script_files_api(script_id: int, payload: ScriptFilesRequest, request: Request):
    user, script, _company_id = await _editable_script_files(request, script_id)
    try:
        files = await _save_script_files(request, user, script, [item.model_dump() for item in payload.files])
    except rmm_script_files.ScriptFileError as exc:
        logger.warning("Script file association rejected", error=str(exc))
        raise HTTPException(status_code=400, detail=_SCRIPT_FILE_ERRORS.get(exc.code, "The script file is invalid.")) from exc
    except gitea.GiteaError as exc:
        logger.error("Gitea script file association failed", error=str(exc))
        raise HTTPException(status_code=503, detail=_SCRIPT_FILE_SERVICE_ERROR) from exc
    return {"files": files}


@router.post("/rmm/scripts/{script_id:int}/files", response_class=HTMLResponse, summary="Associate a Gitea file with a script")
async def add_script_file(script_id: int, request: Request):
    user, script, _company_id = await _editable_script_files(request, script_id)
    form = await request.form()
    files = list(script.get("files") or [])
    association = {"source_path": str(form.get("source_path") or ""), "destination": str(form.get("destination") or "")}
    if form.get("index") not in (None, ""):
        try:
            index = int(str(form["index"]))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid file association") from exc
        if index < 0 or index >= len(files):
            raise HTTPException(status_code=404, detail="File association not found")
        files[index] = association
    else:
        files.append(association)
    try:
        await _save_script_files(request, user, script, files, changed={association["source_path"].strip()})
    except rmm_script_files.ScriptFileError as exc:
        logger.warning("Script file association rejected", error=str(exc))
        message = _SCRIPT_FILE_ERRORS.get(exc.code, "Could not associate the file with the script.")
        status_code = 400
    except gitea.GiteaError as exc:
        logger.error("Gitea script file association failed", error=str(exc))
        message = _SCRIPT_FILE_SERVICE_ERROR
        status_code = 503
    else:
        if request.headers.get("Accept") == "application/json":
            return JSONResponse({"ok": True})
        return flash_redirect(f"/rmm/scripts?script={script_id}", "File associated with the script.", "success")
    if request.headers.get("Accept") == "application/json":
        return JSONResponse({"detail": message}, status_code=status_code)
    return flash_redirect(f"/rmm/scripts?script={script_id}", message, "error")


@router.post("/rmm/scripts/{script_id:int}/files/{index:int}/remove", response_class=HTMLResponse, summary="Remove a script file association")
async def remove_script_file(script_id: int, index: int, request: Request):
    user, script, _company_id = await _editable_script_files(request, script_id)
    files = list(script.get("files") or [])
    if index < 0 or index >= len(files):
        raise HTTPException(status_code=404, detail="File association not found")
    files.pop(index)
    # Removing a file must still work when Gitea or another associated file is unavailable.
    await rmm_repo.set_script_files(script_id, files)
    await audit_service.record(
        action="rmm.script.files.update", request=request, user_id=user.get("id"),
        entity_type="rmm_script", entity_id=script_id, metadata={"files": files},
    )
    return flash_redirect(f"/rmm/scripts?script={script_id}", "File association removed.", "success")


class RunRequest(BaseModel):
    asset_ids: list[int] = Field(default_factory=list, max_length=rmm_scripts.MAX_TARGETS_PER_RUN)
    values: dict[str, str] = Field(default_factory=dict)
    timeout_seconds: int | None = None
    queue_timeout_seconds: int | None = Field(default=None, ge=0, le=rmm_scripts.MAX_QUEUE_TIMEOUT_SECONDS)
    run_as: Literal["system", "user"] | None = None
    scheduled_for: datetime | None = Field(
        default=None,
        description="Run later: the ISO 8601 date and time to send the script to the devices. "
        "Times without an offset are UTC. Omit to run now.",
    )


@router.post("/api/rmm/scripts/{script_id:int}/runs", summary="Push a script to one or more devices")
async def run_script_api(
    script_id: int, payload: RunRequest, request: Request, asset_id: int | None = Query(default=None, ge=1),
):
    user, _company, company_id, _can_run = await _context(request, write=True, api=True, asset_id=asset_id)
    await confirm_if_many(request, len(set(payload.asset_ids)))
    try:
        result = await rmm_scripts.queue_runs(
            script_id=script_id,
            company_id=company_id,
            asset_ids=payload.asset_ids,
            submitted=payload.values,
            timeout_seconds=payload.timeout_seconds,
            queue_timeout_seconds=payload.queue_timeout_seconds,
            requested_by_user_id=user.get("id"),
            run_as=payload.run_as,
            scheduled_for=payload.scheduled_for,
        )
    except rmm_scripts.RunRequestError as exc:
        return JSONResponse({"detail": "Check the highlighted fields.", "errors": exc.errors}, status_code=400)
    if result["queued"]:
        await audit_service.record(
            action="rmm.script.run",
            request=request,
            user_id=user.get("id"),
            entity_type="rmm_script",
            entity_id=script_id,
            metadata={
                "script": result["script"]["name"],
                "company_id": company_id,
                "runs": [item["run_id"] for item in result["queued"]],
                "assets": [item["asset_id"] for item in result["queued"]],
                "run_as": result["run_as"],
                "scheduled_for": result["scheduled_for"],
            },
        )
    return result


async def _queue_checkin(asset_id: int, request: Request, user: dict[str, Any], company_id: int) -> int:
    agent = await rmm_repo.get_asset_agent(asset_id)
    if not agent or int(agent.get("company_id") or 0) != int(company_id):
        raise HTTPException(404, "No RMM agent is installed on this device.")
    run_id = await rmm_commands.queue_checkin({**agent, "asset_id": asset_id}, user.get("id"))
    from app.services import tray as tray_service
    from app.repositories import tray as tray_repo
    try:
        devices = await tray_repo.list_active_devices_by_asset_ids([asset_id])
        if device := devices.get(asset_id):
            await tray_service.dispatch_device_event(int(device["id"]), "checkin_now", initiated_by_user_id=user.get("id"))
    except Exception as exc:
        logger.warning("Tray check-in wakeup failed for asset {asset}: {error}", asset=asset_id, error=str(exc))
    await audit_service.record(action="rmm.checkin.queued", request=request, user_id=user.get("id"),
        entity_type="asset", entity_id=asset_id, metadata={"company_id": company_id, "run_id": run_id})
    return run_id


@router.post("/rmm/assets/{asset_id:int}/checkin", summary="Queue a one-off full agent check-in")
async def checkin_now(asset_id: int, request: Request):
    context = await _context(request, write=True, asset_id=asset_id)
    if isinstance(context, RedirectResponse):
        return context
    user, _company, company_id, _can_run = context
    run_id = await _queue_checkin(asset_id, request, user, company_id)
    return flash_redirect(f"/assets/{asset_id}#scripts", f"Full check-in queued as task #{run_id}. View its progress in run history. The normal reporting schedule is unchanged.", "success")


@router.post("/api/rmm/assets/{asset_id:int}/checkin", summary="Queue a one-off full agent check-in (JSON)")
async def checkin_now_api(asset_id: int, request: Request):
    user, _company, company_id, _can_run = await _context(request, write=True, api=True, asset_id=asset_id)
    run_id = await _queue_checkin(asset_id, request, user, company_id)
    return {"run_id": run_id}


class CommandRequest(BaseModel):
    language: Literal["powershell", "cmd", "bash", "zsh"]
    command: str = Field(max_length=rmm_commands.MAX_COMMAND_LENGTH)
    run_as: Literal["system", "user"] = "system"
    timeout_seconds: int | None = None


@router.post("/api/rmm/assets/{asset_id:int}/commands", summary="Run an ad hoc command on a device")
async def run_command_api(asset_id: int, payload: CommandRequest, request: Request):
    user, _company, company_id, _can_run = await _context(request, write=True, api=True, asset_id=asset_id)
    await require_confirmation(request)
    agent = await rmm_repo.get_asset_agent(asset_id)
    if not agent or int(agent.get("company_id") or 0) != int(company_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No RMM agent is installed on this device.")
    try:
        run_id = await rmm_commands.queue_command(
            agent={**agent, "company_id": int(company_id), "asset_id": asset_id},
            language=payload.language,
            command=payload.command,
            run_as=payload.run_as,
            timeout_seconds=payload.timeout_seconds,
            requested_by_user_id=user.get("id"),
        )
    except rmm_scripts.RunRequestError as exc:
        return JSONResponse({"detail": "; ".join(exc.errors.values()), "errors": exc.errors}, status_code=400)
    await audit_service.record(
        action="rmm.command.run",
        request=request,
        user_id=user.get("id"),
        entity_type="asset",
        entity_id=asset_id,
        metadata={
            "company_id": company_id, "run_id": run_id, "language": payload.language, "run_as": payload.run_as,
            "command": payload.command[: rmm_commands.SHOWN_COMMAND_LENGTH],
        },
    )
    return {"run_id": run_id}


@router.post("/api/rmm/assets/{asset_id:int}/tray-repair", summary="Repair the tray agent on a device through its RMM agent")
async def tray_repair_api(asset_id: int, request: Request):
    user, _company, company_id, _can_run = await _context(request, write=True, api=True, asset_id=asset_id)
    agent = await rmm_repo.get_asset_agent(asset_id)
    if not agent or int(agent.get("company_id") or 0) != int(company_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No RMM agent is installed on this device.")
    try:
        run_id = await rmm_tray_repair.queue_repair(
            agent={**agent, "company_id": int(company_id), "asset_id": asset_id},
            requested_by_user_id=user.get("id"),
        )
    except rmm_scripts.RunRequestError as exc:
        return JSONResponse({"detail": "; ".join(exc.errors.values()), "errors": exc.errors}, status_code=400)
    await audit_service.record(
        action="rmm.tray_repair.run",
        request=request,
        user_id=user.get("id"),
        entity_type="asset",
        entity_id=asset_id,
        metadata={"company_id": company_id, "run_id": run_id},
    )
    return {"run_id": run_id}


class UninstallRequest(BaseModel):
    offboarding_script_id: int | None = Field(default=None, ge=1)


@router.post("/api/rmm/assets/{asset_id:int}/uninstall", summary="Uninstall the tray and RMM agent from a device")
async def uninstall_agents_api(asset_id: int, payload: UninstallRequest, request: Request):
    user, _company, company_id, _can_run = await _context(request, write=True, api=True, asset_id=asset_id)
    if not user.get("is_super_admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Super admin privileges required")
    agent = await rmm_repo.get_asset_agent(asset_id)
    if not agent or int(agent.get("company_id") or 0) != int(company_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No RMM agent is installed on this device.")
    try:
        queued = await rmm_agent_uninstall.queue_uninstall(
            agent={**agent, "company_id": int(company_id), "asset_id": asset_id},
            requested_by_user_id=user.get("id"),
            offboarding_script_id=payload.offboarding_script_id,
        )
    except rmm_scripts.RunRequestError as exc:
        return JSONResponse({"detail": "; ".join(exc.errors.values()), "errors": exc.errors}, status_code=400)
    await audit_service.record(
        action="rmm.agent_uninstall.run",
        request=request,
        user_id=user.get("id"),
        entity_type="asset",
        entity_id=asset_id,
        metadata={
            "company_id": company_id, "run_id": queued["run_id"], "stage": queued["stage"],
            "offboarding_script_id": payload.offboarding_script_id,
        },
    )
    return queued


@router.get("/api/rmm/runs", summary="List script runs for the current company")
async def list_runs_api(
    request: Request,
    asset_id: int | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=rmm_repo.ASSET_RUN_HISTORY_LIMIT),
):
    _user, _company, company_id, _can_run = await _context(request, api=True, asset_id=asset_id)
    await rmm_repo.expire_stale_runs()
    runs = await rmm_repo.list_runs(company_id=company_id, asset_id=asset_id, limit=limit)
    return {"runs": [_serialise(run) for run in runs]}


async def _company_run(run_id: int, company_id: int) -> dict[str, Any]:
    run = await rmm_repo.get_run(run_id)
    if not run or int(run["company_id"]) != int(company_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found")
    return run


@router.get("/api/rmm/runs/{run_id:int}", summary="Get a script run with its output")
async def get_run_api(run_id: int, request: Request, asset_id: int | None = Query(default=None, ge=1)):
    _user, _company, company_id, _can_run = await _context(request, api=True, asset_id=asset_id)
    run = await _company_run(run_id, company_id)
    # Older agents and historical runs may contain redirected PowerShell XML.
    from app.services.rmm_output import readable_output

    for stream in ("stdout", "stderr"):
        run[stream] = readable_output(run.get(stream))
    return {"run": _serialise(run)}


@router.post("/api/rmm/runs/{run_id:int}/cancel", summary="Cancel a run the device has not collected yet")
async def cancel_run_api(run_id: int, request: Request, asset_id: int | None = Query(default=None, ge=1)):
    user, _company, company_id, _can_run = await _context(request, write=True, api=True, asset_id=asset_id)
    await _company_run(run_id, company_id)
    if not await rmm_repo.cancel_run(run_id):
        return JSONResponse({"detail": "The device has already collected this run."}, status_code=409)
    await rmm_automation.run_finished(run_id)
    await audit_service.record(
        action="rmm.script.cancel", request=request, user_id=user.get("id"), entity_type="rmm_script_run", entity_id=run_id,
    )
    return {"run": _serialise(await rmm_repo.get_run(run_id))}


@router.post(
    "/api/rmm/runs/{run_id:int}/run-next",
    summary="Run a queued script now or next",
    description=(
        "Moves a run the device has not collected yet to the front of its device's queue and drops any "
        "scheduled run-later time. It starts as soon as the device is free; a script already running on "
        "the device is not interrupted."
    ),
)
async def run_next_api(run_id: int, request: Request, asset_id: int | None = Query(default=None, ge=1)):
    user, _company, company_id, _can_run = await _context(request, write=True, api=True, asset_id=asset_id)
    run = await _company_run(run_id, company_id)
    if not await rmm_repo.run_next(run_id):
        return JSONResponse({"detail": "The device has already collected this run."}, status_code=409)
    if run.get("agent_id") is not None:
        rmm_scripts.notify_agent(int(run["agent_id"]))
    await audit_service.record(
        action="rmm.script.run_next", request=request, user_id=user.get("id"), entity_type="rmm_script_run",
        entity_id=run_id, metadata={"company_id": company_id, "was_scheduled_for": _iso(run.get("scheduled_for"))},
    )
    return {"run": _serialise(await rmm_repo.get_run(run_id))}


@router.post(
    "/api/rmm/runs/{run_id:int}/replay",
    summary="Retry a failed built-in run",
    description=(
        "Queues a failed, timed out, expired or aborted built-in run (a command, software deployment, patch, "
        "Windows Update or printer job, tray repair or agent uninstall) again with the values it was sent with. "
        "Each failure can be retried once, within 7 days. Saved scripts are retried through the run editor."
    ),
)
async def replay_run_api(run_id: int, request: Request, asset_id: int | None = Query(default=None, ge=1)):
    user, _company, company_id, _can_run = await _context(request, write=True, api=True, asset_id=asset_id)
    run = await _company_run(run_id, company_id)
    try:
        new_run_id = await rmm_scripts.retry_builtin_run(run, requested_by_user_id=user.get("id"))
    except rmm_scripts.RunRequestError as exc:
        return JSONResponse({"detail": "; ".join(exc.errors.values()), "errors": exc.errors}, status_code=409)
    await audit_service.record(
        action="rmm.script.retry", request=request, user_id=user.get("id"), entity_type="rmm_script_run",
        entity_id=new_run_id,
        metadata={"company_id": company_id, "retried_run_id": run_id, "run_source": run.get("run_source")},
    )
    return {"run": _serialise(await rmm_repo.get_run(new_run_id)), "retried_run_id": run_id}


@router.post("/api/rmm/runs/{run_id:int}/abort", summary="Abort a run, stopping the script if the device is running it")
async def abort_run_api(run_id: int, request: Request, asset_id: int | None = Query(default=None, ge=1)):
    user, _company, company_id, _can_run = await _context(request, write=True, api=True, asset_id=asset_id)
    run = await _company_run(run_id, company_id)
    # A run the device has not collected yet is simply cancelled.
    if run["status"] == "queued" and await rmm_repo.cancel_run(run_id):
        action = "rmm.script.cancel"
        await rmm_automation.run_finished(run_id)
    elif await rmm_scripts.abort_run(run, aborted_by=user.get("email")):
        action = "rmm.script.abort"
    else:
        return JSONResponse({"detail": "This run has already finished."}, status_code=409)
    await audit_service.record(
        action=action, request=request, user_id=user.get("id"), entity_type="rmm_script_run", entity_id=run_id,
    )
    return {"run": _serialise(await rmm_repo.get_run(run_id))}


# --------------------------------------------------------------------------- #
# Live tools (terminal, task manager, services, files, registry, disk usage,
# real-time CPU and memory) served by the agent, no RustDesk or MeshCentral.
# --------------------------------------------------------------------------- #


async def _live_agent(asset_id: int, company_id: int) -> dict[str, Any]:
    agent = await rmm_repo.get_asset_agent(asset_id)
    if not agent or int(agent.get("company_id") or 0) != int(company_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No RMM agent is installed on this device.")
    return agent


@router.get("/rmm/assets/{asset_id:int}/live", response_class=HTMLResponse, summary="Open the live tools page for a device")
async def live_tools_page(asset_id: int, request: Request):
    context = await _context(request, write=True, asset_id=asset_id)
    if isinstance(context, RedirectResponse):
        return context
    user, company, company_id, _can_run = context
    agent = await rmm_repo.get_asset_agent(asset_id)
    if agent and int(agent.get("company_id") or 0) != int(company_id):
        agent = None
    asset = await assets_repo.get_asset_by_id(asset_id)
    if not asset or int(asset.get("company_id") or 0) != int(company_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Asset not found")
    state = rmm_scripts.agent_state(agent)
    return await _assets_routes()._main()._render_template(
        "rmm/live_tools.html",
        request,
        user,
        extra={
            "title": "Live tools",
            "company": company,
            "asset": _serialise(asset),
            "asset_name": asset.get("name") or f"Asset {asset_id}",
            "agent_state": state,
            "agent_os": str((agent or {}).get("os") or "").lower(),
            "live_supported": bool(agent and agent.get("live_tools_supported")),
            "agent_version": (agent or {}).get("agent_version"),
            "recent_sessions": [
                _serialise(item) for item in await rmm_live_repo.recent_sessions(asset_id, limit=10)
            ],
            "is_super_admin": bool(user.get("is_super_admin")),
        },
    )


@router.post("/api/rmm/assets/{asset_id:int}/live-session", summary="Start a live tools session on a device")
async def start_live_session_api(asset_id: int, request: Request):
    user, _company, company_id, _can_run = await _context(request, write=True, api=True, asset_id=asset_id)
    await require_confirmation(request)
    agent = await _live_agent(asset_id, company_id)
    if rmm_scripts.agent_state(agent) != "connected":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="The RMM agent is not connected right now.")
    try:
        started = await rmm_live.start_session(
            agent={**agent, "company_id": int(company_id), "asset_id": asset_id},
            company_id=int(company_id),
            asset_id=asset_id,
            requested_by_user_id=user.get("id"),
        )
    except rmm_live.LiveToolsUnsupported as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    await audit_service.record(
        action="rmm.live.start",
        request=request,
        user_id=user.get("id"),
        entity_type="asset",
        entity_id=asset_id,
        metadata={"company_id": company_id, "session_id": started.session_id},
    )
    return {
        "session_id": started.session_id,
        "token": started.browser_token,
        "ws_url": f"/ws/rmm/live/{started.session_id}",
        "expires_at": started.expires_at.isoformat(),
    }


@router.post("/api/rmm/assets/{asset_id:int}/live-session/{session_id:int}/close", summary="Close a live tools session")
async def close_live_session_api(asset_id: int, session_id: int, request: Request):
    user, _company, company_id, _can_run = await _context(request, write=True, api=True, asset_id=asset_id)
    session = await rmm_live_repo.get_session(session_id)
    if not session or int(session.get("asset_id") or 0) != asset_id or int(session.get("company_id") or 0) != int(company_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found")
    await rmm_live.close_session(session_id, f"closed by {user.get('email') or 'technician'}")
    return {"ok": True}


# --------------------------------------------------------------------------- #
# Agent API
# --------------------------------------------------------------------------- #


def _bearer(request: Request) -> str:
    header = request.headers.get("Authorization", "")
    if header.lower().startswith("bearer "):
        return header.split(" ", 1)[1].strip()
    return ""


async def get_current_rmm_agent(request: Request) -> dict[str, Any]:
    agent = await rmm_scripts.authenticate_agent(_bearer(request))
    if not agent:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="RMM agent authentication failed")
    return agent


class TemperatureSensor(BaseModel):
    id: str = Field(min_length=1, max_length=255)
    name: str = Field(max_length=255)
    hardware: str = Field(max_length=255)
    celsius: float = Field(ge=-100, le=250, allow_inf_nan=False)


class ThermalSnapshot(BaseModel):
    collected_at: datetime
    status: Literal["available", "unavailable", "unsupported", "error"]
    sensors: list[TemperatureSensor] = Field(default_factory=list, max_length=256)


class AgentDetails(BaseModel):
    hostname: str | None = Field(default=None, max_length=255)
    os: str | None = Field(default=None, max_length=32)
    os_version: str | None = Field(default=None, max_length=128)
    arch: str | None = Field(default=None, max_length=32)
    agent_version: str | None = Field(default=None, max_length=32)
    shells: list[str] = Field(default_factory=list, max_length=16)
    script_files_supported: bool | None = None
    run_anyway_supported: bool | None = None
    run_as_user_supported: bool | None = None
    live_tools_supported: bool | None = None
    thermal: ThermalSnapshot | None = None


class AgentEnrolRequest(AgentDetails):
    agent_uid: str = Field(min_length=8, max_length=64)
    current_auth_token: str | None = Field(
        default=None,
        max_length=200,
        description="The agent's existing auth token, proving it is the agent being re-enrolled.",
    )
    public_key: str | None = Field(
        default=None,
        max_length=64,
        description="The agent's Ed25519 public key (32 bytes, base64).",
    )
    key_proof: str | None = Field(
        default=None,
        max_length=128,
        description="Signature by the agent's registered key over myportal-rmm-enrol-v1, the agent UID, "
        "the SHA-256 of current_auth_token and public_key. Needed to re-key an agent that is in use.",
    )


class AgentKeyRequest(BaseModel):
    public_key: str = Field(min_length=40, max_length=64, description="Ed25519 public key, base64")


@router.post("/api/rmm/agent/enrol", summary="Enrol the RMM agent installed with a tray device")
async def agent_enrol(payload: AgentEnrolRequest, request: Request, tray_device: dict = Depends(get_current_tray_device)):
    try:
        result = await rmm_scripts.enrol_agent(
            tray_device=tray_device,
            payload=payload.model_dump(),
            client_ip=get_client_ip(request, default=None),
        )
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    await audit_service.record(
        action="rmm.agent.enrol",
        request=request,
        entity_type="rmm_agent",
        entity_id=result["agent_id"],
        metadata={"tray_device_id": tray_device.get("id"), "company_id": tray_device.get("company_id")},
        actor="rmm-agent",
    )
    if result.pop("created", False):
        await rmm_automation.on_agent_enrolled(int(result["agent_id"]))
    return result


@router.post(
    "/api/rmm/agent/key",
    summary="Register the RMM agent's public key",
    responses={409: {"description": "A different key is already registered for this agent"}},
)
async def agent_register_key(payload: AgentKeyRequest, request: Request, agent: dict = Depends(get_current_rmm_agent)):
    """Register the Ed25519 public key of an agent enrolled by an older release.
    The first key is kept; re-enrolling the agent replaces it."""
    try:
        result = await rmm_agent_key.register(agent, payload.public_key)
    except PermissionError as exc:
        await audit_service.record(
            action="rmm.agent.key_conflict", request=request, entity_type="rmm_agent",
            entity_id=agent.get("id"), actor="rmm-agent",
        )
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    if result == "registered":
        await audit_service.record(
            action="rmm.agent.key_registered", request=request, entity_type="rmm_agent",
            entity_id=agent.get("id"), actor="rmm-agent",
        )
    return {"status": result}


@router.post("/api/rmm/agent/checkin", summary="Report RMM agent details")
async def agent_checkin(payload: AgentDetails, request: Request, agent: dict = Depends(get_current_rmm_agent)):
    await rmm_scripts.checkin(agent, payload.model_dump(), get_client_ip(request, default=None))
    return {"ok": True, "poll_wait_seconds": rmm_scripts.POLL_WAIT_SECONDS}


@router.get("/api/rmm/agent/jobs", summary="Collect queued script runs (long poll)")
async def agent_jobs(
    wait: int = Query(default=rmm_scripts.POLL_WAIT_SECONDS, ge=0, le=rmm_scripts.POLL_WAIT_SECONDS),
    executing: str | None = Query(default=None, max_length=16384, description="Comma-separated IDs of the runs the agent is executing"),
    agent: dict = Depends(get_current_rmm_agent),
):
    await rmm_scripts.heartbeat(agent)
    return await rmm_scripts.poll_jobs(agent, wait_seconds=wait, executing=rmm_scripts.parse_executing(executing))


@router.post("/api/rmm/agent/runs/{run_id:int}/started", summary="Mark a run as started")
async def agent_run_started(run_id: int, agent: dict = Depends(get_current_rmm_agent)):
    if not await rmm_scripts.mark_started(agent, run_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found")
    return {"ok": True}


@router.get("/api/rmm/agent/runs/{run_id:int}/files/{index:int}", summary="Download a file assigned to this agent's active run")
async def agent_script_file(run_id: int, index: int, agent: dict = Depends(get_current_rmm_agent)):
    try:
        downloaded = await rmm_script_files.download_file(agent, run_id, index)
    except (rmm_script_files.ScriptFileError, gitea.GiteaError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if downloaded is None:
        raise HTTPException(status_code=404, detail="Run file not found")
    raw, _filename = downloaded
    return Response(raw, media_type="application/octet-stream", headers={"Cache-Control": "no-store"})


class AgentCustomValue(BaseModel):
    scope: str = Field(max_length=16)
    name: str = Field(max_length=255)
    value: Any = None


class AgentOutput(BaseModel):
    stdout: str = Field(default="", max_length=2_000_000)
    stderr: str = Field(default="", max_length=2_000_000)


@router.post("/api/rmm/agent/runs/{run_id:int}/output", summary="Report a live output snapshot for an executing run")
async def agent_run_output(run_id: int, payload: AgentOutput, agent: dict = Depends(get_current_rmm_agent)):
    if not await rmm_scripts.record_output(agent, run_id, payload.model_dump()):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Active run not found")
    return {"ok": True}


class AgentResult(BaseModel):
    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    error: str | None = Field(default=None, max_length=4000)
    custom_values: list[AgentCustomValue] = Field(default_factory=list, max_length=rmm_scripts.MAX_CUSTOM_VALUES)


@router.post("/api/rmm/agent/runs/{run_id:int}/result", summary="Report a run's exit code, output and custom values")
async def agent_run_result(run_id: int, payload: AgentResult, agent: dict = Depends(get_current_rmm_agent)):
    result = await rmm_scripts.record_result(agent, run_id, payload.model_dump())
    if result is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found")
    await rmm_automation.run_finished(run_id)
    await rmm_checks.run_finished(run_id)
    await rmm_agent_uninstall.run_finished(run_id)
    await rmm_vulnerability_patching.run_finished(run_id)
    return result
