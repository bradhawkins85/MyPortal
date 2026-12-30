"""BitLocker recovery keys (:mod:`app.services.rmm_recovery_keys`).

Technician side (company scoped, ``menu.rmm_scripts``):

* ``GET /rmm/recovery-keys`` the company's drives and which have a saved key
* ``GET /api/rmm/recovery-keys`` the same as JSON, never with a key
* ``POST /rmm/assets/{id}/recovery-keys/scan`` ask one device for a new scan

Also needing write access to the credential vault (``menu.credentials``):

* ``POST /rmm/recovery-keys/settings`` start or stop saving a company's keys
* ``POST /rmm/recovery-keys/{id}/show`` and ``POST /api/rmm/recovery-keys/{id}/reveal``
  show one key, recorded in the audit log
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request, Response, status
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, Field

from app.api.routes import vault as vault_routes
from app.repositories import rmm as rmm_repo
from app.security.flash import flash_redirect
from app.security.rate_limiter import SimpleRateLimiter
from app.services import audit as audit_service
from app.services import rmm_recovery_keys
from app.services.rmm_scripts import RunRequestError

from .inventory_routes import _company_agent
from .routes import _assets_routes, _context

router = APIRouter(tags=["RMM recovery keys"])

PAGE_PATH = "/rmm/recovery-keys"
SECTION = "recovery-keys"
_view_limiter = SimpleRateLimiter(20, 600, namespace="rmm-recovery-key")


class RecoveryDrive(BaseModel):
    asset_id: int | None = Field(description="The device's asset, when it is linked to one.")
    device: str
    drive: str
    status: Literal["saved", "unsaved", "missing", "paused", "off", "old"] = Field(
        description="missing: encrypted without a recovery key. paused: encrypted but BitLocker protection is off. "
                    "off: not encrypted. old: the key is no longer on the device.")
    key_id: int | None = Field(description="Use this to reveal the key. Null when there's no saved key.")
    protector_id: str | None = Field(description="The recovery key ID shown on the device's recovery screen.")
    saved_at: datetime | None
    last_viewed_at: datetime | None


class RecoveryKeyList(BaseModel):
    enabled: bool
    drives: list[RecoveryDrive]


class RecoveryKey(BaseModel):
    key_id: int
    device: str
    drive: str
    protector_id: str
    is_current: bool
    key: str = Field(description="The 48-digit BitLocker recovery key.")


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"


async def _can_view(user: dict, company_id: int) -> bool:
    try:
        await vault_routes._authorize(user, company_id, write=True)
    except HTTPException:
        return False
    return True


async def _reveal(request: Request, user: dict, company_id: int, key_id: int) -> dict[str, Any]:
    """Check permission, read the key and record who saw it."""

    await vault_routes._authorize(user, company_id, write=True)
    vault_routes._deny_impersonation(request)
    allowed, retry_after = await _view_limiter.check(str(user["id"]))
    if not allowed:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "You've viewed a lot of recovery keys. Try again in a few minutes.",
                            headers={"Retry-After": str(int(retry_after or 60))})
    key = await rmm_recovery_keys.reveal(company_id, key_id, user_id=int(user["id"]))
    if key is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Recovery key not found")
    await audit_service.record(
        action="rmm.recovery_key.reveal", request=request, user_id=user["id"], entity_type="credential",
        entity_id=key["credential_id"],
        metadata={"company_id": company_id, "asset_id": key["asset_id"], "device": key["device"], "drive": key["drive"],
                  "protector_id": key["protector_id"]},
    )
    return key


@router.get(PAGE_PATH, response_class=HTMLResponse, summary="BitLocker recovery keys")
async def recovery_keys_page(request: Request):
    context = await _context(request)
    if isinstance(context, RedirectResponse):
        return context
    user, company, company_id, can_run = context
    return await _assets_routes()._main()._render_template(
        "rmm/recovery_keys.html", request, user,
        extra={"title": "Recovery keys", "company": company, "can_view": await _can_view(user, company_id),
               "can_run": can_run, "report": await rmm_recovery_keys.company_report(company_id)},
    )


@router.get("/api/rmm/recovery-keys", response_model=RecoveryKeyList, summary="Which drives have a saved recovery key")
async def recovery_keys_api(request: Request) -> RecoveryKeyList:
    _user, _company, company_id, _can_run = await _context(request, api=True)
    report = await rmm_recovery_keys.company_report(company_id)
    return RecoveryKeyList(enabled=report["enabled"], drives=[RecoveryDrive.model_validate(
        {name: row[name] for name in RecoveryDrive.model_fields}) for row in report["rows"]])


@router.post(PAGE_PATH + "/settings", summary="Start or stop saving a company's recovery keys")
async def save_settings(request: Request):
    context = await _context(request, write=True)
    if isinstance(context, RedirectResponse):
        return context
    user, _company, company_id, _can_run = context
    enabled = str((await request.form()).get("enabled") or "") == "1"
    if enabled:
        if await rmm_recovery_keys.vault_problem(company_id):
            return flash_redirect(PAGE_PATH, "Turn on the credential vault for this company first.", "error")
        await vault_routes._authorize(user, company_id, write=True)
    before = await rmm_recovery_keys.repo.is_enabled(company_id)
    await rmm_recovery_keys.set_enabled(company_id, enabled, user_id=user.get("id"))
    await audit_service.record(
        action="rmm.recovery_keys.configure", request=request, user_id=user.get("id"), entity_type="company",
        entity_id=company_id, before={"enabled": before}, after={"enabled": enabled},
    )
    message = ("MyPortal is now saving recovery keys. Connected devices are scanned within a few minutes." if enabled
               else "MyPortal has stopped saving new recovery keys. The saved ones are still here.")
    return flash_redirect(PAGE_PATH, message, "success")


@router.post(PAGE_PATH + "/{key_id:int}/show", response_class=HTMLResponse, summary="Show one recovery key")
async def show_key(key_id: int, request: Request):
    context = await _context(request)
    if isinstance(context, RedirectResponse):
        return context
    user, company, company_id, _can_run = context
    response = await _assets_routes()._main()._render_template(
        "rmm/recovery_key.html", request, user,
        extra={"title": "Recovery key", "company": company, "key": await _reveal(request, user, company_id, key_id)},
    )
    _no_store(response)
    return response


@router.post("/api/rmm/recovery-keys/{key_id:int}/reveal", response_model=RecoveryKey, summary="Reveal one recovery key")
async def reveal_key_api(key_id: int, request: Request, response: Response) -> RecoveryKey:
    user, _company, company_id, _can_run = await _context(request, api=True)
    key = await _reveal(request, user, company_id, key_id)
    _no_store(response)
    return RecoveryKey.model_validate({name: key[name] for name in RecoveryKey.model_fields})


async def asset_recovery_keys_context(user: dict, company_id: int, asset_id: int, *, can_run: bool) -> dict[str, Any] | None:
    """The asset page's Recovery keys section, or None when there's nothing to show."""

    agent = await rmm_repo.get_asset_agent(asset_id)
    if agent and agent.get("company_id") is not None and int(agent["company_id"]) != int(company_id):
        agent = None
    section = await rmm_recovery_keys.for_device(agent, company_id)
    if section is None:
        return None
    return {**section, "can_view": await _can_view(user, company_id),
            "can_run": can_run and section["active"] and agent.get("status") == "active"}


@router.post("/rmm/assets/{asset_id:int}/recovery-keys/scan", summary="Ask a device for its drives and recovery keys")
async def scan_device(asset_id: int, request: Request):
    context = await _context(request, write=True, asset_id=asset_id)
    if isinstance(context, RedirectResponse):
        return context
    user, _company, company_id, _can_run = context
    back = f"/assets/{int(asset_id)}#{SECTION}"
    try:
        run_id = await rmm_recovery_keys.queue_scan(await _company_agent(company_id, asset_id), user_id=user.get("id"))
    except RunRequestError as exc:
        return flash_redirect(back, " ".join(exc.errors.values()), "error")
    if run_id is None:
        return flash_redirect(back, "A scan is already waiting for this device.", "info")
    await audit_service.record(
        action="rmm.recovery_keys.scan", request=request, user_id=user.get("id"), entity_type="asset",
        entity_id=asset_id, metadata={"run_id": run_id},
    )
    return flash_redirect(back, "Scan queued. This list updates when the device reports back, usually within a few minutes.",
                          "success")
