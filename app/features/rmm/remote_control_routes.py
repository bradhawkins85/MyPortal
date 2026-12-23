"""Remote control through RustDesk and MeshCentral (:mod:`app.services.rmm_remote_control`).

* ``GET /rmm/remote-control`` and ``POST /rmm/remote-control/{provider}``
  each provider's activation script and connection settings (super admin)
* ``GET /rmm/remote-control/rustdesk-installs`` RustDesk installs by version,
  legacy or Chocolatey, and ``POST /rmm/remote-control/rustdesk-installs/convert``
  to move the chosen devices to Chocolatey now (super admin)
* ``POST /api/rmm/assets/{id}/remote-control`` run the activation script on a
  device (``menu.rmm_scripts`` with write access for the device's company, so
  it works from a ticket whatever company the technician has selected); for
  MeshCentral, ``open_url`` is where MeshCentral opens while the script runs
* ``GET /api/rmm/remote-sessions/{id}`` the session's progress and, once the
  script has reported back, its launch link (the technician who started it)
* ``POST /api/rmm/assets/{id}/rustdesk-convert`` move one device to Chocolatey
  now, from the RustDesk menu on its asset page

Agent side (``Authorization: Bearer`` token):

* ``GET /api/rmm/agent/rustdesk/idle-config`` how many minutes RustDesk may
  run with no one connected before the agent stops it (``RUSTDESK_IDLE_STOP_MINUTES``)
* ``POST /api/rmm/agent/rustdesk/idle-stop`` the agent stopped (or failed to
  stop) an idle RustDesk service; recorded in the audit log against the asset
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field

from app.repositories import assets as assets_repo
from app.repositories import rmm as rmm_repo
from app.repositories import rmm_remote_control as remote_repo
from app.repositories import rmm_rustdesk_conversions as conversions_repo
from app.security.flash import flash_redirect
from app.services import audit as audit_service
from app.services import rmm_remote_control as remote_control
from app.services import rmm_rustdesk_conversion as rustdesk_conversion
from app.services import rmm_scripts

from .routes import PERMISSION, _assets_routes, _context, confirm_if_many, get_current_rmm_agent

router = APIRouter(tags=["RMM remote control"])

SETTINGS_PATH = "/rmm/remote-control"
INSTALLS_PATH = SETTINGS_PATH + "/rustdesk-installs"


async def _super_admin_context(request: Request):
    context = await _context(request)
    if isinstance(context, RedirectResponse):
        return context
    if not context[0].get("is_super_admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Super admin privileges required")
    return context


@router.get(SETTINGS_PATH, response_class=HTMLResponse, summary="Remote control settings")
async def settings_page(request: Request):
    context = await _super_admin_context(request)
    if isinstance(context, RedirectResponse):
        return context
    user = context[0]
    # Activation scripts run on every company's devices, so only Common scripts are offered.
    scripts = [script for script in await rmm_repo.list_scripts() if script.get("company_id") is None]
    return await _assets_routes()._main()._render_template(
        "rmm/remote_control.html",
        request,
        user,
        extra={
            "title": "Remote control",
            "providers": await remote_control.load_settings(),
            "rustdesk_env": remote_control.rustdesk_environment(),
            "mesh_env": remote_control.meshcentral_environment(),
            "scripts": [{"id": script["id"], "name": script["name"], "path": script["path"]} for script in scripts],
            "variables": await rmm_scripts.available_variables(),
        },
    )


@router.get(INSTALLS_PATH, response_class=HTMLResponse, summary="RustDesk installations")
async def installs_page(request: Request):
    context = await _super_admin_context(request)
    if isinstance(context, RedirectResponse):
        return context
    return await _assets_routes()._main()._render_template(
        "rmm/rustdesk_installs.html",
        request,
        context[0],
        extra={
            "title": "RustDesk installations",
            "report": await rustdesk_conversion.list_installations(),
            "blocked_reason": rustdesk_conversion.conversion_blocked_reason(),
        },
    )


@router.post(INSTALLS_PATH + "/convert", response_class=HTMLResponse, summary="Convert RustDesk installs to Chocolatey")
async def convert_installs(request: Request):
    context = await _super_admin_context(request)
    if isinstance(context, RedirectResponse):
        return context
    user = context[0]
    blocked = rustdesk_conversion.conversion_blocked_reason()
    if blocked:
        return flash_redirect(INSTALLS_PATH, blocked, "error")
    form = await request.form()
    agent_ids = []
    for value in form.getlist("agent_id"):
        try:
            agent_ids.append(int(str(value)))
        except ValueError:
            continue
    if not agent_ids:
        return flash_redirect(INSTALLS_PATH, "Choose at least one device to convert.", "error")
    await confirm_if_many(request, len(set(agent_ids)))
    result = await rustdesk_conversion.convert_now(agent_ids)
    await audit_service.record(
        action="rmm.remote_control.rustdesk_convert",
        request=request,
        user_id=user.get("id"),
        entity_type="rmm_rustdesk_conversion",
        metadata={"queued": result["queued"], "skipped": result["skipped"]},
    )
    queued, skipped = len(result["queued"]), len(result["skipped"])
    if not queued:
        return flash_redirect(INSTALLS_PATH, "No device could be converted: only active Windows devices that are not already being converted or checked can be.", "error")
    message = f"Converting or rechecking {queued} device{'' if queued == 1 else 's'}. Healthy Chocolatey installs are left as they are. Each waits behind the scripts already queued on it; devices with a RustDesk session open are tried again later."
    if skipped:
        message += f" {skipped} skipped: not an active Windows device, or already being converted or checked."
    return flash_redirect(INSTALLS_PATH, message, "success")


@router.post(SETTINGS_PATH + "/{provider}", response_class=HTMLResponse, summary="Save a remote control provider")
async def save_settings(provider: str, request: Request):
    context = await _super_admin_context(request)
    if isinstance(context, RedirectResponse):
        return context
    user = context[0]
    form = await request.form()
    try:
        await remote_control.save_settings(provider, dict(form), user_id=user.get("id"))
    except remote_control.RemoteControlError as exc:
        return flash_redirect(SETTINGS_PATH, exc.message, "error")
    await audit_service.record(
        action="rmm.remote_control.settings",
        request=request,
        user_id=user.get("id"),
        entity_type="rmm_remote_control",
        metadata={"provider": provider, "enabled": str(form.get("is_enabled") or "") != ""},
    )
    return flash_redirect(SETTINGS_PATH, f"{remote_control.PROVIDER_LABELS[provider]} settings saved.", "success")


async def _can_connect(request: Request, user: dict, company_id: int) -> bool:
    main_module = _assets_routes()._main()
    if user.get("is_super_admin"):
        return True
    membership = await main_module._get_effective_company_membership(request, int(user["id"]), int(company_id))
    return main_module._membership_menu_can(user, membership, PERMISSION, write=True)


async def _company_user(request: Request, company_id: int) -> dict:
    """The signed-in technician, when they may run scripts for ``company_id``."""

    user, redirect = await _assets_routes()._main()._require_authenticated_user(request)
    if redirect or not user:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
    if not await _can_connect(request, user, company_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Permission to run scripts is required")
    return user


async def providers_for_company(request: Request, user: dict, company_id: int | None) -> list[dict]:
    """Remote control buttons to show for a company's assets (the ticket page)."""

    main_module = _assets_routes()._main()
    if company_id is None or not main_module._feature_pack_available("rmm"):
        return []
    if not await _can_connect(request, user, int(company_id)):
        return []
    return await remote_control.enabled_providers(int(company_id))


class StartRequest(BaseModel):
    provider: Literal["rustdesk", "meshcentral"]
    mode: Literal["remote", "remote_prompt", "file_transfer", "terminal", "registry"] = "remote"


@router.post("/api/rmm/assets/{asset_id:int}/remote-control", summary="Switch on remote control for a device")
async def start_session(asset_id: int, payload: StartRequest, request: Request):
    asset = await assets_repo.get_asset_by_id(asset_id)
    if not asset or asset.get("company_id") is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Asset not found")
    company_id = int(asset["company_id"])
    user = await _company_user(request, company_id)
    try:
        session = await remote_control.start(
            provider=payload.provider,
            company_id=company_id,
            asset_id=asset_id,
            user_id=user.get("id"),
            mode=payload.mode,
        )
    except remote_control.RemoteControlError as exc:
        return JSONResponse({"detail": exc.message}, status_code=400)
    await audit_service.record(
        action="rmm.remote_control.start",
        request=request,
        user_id=user.get("id"),
        entity_type="asset",
        entity_id=asset_id,
        metadata={"provider": payload.provider, "mode": payload.mode, "session_id": session["id"], "run_id": session.get("run_id")},
    )
    return {"session": session}


@router.post("/api/rmm/assets/{asset_id:int}/rustdesk-convert", summary="Move a device's RustDesk install to Chocolatey")
async def convert_asset_rustdesk(asset_id: int, request: Request):
    """Run the built-in RustDesk to Chocolatey script on a device.

    On a device already marked as Chocolatey this is a recheck: a healthy
    install is left as it is and one marked by mistake is converted.

    The run waits behind the device's other scripts. ``run_id`` is null when it
    could not be queued, such as while a RustDesk session is open; ``message``
    then says why, and the conversion is tried again later.
    """

    user, _company, company_id, _can_run = await _context(request, write=True, api=True, asset_id=asset_id)
    agent = await rmm_repo.get_asset_agent(asset_id)
    if not agent or int(agent.get("company_id") or 0) != int(company_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No RMM agent is installed on this device.")
    blocked = rustdesk_conversion.conversion_blocked_reason()
    if blocked:
        return JSONResponse({"detail": blocked}, status_code=400)
    agent_id = int(agent["id"])
    action = await rustdesk_conversion.available_action(agent)
    queued = action and (await rustdesk_conversion.convert_now([agent_id]))["queued"]
    if not queued:
        return JSONResponse(
            {"detail": "RustDesk on this device is already being converted or checked, or is not installed."},
            status_code=400,
        )
    state = await conversions_repo.get(agent_id) or {}
    run_id = int(state["last_run_id"]) if state.get("status") == "running" and state.get("last_run_id") else None
    await audit_service.record(
        action="rmm.remote_control.rustdesk_convert",
        request=request,
        user_id=user.get("id"),
        entity_type="asset",
        entity_id=asset_id,
        metadata={"company_id": company_id, "run_id": run_id, "recheck": action == "recheck"},
    )
    message = None if run_id else (state.get("last_error") or "The conversion could not start yet; it is tried again later.")
    return {"run_id": run_id, "message": message}


@router.get("/api/rmm/remote-sessions/{session_id:int}", summary="Check a remote control session")
async def get_session(session_id: int, request: Request):
    stored = await remote_repo.get_session(session_id)
    if not stored:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found")
    user = await _company_user(request, int(stored["company_id"]))
    session = await remote_control.session_status(
        session_id,
        company_id=int(stored["company_id"]),
        user_id=user.get("id"),
        is_super_admin=bool(user.get("is_super_admin")),
    )
    if session is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found")
    return JSONResponse({"session": session}, headers={"Cache-Control": "no-store"})


class RustDeskIdleStop(BaseModel):
    idle_minutes: int = Field(ge=0, le=10_000_000)
    stopped: bool
    password_replaced: bool = False
    error: str = Field(default="", max_length=500)


@router.get("/api/rmm/agent/rustdesk/idle-config", summary="When the RMM agent should stop an idle RustDesk service")
async def agent_rustdesk_idle_config(agent: dict = Depends(get_current_rmm_agent)):
    return remote_control.agent_rustdesk_idle_config()


@router.post("/api/rmm/agent/rustdesk/idle-stop", summary="Report that the RMM agent stopped an idle RustDesk service")
async def agent_rustdesk_idle_stop(payload: RustDeskIdleStop, request: Request, agent: dict = Depends(get_current_rmm_agent)):
    asset_id = agent.get("asset_id")
    await audit_service.record(
        action="rmm.remote_control.rustdesk_idle_stop" if payload.stopped else "rmm.remote_control.rustdesk_idle_stop_failed",
        request=request,
        entity_type="asset" if asset_id is not None else "rmm_agent",
        entity_id=int(asset_id) if asset_id is not None else agent.get("id"),
        metadata={
            "agent_id": agent.get("id"),
            "company_id": agent.get("company_id"),
            "idle_minutes": payload.idle_minutes,
            "password_replaced": payload.password_replaced,
            "error": payload.error,
        },
        actor="rmm-agent",
    )
    return {"status": "recorded"}
