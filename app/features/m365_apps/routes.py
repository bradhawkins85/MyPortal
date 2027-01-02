"""The selected company's Microsoft 365 apps: page and API.

Read access views the apps; write access also starts checks and changes what
happens when a new app is found.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from functools import lru_cache
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, Field

from app.repositories import m365_apps as repo
from app.security.flash import flash_redirect
from app.services import audit as audit_service
from app.services import company_access
from app.services import m365_apps as service

router = APIRouter(tags=["Microsoft 365 apps"])

PAGE_PATH = service.PAGE_PATH
API_PATH = "/api/m365/apps"
PERMISSION = "menu.m365.apps"
CHECK_TIMEOUT_SECONDS = 300
RECENT = timedelta(days=30)

STATE_PROBLEMS = {
    service.BLOCKED: "MyPortal isn't allowed to list this tenant's apps. The connection needs the Application.Read.All permission.",
    service.FAILED: "The last check didn't finish. It is tried again automatically.",
    service.DISCONNECTED: "MyPortal couldn't sign in to this tenant. Check the Office 365 connection.",
}


@lru_cache(maxsize=1)
def _main():
    from app import main

    return main


async def _context(
    request: Request, *, write: bool = False, api: bool = False
) -> tuple[dict[str, Any], int, bool] | RedirectResponse:
    main = _main()
    user, redirect = await main._require_authenticated_user(request)
    if redirect:
        if api:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Authentication required")
        return redirect
    company_id = user.get("company_id")
    if company_id is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Select a company")
    company_id = int(company_id)
    membership = await main._get_effective_company_membership(request, int(user["id"]), company_id)
    if not main._membership_menu_can(user, membership, PERMISSION, write=write):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Microsoft 365 apps permission required")
    return user, company_id, main._membership_menu_can(user, membership, PERMISSION, write=True)


class AppSettings(BaseModel):
    new_apps: Literal["ticket", "notify", "off"] = Field(
        description="What happens when an app is added: open a ticket, notify super admins, or nothing."
    )


def utc(value: Any) -> str | None:
    at = service.when(value)
    return at.isoformat() + "Z" if at else None


def app_status(row: dict[str, Any]) -> tuple[str, str]:
    """What state the app is in, and the colour to show it in."""
    if row["removed_at"]:
        return "Removed", "neutral"
    if row["microsoft_disabled"]:
        return "Disabled by Microsoft", "warning"
    return ("Active", "success") if row["enabled"] else ("Sign-in off", "neutral")


def present_app(row: dict[str, Any], *, listed: bool = False) -> dict[str, Any]:
    label, variant = app_status(row)
    return {
        "id": int(row["id"]), "name": row["name"], "app_id": row["app_id"], "object_id": row["object_id"],
        "publisher": row["publisher"], "origin": row["origin"],
        "origin_label": service.ORIGIN_LABELS.get(row["origin"], "Unknown"), "status": label, "status_variant": variant,
        "on_alert_list": listed, "already_there": bool(row["already_there"]), "first_seen_at": utc(row["first_seen_at"]),
        "removed_at": utc(row["removed_at"]), "ticket_id": row["ticket_id"],
    }


def _matches(app: dict[str, Any], query: str) -> bool:
    return not query or query in str(app["name"]).lower() or query in app["app_id"] or query in app["object_id"]


async def _company_apps(company_id: int, *, query: str = "", include_removed: bool = False) -> list[dict[str, Any]]:
    """The company's apps. Ones on the alert list come first, and Microsoft's own last."""
    listed = {int(row["id"]) for row in await repo.list_listed_apps_of(company_id)}
    apps = [
        present_app(row, listed=int(row["id"]) in listed)
        for row in await repo.list_apps(company_id, include_removed=include_removed)
    ]
    apps = [app for app in apps if _matches(app, query.strip().lower())]
    return sorted(apps, key=lambda app: (
        bool(app["removed_at"]), not app["on_alert_list"], app["origin"] == service.MICROSOFT, str(app["name"]).lower()
    ))


def _checking_since(request: Request) -> str | None:
    """When the check behind this page load started, if one was just started."""
    try:
        started = datetime.fromtimestamp(int(request.query_params.get("checking", "")), timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None
    age = (datetime.now(timezone.utc) - started).total_seconds()
    return started.strftime("%Y-%m-%dT%H:%M:%SZ") if 0 <= age < CHECK_TIMEOUT_SECONDS else None


async def _linked_company(request: Request, user: dict[str, Any]) -> dict[str, Any] | None:
    """The company a notification's link is about, if this person can open it."""
    wanted = request.query_params.get("company")
    if not wanted:
        return None
    companies = await company_access.list_accessible_companies(user)
    return next((company for company in companies if str(company["company_id"]) == wanted), None)


@router.get(PAGE_PATH, response_class=HTMLResponse, summary="Apps in the company's Microsoft 365 tenant")
async def apps_page(request: Request):
    context = await _context(request)
    if isinstance(context, RedirectResponse):
        return context
    user, company_id, can_edit = context
    if linked := await _linked_company(request, user):
        if int(linked["company_id"]) == company_id:
            return RedirectResponse(PAGE_PATH, status.HTTP_303_SEE_OTHER)
        # Opening a link never changes the selected company by itself.
        return await _main()._render_template(
            "m365/switch_company.html", request, user,
            extra={"title": "Microsoft 365 apps", "subject": "These apps", "linked_company": linked, "page_path": PAGE_PATH},
        )
    apps = await _company_apps(company_id, include_removed=True)
    present = [app for app in apps if not app["removed_at"]]
    check = await repo.get_check(company_id)
    since = (datetime.now(timezone.utc).replace(tzinfo=None) - RECENT).isoformat()
    return await _main()._render_template(
        "m365/apps.html", request, user,
        extra={
            "title": "Microsoft 365 apps", "apps": apps, "app_count": len(present),
            "counts": {
                "listed": sum(1 for app in present if app["on_alert_list"]),
                "recent": sum(1 for app in present if not app["already_there"] and app["first_seen_at"] >= since),
                "outside": sum(1 for app in present if app["origin"] == service.EXTERNAL),
            },
            "checked_at": utc(check["read_at"]) if check else None,
            "problem": STATE_PROBLEMS.get(check["state"]) if check else None,
            "new_apps": await repo.get_new_apps_setting(company_id),
            "connected": await repo.is_connected(company_id), "can_edit": can_edit,
            "can_edit_alert_list": bool(user.get("is_super_admin")), "checking_since": _checking_since(request),
            "search": str(request.query_params.get("q") or "")[:100],
        },
    )


async def _save_settings(request: Request, user: dict[str, Any], company_id: int, settings: AppSettings) -> None:
    now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
    await repo.save_new_apps_setting(company_id, settings.new_apps, now)
    await audit_service.record(
        action="m365_apps.settings", request=request, user_id=int(user["id"]),
        entity_type="company", entity_id=company_id, metadata=settings.model_dump(),
    )


@router.post(f"{PAGE_PATH}/settings", summary="Save what happens when a new app is found")
async def save_settings(request: Request):
    context = await _context(request, write=True)
    if isinstance(context, RedirectResponse):
        return context
    user, company_id, _ = context
    try:
        settings = AppSettings(new_apps=(await request.form()).get("new_apps"))
    except ValueError:
        return flash_redirect(PAGE_PATH, "Choose what happens when a new app is found.", "error")
    await _save_settings(request, user, company_id, settings)
    return flash_redirect(PAGE_PATH, "Alert settings saved.", "success")


async def _start_check(request: Request, user: dict[str, Any], company_id: int) -> None:
    if service.start_company_check(company_id):
        await audit_service.record(
            action="m365_apps.check", request=request, user_id=int(user["id"]),
            entity_type="company", entity_id=company_id, metadata={},
        )


@router.post(f"{PAGE_PATH}/check", summary="Check the company's Microsoft 365 apps now")
async def check_now(request: Request):
    context = await _context(request, write=True)
    if isinstance(context, RedirectResponse):
        return context
    user, company_id, _ = context
    started = int(datetime.now(timezone.utc).timestamp())
    await _start_check(request, user, company_id)
    return flash_redirect(f"{PAGE_PATH}?checking={started}", "Checking Microsoft 365 for apps.", "info")


@router.get(API_PATH, summary="List the company's Microsoft 365 apps, or find them by name or ID")
async def api_apps(request: Request, q: str = "", include_removed: bool = False):
    """``q`` matches part of the name, app ID or object ID."""
    _, company_id, _ = await _context(request, api=True)
    check = await repo.get_check(company_id)
    return {
        "items": await _company_apps(company_id, query=q, include_removed=include_removed),
        "state": check["state"] if check else None, "checked_at": utc(check["checked_at"]) if check else None,
        "read_at": utc(check["read_at"]) if check else None,
    }


@router.get(f"{API_PATH}/settings", summary="Get what happens when a new app is found")
async def api_settings(request: Request) -> AppSettings:
    _, company_id, _ = await _context(request, api=True)
    return AppSettings(new_apps=await repo.get_new_apps_setting(company_id))


@router.put(f"{API_PATH}/settings", summary="Change what happens when a new app is found")
async def api_save_settings(request: Request, payload: AppSettings) -> AppSettings:
    user, company_id, _ = await _context(request, write=True, api=True)
    await _save_settings(request, user, company_id, payload)
    return payload


@router.post(f"{API_PATH}/check", status_code=status.HTTP_202_ACCEPTED, summary="Start checking the company's apps")
async def api_check(request: Request):
    user, company_id, _ = await _context(request, write=True, api=True)
    await _start_check(request, user, company_id)
    return {"status": "started"}
