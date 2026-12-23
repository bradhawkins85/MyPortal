"""Scheduled and onboarding RMM scripts: page and APIs.

Company scoped like the Scripts page (``menu.rmm_scripts``; write access
changes schedules and onboarding). Onboarding steps belong to the company, or
(``scope="all"``) to every company: those run before each company's own steps
and use device rules such as "Company name is not …" to leave companies out.
Schedules and onboarding steps for every company are shown to everyone and
changed only by super admins.

* ``GET /rmm/automation`` schedules, onboarding steps and onboarding history
* ``/api/rmm/schedules`` create, edit, enable, run now and delete schedules;
  a schedule repeats on a cron expression, runs one time at a chosen date, or
  (``frequency="now"``) is saved and run straight away
* ``/api/rmm/onboarding/steps`` add, edit, reorder and remove onboarding steps
* ``/api/rmm/onboarding/runs`` start, view and cancel onboarding on a device
* the Chocolatey apps panel pushes installs and updates through
  ``POST /api/rmm/chocolatey/push`` (:mod:`app.features.rmm.patch_routes`)
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field

from app.repositories import rmm as rmm_repo
from app.repositories import rmm_automation as automation_repo
from app.security.action_confirmation import require_confirmation
from app.services import audit as audit_service
from app.services import rmm_automation as automation
from app.services import rmm_scripts
from app.services.rmm_scripts import RunRequestError

from .routes import _assets_routes, _context, _serialise

router = APIRouter(tags=["RMM automation"])

Scope = Literal["company", "all"]


def _scope_company(scope: str, company_id: int, user: dict[str, Any]) -> int | None:
    """``None`` for an every-company item, which only super admins may change."""

    if scope == "all":
        if not user.get("is_super_admin"):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only super admins can change items for every company")
        return None
    return int(company_id)


def _check_visible(item: dict[str, Any] | None, company_id: int, label: str) -> dict[str, Any]:
    if not item or (item.get("company_id") is not None and int(item["company_id"]) != int(company_id)):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"{label} not found")
    return item


def _check_writable(item: dict[str, Any], user: dict[str, Any]) -> None:
    if item.get("company_id") is None and not user.get("is_super_admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only super admins can change items for every company")


def _invalid(exc: RunRequestError) -> JSONResponse:
    return JSONResponse({"detail": "Check the highlighted fields.", "errors": exc.errors}, status_code=400)


def _schedule_public(schedule: dict[str, Any]) -> dict[str, Any]:
    public = {key: value for key, value in schedule.items() if key != "entries_encrypted"}
    public["scope"] = "all" if schedule.get("company_id") is None else "company"
    public["frequency"] = "once" if schedule.get("run_once_at") else "recurring"
    public["run_once_local"] = automation.run_once_local(schedule.get("run_once_at"), str(schedule.get("timezone") or "UTC"))
    return _serialise(public) or {}


def _step_public(step: dict[str, Any]) -> dict[str, Any]:
    return _serialise({key: value for key, value in step.items() if key != "entries_encrypted"}) or {}


def _step_view(step: dict[str, Any], names: dict[int, str]) -> dict[str, Any]:
    return {
        **_step_public(step),
        "name": automation.step_name(step),
        "tag_names": [names[tag_id] for tag_id in step.get("tag_ids") or [] if tag_id in names],
    }


async def _editable(item: dict[str, Any]) -> dict[str, str]:
    if item.get("script_id") is None:
        return {}
    script = await rmm_repo.get_script(int(item["script_id"]))
    if not script:
        return {}
    return automation.editable_values(script, automation.decrypt_entries(item.get("entries_encrypted")))


@router.get("/rmm/automation", response_class=HTMLResponse, summary="Scheduled and onboarding scripts")
async def automation_page(request: Request):
    context = await _context(request)
    if isinstance(context, RedirectResponse):
        return context
    user, company, company_id, can_run = context
    await rmm_repo.expire_stale_runs()
    schedules = await automation_repo.list_schedules(company_id=company_id)
    agents = await rmm_repo.list_company_agents(company_id)
    names = await automation.tag_names()
    return await _assets_routes()._main()._render_template(
        "rmm/automation.html",
        request,
        user,
        extra={
            "title": "Script automation",
            "company": company,
            "schedules": [_schedule_public(item) for item in schedules],
            "steps": [_step_view(step, names) for step in await automation_repo.list_steps(company_id=company_id)],
            "global_steps": [_step_view(step, names) for step in await automation_repo.list_steps(company_id=None)],
            "onboarding_runs": [_serialise(run) for run in await automation_repo.list_onboarding_runs(company_id=company_id)],
            "agents": [_serialise(agent) for agent in agents],
            "windows_agents": [_serialise(agent) for agent in agents if str(agent.get("os") or "").lower() == "windows"],
            "tags": [{"id": tag_id, "name": name} for tag_id, name in names.items()],
            "can_run": can_run,
            "is_super_admin": bool(user.get("is_super_admin")),
            "default_timezone": automation.default_timezone(),
        },
    )


# --------------------------------------------------------------------------- #
# Schedules
# --------------------------------------------------------------------------- #


class ScheduleRequest(BaseModel):
    name: str = Field(default="", max_length=255)
    scope: Scope = "company"
    script_id: int
    frequency: Literal["recurring", "once", "now"] = "recurring"
    cron: str = Field(default="", max_length=128)
    run_once_at: str | None = Field(default=None, max_length=64)
    timezone: str = Field(default="", max_length=64)
    target_mode: str = Field(default="all", max_length=16)
    target_rules: dict[str, Any] | None = None
    asset_ids: list[int] = Field(default_factory=list, max_length=automation.MAX_SCHEDULE_ASSETS)
    tag_ids: list[int] = Field(default_factory=list, max_length=automation.MAX_SCHEDULE_TAGS)
    values: dict[str, str] = Field(default_factory=dict)
    timeout_seconds: int | None = None
    queue_timeout_seconds: int | None = Field(default=None, ge=0, le=rmm_scripts.MAX_QUEUE_TIMEOUT_SECONDS)
    run_as: Literal["system", "user"] | None = None
    enabled: bool = True


@router.get("/api/rmm/schedules/preview", summary="Next times a schedule runs")
async def schedule_preview(
    request: Request,
    cron: str = Query(default="", max_length=128),
    timezone: str = Query(default="", max_length=64),
    run_once_at: str = Query(default="", max_length=64),
):
    """Next three cron times, or for a one-time schedule (``run_once_at``) that time if it is still ahead."""

    await _context(request, api=True)
    try:
        tz_name = automation.validate_timezone(timezone)
        if run_once_at:
            once = automation.parse_run_once(run_once_at, tz_name)
            times = [once] if automation.schedule_next_run({"run_once_at": once}) else []
        else:
            times = automation.next_runs(automation.validate_cron(cron), tz_name, count=3)
    except RunRequestError as exc:
        return _invalid(exc)
    return {"timezone": tz_name, "next_runs": [value.isoformat() for value in times]}


@router.get("/api/rmm/schedules/{schedule_id:int}", summary="Get a schedule and its saved values")
async def get_schedule_api(schedule_id: int, request: Request):
    _user, _company, company_id, _can_run = await _context(request, api=True)
    schedule = _check_visible(await automation_repo.get_schedule(schedule_id, with_secrets=True), company_id, "Schedule")
    return {"schedule": {**_schedule_public(schedule), "values": await _editable(schedule)}}


async def _confirm_schedule(request: Request, schedule: Mapping[str, Any]) -> None:
    """A schedule that can reach several devices needs the person to confirm it's them."""
    one_device = (
        schedule.get("target_mode") == "assets"
        and schedule.get("target_rules") is None
        and len(set(schedule.get("asset_ids") or [])) <= 1
    )
    if not one_device:
        await require_confirmation(request)


async def _save_schedule(request: Request, payload: ScheduleRequest, schedule_id: int | None):
    user, _company, company_id, _can_run = await _context(request, write=True, api=True)
    if schedule_id is not None:
        existing = _check_visible(await automation_repo.get_schedule(schedule_id), company_id, "Schedule")
        _check_writable(existing, user)
    scope_company = _scope_company(payload.scope, company_id, user)
    if payload.enabled or payload.frequency == "now":
        await _confirm_schedule(request, payload.model_dump())
    try:
        saved_id = await automation.save_schedule(
            schedule_id=schedule_id, company_id=scope_company, payload=payload.model_dump(), user_id=user.get("id"),
        )
    except RunRequestError as exc:
        return _invalid(exc)
    await audit_service.record(
        action="rmm.schedule.create" if schedule_id is None else "rmm.schedule.update",
        request=request, user_id=user.get("id"), entity_type="rmm_schedule", entity_id=saved_id,
        metadata={"name": payload.name, "script_id": payload.script_id, "frequency": payload.frequency,
                  "cron": payload.cron, "run_once_at": payload.run_once_at, "company_id": scope_company,
                  "run_as": payload.run_as},
    )
    response: dict[str, Any] = {}
    if payload.frequency == "now":
        result = await automation.run_schedule(saved_id, requested_by_user_id=user.get("id"))
        await audit_service.record(
            action="rmm.schedule.run", request=request, user_id=user.get("id"), entity_type="rmm_schedule",
            entity_id=saved_id, metadata={"runs": [item["run_id"] for item in result["queued"]]},
        )
        response = {"summary": result["summary"], "queued": len(result["queued"]), "problems": result["problems"]}
    return {**response, "schedule": _schedule_public(await automation_repo.get_schedule(saved_id) or {})}


@router.post("/api/rmm/schedules", summary="Create a schedule")
async def create_schedule_api(payload: ScheduleRequest, request: Request):
    return await _save_schedule(request, payload, None)


@router.put("/api/rmm/schedules/{schedule_id:int}", summary="Update a schedule")
async def update_schedule_api(schedule_id: int, payload: ScheduleRequest, request: Request):
    return await _save_schedule(request, payload, schedule_id)


class EnabledRequest(BaseModel):
    enabled: bool


async def _writable_schedule(request: Request, schedule_id: int):
    user, _company, company_id, _can_run = await _context(request, write=True, api=True)
    schedule = _check_visible(await automation_repo.get_schedule(schedule_id), company_id, "Schedule")
    _check_writable(schedule, user)
    return user, schedule


@router.post("/api/rmm/schedules/{schedule_id:int}/enabled", summary="Turn a schedule on or off")
async def schedule_enabled_api(schedule_id: int, payload: EnabledRequest, request: Request):
    user, schedule = await _writable_schedule(request, schedule_id)
    if payload.enabled:
        await _confirm_schedule(request, schedule)
    try:
        await automation.set_schedule_enabled(schedule, payload.enabled)
    except RunRequestError as exc:
        return JSONResponse({"detail": next(iter(exc.errors.values())), "errors": exc.errors}, status_code=400)
    await audit_service.record(
        action="rmm.schedule.enable" if payload.enabled else "rmm.schedule.disable",
        request=request, user_id=user.get("id"), entity_type="rmm_schedule", entity_id=schedule_id,
    )
    return {"schedule": _schedule_public(await automation_repo.get_schedule(schedule_id) or {})}


@router.post("/api/rmm/schedules/{schedule_id:int}/run", summary="Run a schedule now")
async def schedule_run_now_api(schedule_id: int, request: Request):
    user, schedule = await _writable_schedule(request, schedule_id)
    await _confirm_schedule(request, schedule)
    result = await automation.run_schedule(schedule_id, requested_by_user_id=user.get("id"))
    await audit_service.record(
        action="rmm.schedule.run", request=request, user_id=user.get("id"), entity_type="rmm_schedule",
        entity_id=schedule_id, metadata={"runs": [item["run_id"] for item in result["queued"]]},
    )
    return {"summary": result["summary"], "queued": len(result["queued"]), "problems": result["problems"]}


@router.delete("/api/rmm/schedules/{schedule_id:int}", summary="Delete a schedule")
async def delete_schedule_api(schedule_id: int, request: Request):
    user, schedule = await _writable_schedule(request, schedule_id)
    await automation_repo.delete_schedule(schedule_id)
    await audit_service.record(
        action="rmm.schedule.delete", request=request, user_id=user.get("id"), entity_type="rmm_schedule",
        entity_id=schedule_id, metadata={"name": schedule.get("name")},
    )
    return {"ok": True}


# --------------------------------------------------------------------------- #
# Onboarding steps
# --------------------------------------------------------------------------- #


class StepRequest(BaseModel):
    kind: Literal["script", "chocolatey"] = "script"
    scope: Scope = "company"
    target_mode: str = Field(default="tags", max_length=16)
    target_rules: dict[str, Any] | None = None
    script_id: int | None = None
    package_ids: list[str] = Field(default_factory=list, max_length=50)
    package_version: str | None = Field(default=None, max_length=64,
                                        description="Optional Chocolatey version for a step with one package.")
    tag_ids: list[int] = Field(default_factory=list, max_length=automation.MAX_SCHEDULE_TAGS)
    values: dict[str, str] = Field(default_factory=dict)
    timeout_seconds: int | None = None
    queue_timeout_seconds: int | None = Field(default=None, ge=0, le=rmm_scripts.MAX_QUEUE_TIMEOUT_SECONDS)
    run_as: Literal["system", "user"] | None = None
    continue_on_failure: bool = False
    skip_existing_assets: bool = False


class OrderRequest(BaseModel):
    step_ids: list[int] = Field(default_factory=list, max_length=500)
    scope: Scope = "company"


@router.get("/api/rmm/onboarding/steps/{step_id:int}", summary="Get an onboarding step and its saved values")
async def get_step_api(step_id: int, request: Request):
    _user, _company, company_id, _can_run = await _context(request, api=True)
    step = _check_visible(await automation_repo.get_step(step_id, with_secrets=True), company_id, "Step")
    return {"step": {**_step_public(step), "values": await _editable(step)}}


async def _save_step(request: Request, payload: StepRequest, step_id: int | None):
    user, _company, company_id, _can_run = await _context(request, write=True, api=True)
    scope_company = _scope_company(payload.scope, company_id, user)
    if step_id is not None:
        existing = _check_visible(await automation_repo.get_step(step_id), company_id, "Step")
        _check_writable(existing, user)
        # A step keeps its scope; the editor does not move it between lists.
        scope_company = None if existing.get("company_id") is None else int(company_id)
    # A step runs on every new device it matches.
    await require_confirmation(request)
    try:
        saved_id = await automation.save_step(
            step_id=step_id, company_id=scope_company, payload=payload.model_dump(), user_id=user.get("id"),
        )
    except RunRequestError as exc:
        return _invalid(exc)
    await audit_service.record(
        action="rmm.onboarding.step.create" if step_id is None else "rmm.onboarding.step.update",
        request=request, user_id=user.get("id"), entity_type="rmm_onboarding_step", entity_id=saved_id,
        metadata={"script_id": payload.script_id, "package_ids": payload.package_ids,
                  "package_version": payload.package_version, "company_id": scope_company,
                  "tag_ids": payload.tag_ids, "run_as": payload.run_as,
                  "skip_existing_assets": payload.skip_existing_assets},
    )
    return {"step": _step_public(await automation_repo.get_step(saved_id) or {})}


@router.post("/api/rmm/onboarding/steps", summary="Add an onboarding step")
async def create_step_api(payload: StepRequest, request: Request):
    return await _save_step(request, payload, None)


@router.put("/api/rmm/onboarding/steps/{step_id:int}", summary="Update an onboarding step")
async def update_step_api(step_id: int, payload: StepRequest, request: Request):
    return await _save_step(request, payload, step_id)


@router.delete("/api/rmm/onboarding/steps/{step_id:int}", summary="Remove an onboarding step")
async def delete_step_api(step_id: int, request: Request):
    user, _company, company_id, _can_run = await _context(request, write=True, api=True)
    step = _check_visible(await automation_repo.get_step(step_id), company_id, "Step")
    _check_writable(step, user)
    await automation_repo.delete_step(step_id)
    await audit_service.record(
        action="rmm.onboarding.step.delete", request=request, user_id=user.get("id"),
        entity_type="rmm_onboarding_step", entity_id=step_id, metadata={"script": automation.step_name(step)},
    )
    return {"ok": True}


@router.post("/api/rmm/onboarding/steps/order", summary="Reorder onboarding steps")
async def reorder_steps_api(payload: OrderRequest, request: Request):
    user, _company, company_id, _can_run = await _context(request, write=True, api=True)
    scope_company = _scope_company(payload.scope, company_id, user)
    try:
        await automation.reorder_steps(scope_company, payload.step_ids)
    except RunRequestError as exc:
        return JSONResponse({"detail": next(iter(exc.errors.values()))}, status_code=409)
    await audit_service.record(
        action="rmm.onboarding.reorder", request=request, user_id=user.get("id"),
        entity_type="rmm_onboarding_step", metadata={"company_id": scope_company, "order": payload.step_ids},
    )
    return {"ok": True}


# --------------------------------------------------------------------------- #
# Onboarding runs
# --------------------------------------------------------------------------- #


class StartOnboardingRequest(BaseModel):
    agent_id: int


async def _company_onboarding(onboarding_id: int, company_id: int) -> dict[str, Any]:
    onboarding = await automation_repo.get_onboarding_run(onboarding_id)
    if not onboarding or int(onboarding["company_id"]) != int(company_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Onboarding run not found")
    return onboarding


@router.post("/api/rmm/onboarding/runs", summary="Run the onboarding scripts on a device")
async def start_onboarding_api(payload: StartOnboardingRequest, request: Request):
    user, _company, company_id, _can_run = await _context(request, write=True, api=True)
    agent = await rmm_repo.get_agent(payload.agent_id)
    if not agent or agent.get("status") != "active" or int(agent.get("company_id") or 0) != int(company_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Device not found")
    try:
        onboarding_id = await automation.start_onboarding(agent, started_by_user_id=user.get("id"))
    except ValueError:
        return JSONResponse({"detail": "Onboarding is already running on this device."}, status_code=409)
    if onboarding_id is None:
        return JSONResponse({"detail": "Add onboarding steps first."}, status_code=400)
    await audit_service.record(
        action="rmm.onboarding.start", request=request, user_id=user.get("id"),
        entity_type="rmm_onboarding_run", entity_id=onboarding_id, metadata={"agent_id": payload.agent_id},
    )
    return {"onboarding": _serialise(await automation_repo.get_onboarding_run(onboarding_id))}


@router.get("/api/rmm/onboarding/runs/{onboarding_id:int}", summary="Get an onboarding run and its steps")
async def get_onboarding_api(onboarding_id: int, request: Request):
    _user, _company, company_id, _can_run = await _context(request, api=True)
    await automation.advance_onboarding(onboarding_id)
    return {"onboarding": _serialise(await _company_onboarding(onboarding_id, company_id))}


@router.post("/api/rmm/onboarding/runs/{onboarding_id:int}/cancel", summary="Stop an onboarding run")
async def cancel_onboarding_api(onboarding_id: int, request: Request):
    user, _company, company_id, _can_run = await _context(request, write=True, api=True)
    onboarding = await _company_onboarding(onboarding_id, company_id)
    if not await automation.cancel_onboarding(onboarding):
        return JSONResponse({"detail": "This onboarding run has already finished."}, status_code=409)
    await audit_service.record(
        action="rmm.onboarding.cancel", request=request, user_id=user.get("id"),
        entity_type="rmm_onboarding_run", entity_id=onboarding_id,
    )
    return {"onboarding": _serialise(await automation_repo.get_onboarding_run(onboarding_id))}

