"""Backup jobs the RMM agent finds on a device (:mod:`app.services.rmm_backups`).

* ``GET /api/rmm/assets/{id}/backups`` the device's jobs and how each last ran
* ``POST /rmm/assets/{id}/backups/check`` and ``POST /api/rmm/assets/{id}/backups/check``
  check them now instead of waiting for the hourly check

The jobs themselves are managed in Backup history (:mod:`app.features.backups`).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

from app.repositories import rmm as rmm_repo
from app.security.flash import flash_redirect
from app.services import audit as audit_service
from app.services import rmm_backups
from app.services.rmm_scripts import RunRequestError

from .inventory_routes import _company_agent
from .routes import _context

router = APIRouter(tags=["RMM backups"])


class DeviceBackup(BaseModel):
    id: int = Field(description="The job in Backup history.")
    name: str
    product: str
    type: str | None
    is_active: bool = Field(description="False when the job is disabled in MyPortal.")
    last_run_at: datetime | None = Field(description="When the last run finished, in UTC.")
    status: Literal["pass", "warn", "fail"] | None = Field(description="How the last run ended. Null when it hasn't run.")
    message: str | None
    note: str | None = Field(description="The job's state on the device, such as running, turned off or no longer there.")


class DeviceBackups(BaseModel):
    checked_at: datetime | None = Field(description="When the device last answered a check, in UTC.")
    problems: list[str] = Field(description="Why the last check, or part of it, didn't work.")
    pending: bool = Field(description="True while a check is waiting for the device.")
    jobs: list[DeviceBackup]
    archived: int = Field(default=0, description="How many of the device's jobs are archived, so not listed.")


class BackupCheckQueued(BaseModel):
    run_id: int | None = Field(description="The queued run, or null when a check was already waiting.")


async def asset_backups_context(company_id: int, asset_id: int, *, can_run: bool) -> dict[str, Any] | None:
    """The asset page's Backups section, or None when the device's backups aren't checked."""

    agent = await rmm_repo.get_asset_agent(asset_id)
    if not agent or agent.get("company_id") is None or int(agent["company_id"]) != int(company_id):
        return None
    section = await rmm_backups.for_device(agent)
    return {**section, "can_run": can_run} if section else None


async def _check(request: Request, user: dict, company_id: int, asset_id: int) -> int | None:
    run_id = await rmm_backups.queue_scan(await _company_agent(company_id, asset_id), user_id=user.get("id"))
    if run_id:
        await audit_service.record(
            action="rmm.backups.check", request=request, user_id=user.get("id"), entity_type="asset", entity_id=asset_id,
            metadata={"run_id": run_id, "company_id": company_id},
        )
    return run_id


@router.get("/api/rmm/assets/{asset_id:int}/backups", response_model=DeviceBackups, summary="A device's backup jobs")
async def device_backups(asset_id: int, request: Request) -> DeviceBackups:
    _user, _company, company_id, _can_run = await _context(request, api=True, asset_id=asset_id)
    section = await rmm_backups.for_device(await _company_agent(company_id, asset_id))
    if section is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "This device's backups aren't checked")
    return DeviceBackups.model_validate(section)


@router.post("/api/rmm/assets/{asset_id:int}/backups/check", response_model=BackupCheckQueued,
             status_code=status.HTTP_202_ACCEPTED, summary="Check a device's backups now")
async def check_backups_api(asset_id: int, request: Request) -> BackupCheckQueued:
    user, _company, company_id, _can_run = await _context(request, write=True, api=True, asset_id=asset_id)
    try:
        return BackupCheckQueued(run_id=await _check(request, user, company_id, asset_id))
    except RunRequestError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, " ".join(exc.errors.values())) from exc


@router.post("/rmm/assets/{asset_id:int}/backups/check", summary="Check a device's backups now")
async def check_backups(asset_id: int, request: Request):
    context = await _context(request, write=True, asset_id=asset_id)
    if isinstance(context, RedirectResponse):
        return context
    user, _company, company_id, _can_run = context
    destination = f"/assets/{asset_id}#backups"
    try:
        run_id = await _check(request, user, company_id, asset_id)
    except RunRequestError as exc:
        return flash_redirect(destination, " ".join(exc.errors.values()), "error")
    if run_id is None:
        return flash_redirect(destination, "A backup check is already waiting for this device.", "info")
    return flash_redirect(destination, "Backup check queued. Reload this page in a minute to see the result.", "success")
