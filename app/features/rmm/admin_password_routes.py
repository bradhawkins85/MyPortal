"""Local administrator passwords (:mod:`app.services.rmm_admin_passwords`).

Technician side (company scoped, ``menu.rmm_scripts``):

* ``GET /rmm/admin-passwords`` the company's devices and when each password changes
* ``GET /api/rmm/admin-passwords`` the same as JSON, never with a password
* ``POST /rmm/assets/{id}/admin-password/change`` give one device a new password

Also needing write access to the credential vault (``menu.credentials``):

* ``POST /rmm/admin-passwords/settings`` which account to manage and when
* ``POST /rmm/admin-passwords/{id}/show`` and ``POST /api/rmm/admin-passwords/{id}/reveal``
  show one password, recorded in the audit log
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response, status
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, Field

from app.api.routes import vault as vault_routes
from app.repositories import rmm as rmm_repo
from app.security.flash import flash_redirect
from app.security.rate_limiter import SimpleRateLimiter
from app.services import audit as audit_service
from app.services import rmm_admin_passwords
from app.services.rmm_scripts import RunRequestError

from . import vault_access
from .inventory_routes import _company_agent
from .routes import _assets_routes, _context

router = APIRouter(tags=["RMM admin passwords"])

PAGE_PATH = "/rmm/admin-passwords"
SECTION = "admin-password"
_view_limiter = SimpleRateLimiter(20, 600, namespace="rmm-admin-password")


class AdminAccount(BaseModel):
    account_id: int | None = Field(description="Use this to reveal the password. Null when there isn't one yet.")
    asset_id: int | None
    device: str
    account: str | None = Field(description="The local account's name.")
    label: str = Field(description="How the device's password stands, such as Password set or Not confirmed.")
    problem: str | None
    managed: bool = Field(description="False for an account MyPortal managed under earlier settings.")
    can_show: bool
    changed_at: datetime | None
    change_after: datetime | None = Field(description="When the password changes next (UTC).")
    last_viewed_at: datetime | None


class AdminAccountList(BaseModel):
    enabled: bool
    accounts: list[AdminAccount]


class AdminPassword(BaseModel):
    account_id: int
    device: str
    account: str
    passwords: list[str] = Field(description="Usually one. More when the device didn't confirm its last change, so any may work.")
    confirmed: bool = Field(description="False when the device has never confirmed a password.")
    change_after: datetime | None


async def _reveal(request: Request, user: dict, company_id: int, account_id: int) -> dict[str, Any]:
    """Check permission, read the password and record who saw it."""

    await vault_access.require_view(request, user, company_id, _view_limiter)
    password = await rmm_admin_passwords.reveal(company_id, account_id, user_id=int(user["id"]))
    if password is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Password not found")
    await audit_service.record(
        action="rmm.admin_password.reveal", request=request, user_id=user["id"], entity_type="credential",
        entity_id=password["credential_id"],
        metadata={"company_id": company_id, "asset_id": password["asset_id"], "device": password["device"],
                  "account": password["account"]},
    )
    return password


@router.get(PAGE_PATH, response_class=HTMLResponse, summary="Local admin passwords")
async def admin_passwords_page(request: Request):
    context = await _context(request)
    if isinstance(context, RedirectResponse):
        return context
    user, company, company_id, can_run = context
    can_view = await vault_access.can_view(user, company_id)
    return await _assets_routes()._main()._render_template(
        "rmm/admin_passwords.html", request, user,
        extra={"title": "Admin passwords", "company": company, "can_view": can_view, "can_edit": can_run and can_view,
               "report": await rmm_admin_passwords.company_report(company_id),
               "change_days": rmm_admin_passwords.CHANGE_DAYS, "after_view_hours": rmm_admin_passwords.AFTER_VIEW_HOURS},
    )


@router.get("/api/rmm/admin-passwords", response_model=AdminAccountList, summary="Which devices have a managed admin password")
async def admin_passwords_api(request: Request) -> AdminAccountList:
    _user, _company, company_id, _can_run = await _context(request, api=True)
    report = await rmm_admin_passwords.company_report(company_id)
    return AdminAccountList(enabled=report["settings"]["is_enabled"], accounts=[AdminAccount.model_validate(
        {name: row[name] for name in AdminAccount.model_fields}) for row in report["rows"]])


@router.post(PAGE_PATH + "/settings", summary="Choose which admin account to manage and when its password changes")
async def save_settings(request: Request):
    context = await _context(request, write=True)
    if isinstance(context, RedirectResponse):
        return context
    user, _company, company_id, _can_run = context
    if await rmm_admin_passwords.vault_problem(company_id):
        return flash_redirect(PAGE_PATH, "Turn on the credential vault for this company first.", "error")
    await vault_routes._authorize(user, company_id, write=True)
    before = await rmm_admin_passwords.repo.get_settings(company_id)
    try:
        settings = rmm_admin_passwords.clean_settings(await request.form())
        await rmm_admin_passwords.save_settings(company_id, settings, user_id=user.get("id"))
    except ValueError as exc:
        return flash_redirect(PAGE_PATH, str(exc), "error")
    await audit_service.record(
        action="rmm.admin_passwords.configure", request=request, user_id=user.get("id"), entity_type="company",
        entity_id=company_id, before=before, after=settings,
    )
    message = "Settings saved."
    if settings["is_enabled"] and not before["is_enabled"]:
        message = "Admin passwords are on. Connected devices get their first password within a few minutes."
    elif before["is_enabled"] and not settings["is_enabled"]:
        message = "Admin passwords are off. Devices keep the last password they were given, and you can still look it up here."
    return flash_redirect(PAGE_PATH, message, "success")


@router.post(PAGE_PATH + "/{account_id:int}/show", response_class=HTMLResponse, summary="Show one admin password")
async def show_password(account_id: int, request: Request):
    context = await _context(request)
    if isinstance(context, RedirectResponse):
        return context
    user, company, company_id, _can_run = context
    response = await _assets_routes()._main()._render_template(
        "rmm/admin_password.html", request, user,
        extra={"title": "Admin password", "company": company, "item": await _reveal(request, user, company_id, account_id)},
    )
    vault_access.no_store(response)
    return response


@router.post("/api/rmm/admin-passwords/{account_id:int}/reveal", response_model=AdminPassword, summary="Reveal one admin password")
async def reveal_password_api(account_id: int, request: Request, response: Response) -> AdminPassword:
    user, _company, company_id, _can_run = await _context(request, api=True)
    item = await _reveal(request, user, company_id, account_id)
    vault_access.no_store(response)
    return AdminPassword.model_validate({name: item[name] for name in AdminPassword.model_fields})


async def asset_admin_password_context(user: dict, company_id: int, asset_id: int, *, can_run: bool) -> dict[str, Any] | None:
    """The asset page's Admin password section, or None when there's nothing to show."""

    agent = await rmm_repo.get_asset_agent(asset_id)
    if agent and agent.get("company_id") is not None and int(agent["company_id"]) != int(company_id):
        agent = None
    section = await rmm_admin_passwords.for_device(agent, company_id)
    if section is None:
        return None
    return {**section, "can_view": await vault_access.can_view(user, company_id),
            "can_run": can_run and section["active"] and agent.get("status") == "active"}


@router.post("/rmm/assets/{asset_id:int}/admin-password/change", summary="Give a device a new admin password now")
async def change_password(asset_id: int, request: Request):
    context = await _context(request, write=True, asset_id=asset_id)
    if isinstance(context, RedirectResponse):
        return context
    user, _company, company_id, _can_run = context
    back = f"/assets/{int(asset_id)}#{SECTION}"
    try:
        run_id = await rmm_admin_passwords.queue_change(await _company_agent(company_id, asset_id), user_id=user.get("id"))
    except RunRequestError as exc:
        return flash_redirect(back, " ".join(exc.errors.values()), "error")
    if run_id is None:
        return flash_redirect(back, "This device's password is already being changed.", "info")
    await audit_service.record(
        action="rmm.admin_password.rotate", request=request, user_id=user.get("id"), entity_type="asset",
        entity_id=asset_id, metadata={"run_id": run_id},
    )
    return flash_redirect(back, "The password changes when the device next checks in, usually within a few minutes.", "success")
