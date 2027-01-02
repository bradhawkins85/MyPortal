"""Pages and API for the ``m365_sign_in_alerts`` feature pack.

Everything is scoped to the selected company. Read access views alerts; write
access also reviews them, starts checks and changes the settings.
"""

from __future__ import annotations

from datetime import datetime, timezone
from functools import lru_cache
from typing import Any

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, Field, field_validator

from app.core.countries import country_name, country_names
from app.repositories import m365_sign_in_alerts as repo
from app.security.flash import flash_redirect
from app.services import audit as audit_service
from app.services import company_access
from app.services import m365_sign_in_alerts as service
from app.services import m365_sign_in_rules as rules

router = APIRouter(tags=["Microsoft 365 sign-in alerts"])

PAGE_PATH = service.PAGE_PATH
API_PATH = "/api/m365/sign-in-alerts"
PERMISSION = "menu.m365.sign_in_alerts"
CHECK_TIMEOUT_SECONDS = 300

KIND_VARIANTS = {
    rules.NEW_COUNTRY: "warning", rules.GUESSED_PASSWORD: "danger", rules.RISKY_USER: "danger",
    rules.NEW_ADMIN: "info", rules.MFA_REMOVED: "warning", rules.FORWARDING: "warning",
}
SOURCES = {
    service.SIGN_INS: ("Sign-ins", "New countries and repeated wrong passwords.",
                       "This tenant needs Microsoft Entra ID P1, or the connection needs the AuditLog.Read.All permission."),
    service.CHANGES: ("Administrator and MFA changes", "New administrators, and MFA being removed.",
                      "The connection needs the AuditLog.Read.All permission."),
    service.RISK: ("Microsoft's risk ratings", "Accounts Microsoft rates as medium or high risk.",
                   "This tenant needs Microsoft Entra ID P2, or the connection needs the IdentityRiskyUser.Read.All permission."),
    service.RULES: ("Inbox rules", "Rules that forward email outside the company.",
                    "The connection needs the MailboxSettings.Read permission."),
    service.MAILBOXES: ("Mailbox forwarding", "Mailboxes set to forward outside the company.",
                        "The connection needs access to Exchange Online."),
}
STATES = {
    service.OK: ("Working", "success", ""),
    service.BLOCKED: ("Not available", "neutral", ""),
    service.FAILED: ("Couldn't check", "warning", "The last check didn't finish. It is tried again automatically."),
    service.DISCONNECTED: ("Couldn't connect", "danger", "MyPortal couldn't sign in to this tenant. Check the Office 365 connection."),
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
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Sign-in alerts permission required")
    return user, company_id, main._membership_menu_can(user, membership, PERMISSION, write=True)


class AlertSettings(BaseModel):
    enabled: bool
    open_tickets: bool
    expected_countries: list[str] = Field(
        default_factory=list, description="Two-letter codes of countries that never count as new."
    )

    @field_validator("expected_countries")
    @classmethod
    def _real_countries(cls, codes: list[str]) -> list[str]:
        cleaned = sorted({code.strip().upper() for code in codes})
        if unknown := [code for code in cleaned if code not in country_names()]:
            raise ValueError(f"Unknown country: {', '.join(unknown)[:50]}")
        return cleaned


class ReviewUpdate(BaseModel):
    reviewed: bool


def _utc(value: Any) -> str | None:
    at = rules.when(value) if value else None
    return at.isoformat() + "Z" if at else None


def _present(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": int(row["id"]), "kind": row["kind"], "kind_label": rules.KIND_LABELS.get(row["kind"], row["kind"]),
        "person": row["user_name"], "account": row["principal_name"], "summary": row["summary"],
        "details": row["details"], "occurred_at": _utc(row["occurred_at"]), "ended_at": _utc(row["ended_at"]),
        "ticket_id": row["ticket_id"], "reviewed_at": _utc(row["reviewed_at"]),
    }


def _present_sources(checks: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    sources = []
    for key, (name, purpose, blocked_help) in SOURCES.items():
        check = checks.get(key)
        label, variant, help_text = STATES.get(check["state"], STATES[service.FAILED]) if check else (
            "Not checked yet", "neutral", "")
        sources.append({
            "key": key, "name": name, "purpose": purpose, "state": check["state"] if check else None, "label": label,
            "variant": variant, "help": blocked_help if check and check["state"] == service.BLOCKED else help_text,
            "checked_at": _utc(check["checked_at"]) if check else None,
        })
    return sources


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


@router.get(PAGE_PATH, response_class=HTMLResponse, summary="Microsoft 365 sign-in alerts of the company")
async def alerts_page(request: Request):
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
            extra={"title": "Sign-in alerts", "subject": "These alerts", "linked_company": linked, "page_path": PAGE_PATH},
        )
    settings = await repo.get_settings(company_id)
    open_alerts = [_present(row) for row in await repo.list_alerts(company_id, reviewed=False)]
    counts = {kind: sum(1 for item in open_alerts if item["kind"] == kind) for kind in rules.KIND_LABELS}
    used = {country for countries in (await repo.known_countries(company_id)).values() for country in countries}
    # Countries already in use come first, as they are the likely ones to pick.
    choices = sorted(country_names().items(), key=lambda item: (item[0] not in used | set(settings["expected_countries"]), item[1]))
    return await _main()._render_template(
        "m365/sign_in_alerts.html", request, user,
        extra={
            "title": "Sign-in alerts", "open_alerts": open_alerts,
            "reviewed_alerts": [_present(row) for row in await repo.list_alerts(company_id, reviewed=True, limit=100)],
            "counts": counts, "kind_labels": rules.KIND_LABELS, "kind_variants": KIND_VARIANTS,
            "sources": _present_sources(await repo.list_checks(company_id)), "settings": settings,
            "expected_names": sorted(country_name(code) for code in settings["expected_countries"]),
            "countries": choices, "connected": await repo.is_connected(company_id), "can_edit": can_edit,
            "checking_since": _checking_since(request),
        },
    )


async def _save_settings(request: Request, user: dict[str, Any], company_id: int, settings: AlertSettings) -> None:
    await repo.save_settings(
        company_id, **settings.model_dump(), now=datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
    )
    await audit_service.record(
        action="m365_sign_in_alerts.settings", request=request, user_id=int(user["id"]),
        entity_type="company", entity_id=company_id, metadata=settings.model_dump(),
    )


@router.post(f"{PAGE_PATH}/settings", summary="Save the company's sign-in alert settings")
async def save_settings(request: Request):
    context = await _context(request, write=True)
    if isinstance(context, RedirectResponse):
        return context
    user, company_id, _ = context
    form = await request.form()
    try:
        settings = AlertSettings(
            enabled=form.get("enabled") == "on", open_tickets=form.get("open_tickets") == "on",
            expected_countries=[str(code) for code in form.getlist("expected_countries")],
        )
    except ValueError:
        return flash_redirect(PAGE_PATH, "Choose countries from the list.", "error")
    await _save_settings(request, user, company_id, settings)
    return flash_redirect(PAGE_PATH, "Alert settings saved.", "success")


@router.post(f"{PAGE_PATH}/check", summary="Check the company's Microsoft 365 logs now")
async def check_now(request: Request):
    context = await _context(request, write=True)
    if isinstance(context, RedirectResponse):
        return context
    user, company_id, _ = context
    started = int(datetime.now(timezone.utc).timestamp())
    await _start_check(request, user, company_id)
    return flash_redirect(f"{PAGE_PATH}?checking={started}", "Checking Microsoft 365. This can take a few minutes.", "info")


async def _start_check(request: Request, user: dict[str, Any], company_id: int) -> None:
    if service.start_company_check(company_id):
        await audit_service.record(
            action="m365_sign_in_alerts.check", request=request, user_id=int(user["id"]),
            entity_type="company", entity_id=company_id, metadata={},
        )


async def _set_reviewed(request: Request, user: dict[str, Any], company_id: int, alert_id: int, reviewed: bool) -> str:
    now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
    name = await repo.set_reviewed(company_id, alert_id, user_id=int(user["id"]), now=now if reviewed else None)
    if name is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Alert not found")
    await audit_service.record(
        action="m365_sign_in_alerts.review", request=request, user_id=int(user["id"]),
        entity_type="company", entity_id=company_id, metadata={"alert_id": alert_id, "reviewed": reviewed},
    )
    return name


@router.post(f"{PAGE_PATH}/{{alert_id}}/review", summary="Mark an alert as reviewed, or not reviewed")
async def review_alert(request: Request, alert_id: int):
    context = await _context(request, write=True)
    if isinstance(context, RedirectResponse):
        return context
    user, company_id, _ = context
    reviewed = (await request.form()).get("reviewed") == "1"
    name = await _set_reviewed(request, user, company_id, alert_id, reviewed)
    return flash_redirect(
        PAGE_PATH, f"The alert for {name} is {'reviewed' if reviewed else 'back on the list'}.", "success"
    )


@router.get(API_PATH, summary="List the company's sign-in alerts and which logs could be read")
async def api_alerts(request: Request, reviewed: bool = False):
    _, company_id, _ = await _context(request, api=True)
    return {
        "items": [_present(row) for row in await repo.list_alerts(company_id, reviewed=reviewed)],
        "sources": _present_sources(await repo.list_checks(company_id)),
    }


@router.get(f"{API_PATH}/settings", summary="Get the company's sign-in alert settings")
async def api_settings(request: Request) -> AlertSettings:
    _, company_id, _ = await _context(request, api=True)
    return AlertSettings(**await repo.get_settings(company_id))


@router.put(f"{API_PATH}/settings", summary="Change the company's sign-in alert settings")
async def api_save_settings(request: Request, payload: AlertSettings) -> AlertSettings:
    user, company_id, _ = await _context(request, write=True, api=True)
    await _save_settings(request, user, company_id, payload)
    return payload


@router.post(f"{API_PATH}/check", status_code=status.HTTP_202_ACCEPTED, summary="Start checking the company's logs")
async def api_check(request: Request):
    user, company_id, _ = await _context(request, write=True, api=True)
    await _start_check(request, user, company_id)
    return {"status": "started"}


@router.put(f"{API_PATH}/{{alert_id}}", summary="Mark an alert as reviewed, or not reviewed")
async def api_review(request: Request, alert_id: int, payload: ReviewUpdate):
    user, company_id, _ = await _context(request, write=True, api=True)
    await _set_reviewed(request, user, company_id, alert_id, payload.reviewed)
    return {"id": alert_id, "reviewed": payload.reviewed}
