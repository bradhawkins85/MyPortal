"""Pages and API for the ``email_security`` feature pack.

Everything is scoped to the selected company and to the email domains it has
now. Read access views results; write access also runs checks.
"""

from __future__ import annotations

from datetime import datetime, timezone
from functools import lru_cache
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response, status
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel

from app.repositories import email_security as repo
from app.security.flash import flash_redirect
from app.services import audit as audit_service
from app.services import email_security as service
from app.services import email_security_rules as rules

router = APIRouter(tags=["Email domain security"])

PAGE_PATH = "/email-security"
PERMISSION = "menu.email_security"

STATUS_VARIANTS = {
    rules.PASS: "success",
    rules.WARNING: "warning",
    rules.FAIL: "danger",
    rules.UNKNOWN: "neutral",
    rules.NOT_NEEDED: "neutral",
    rules.NOT_SET_UP: "info",
}
CHECK_PURPOSES = {
    "mx": "Where email for this domain is delivered.",
    "spf": "Which servers may send email as this domain.",
    "dkim": "Signs email, so receivers can tell it's genuine and unchanged.",
    "dmarc": "What receivers do with email that fails SPF and DKIM.",
    "mta_sts": "Makes other mail servers use a secure connection when they deliver here.",
    "tls_rpt": "Asks other providers to report problems with secure delivery.",
    "dnssec": "Proves that DNS answers for this domain are genuine.",
    "dane": "Lets other mail servers verify yours before they deliver. Needs DNSSEC.",
    "expiry": "When the domain's registration ends.",
    "bimi": "Shows your logo beside your email in some apps.",
}
# What to do with a suggested record, in the order to show them.
RECORD_STATES = {
    "add": ("Add", "danger"),
    "change": ("Change", "warning"),
    "remove": ("Remove", "warning"),
    "optional": ("Optional", "info"),
    "unknown": ("Couldn't check", "neutral"),
    "published": ("In place", "success"),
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
    can_check = main._membership_menu_can(user, membership, PERMISSION, write=True)
    if not main._membership_menu_can(user, membership, PERMISSION, write=write):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Email domain security permission required")
    return user, company_id, can_check


class AlertSettings(BaseModel):
    ticket_on_fail: bool
    watch_lookalikes: bool


class LookalikeUpdate(BaseModel):
    ignored: bool


def _utc(value: datetime | str | None) -> str | None:
    if isinstance(value, datetime):
        return value.isoformat() + "Z"
    return str(value).replace(" ", "T") + "Z" if value else None


def _present(row: dict[str, Any]) -> dict[str, Any]:
    result = row.get("result") or {}
    return {
        "domain": row["domain"],
        "status": row.get("status"),
        "status_label": rules.STATUS_LABELS.get(row.get("status") or "", "Not checked yet"),
        "checked_at": _utc(row.get("checked_at")),
        "checks": result.get("checks") or [],
        "policy": result.get("policy"),
        "lockdown": result.get("lockdown"),
    }


def _in_lockdown(record: dict[str, Any], lockdown: dict[str, Any] | None) -> bool:
    """Whether the lockdown card already lists ``record``.

    A domain that may still be in use keeps suggestions that differ from it.
    """
    return lockdown is not None and record["state"] != "remove" and any(
        (record["type"], record["name"]) == (other["type"], other["name"])
        and (lockdown["declared"] or record["value"] == other["value"])
        for other in lockdown["records"]
    )


def _present_lookalike(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "domain": row["domain"],
        "lookalike": row["lookalike"],
        "receives_mail": bool(row["receives_mail"]),
        "ignored": bool(row["ignored"]),
        "first_seen_at": _utc(row["first_seen_at"]),
    }


async def _domain(company_id: int, domain: str) -> dict[str, Any]:
    row = await repo.get_domain(company_id, domain)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Email domain not found")
    return _present(row)


def _checking_since(request: Request) -> str | None:
    """When the check behind this page load started, if one was just started."""
    try:
        started = datetime.fromtimestamp(int(request.query_params.get("checking", "")), timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None
    age = (datetime.now(timezone.utc) - started).total_seconds()
    return started.strftime("%Y-%m-%dT%H:%M:%SZ") if 0 <= age < 300 else None


@router.get(PAGE_PATH, response_class=HTMLResponse, summary="Email security of the company's domains")
async def domains_page(request: Request):
    context = await _context(request)
    if isinstance(context, RedirectResponse):
        return context
    user, company_id, can_check = context
    domains = [_present(row) for row in await repo.list_domains(company_id)]
    order = {rules.FAIL: 0, rules.WARNING: 1, rules.UNKNOWN: 2, None: 3, rules.PASS: 4}
    domains.sort(key=lambda item: (order.get(item["status"], 3), item["domain"]))
    return await _main()._render_template(
        "email_security/index.html", request, user,
        extra={
            "title": "Email domain security",
            "domains": domains,
            "totals": {key: sum(1 for item in domains if item["status"] == key) for key in rules.STATUS_LABELS},
            "can_check": can_check,
            "company_id": company_id,
            "status_variants": STATUS_VARIANTS,
            "checking_since": _checking_since(request),
            "settings": await repo.get_settings(company_id),
        },
    )


@router.get(f"{PAGE_PATH}/lookalikes", response_class=HTMLResponse, summary="Registered domains that look like yours")
async def lookalikes_page(request: Request):
    context = await _context(request)
    if isinstance(context, RedirectResponse):
        return context
    user, company_id, can_edit = context
    items = [_present_lookalike(row) for row in await repo.list_company_lookalikes(company_id)]
    return await _main()._render_template(
        "email_security/lookalikes.html", request, user,
        extra={
            "title": "Lookalike domains",
            "items": items,
            "active_items": [item for item in items if not item["ignored"]],
            "ignored_items": [item for item in items if item["ignored"]],
            "settings": await repo.get_settings(company_id),
            "scanned_at": _utc(await repo.last_scan(company_id)),
            "can_edit": can_edit,
        },
    )


async def _save_settings(request: Request, user: dict[str, Any], company_id: int, settings: AlertSettings) -> None:
    await repo.save_settings(
        company_id, ticket_on_fail=settings.ticket_on_fail, watch_lookalikes=settings.watch_lookalikes,
        now=datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0),
    )
    await audit_service.record(
        action="email_security.settings", request=request, user_id=int(user["id"]),
        entity_type="company", entity_id=company_id, metadata=settings.model_dump(),
    )


@router.post(f"{PAGE_PATH}/settings", summary="Save the company's email security alert settings")
async def save_settings(request: Request):
    context = await _context(request, write=True)
    if isinstance(context, RedirectResponse):
        return context
    user, company_id, _ = context
    form = await request.form()
    await _save_settings(request, user, company_id, AlertSettings(
        ticket_on_fail=form.get("ticket_on_fail") == "on", watch_lookalikes=form.get("watch_lookalikes") == "on",
    ))
    return flash_redirect(PAGE_PATH, "Alert settings saved.", "success")


async def _set_ignored(
    request: Request, user: dict[str, Any], company_id: int, lookalike_id: int, ignored: bool
) -> str:
    name = await repo.set_lookalike_ignored(company_id, lookalike_id, ignored)
    if name is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Lookalike domain not found")
    await audit_service.record(
        action="email_security.lookalike", request=request, user_id=int(user["id"]),
        entity_type="company", entity_id=company_id, metadata={"lookalike": name, "ignored": ignored},
    )
    return name


@router.post(f"{PAGE_PATH}/lookalikes/{{lookalike_id}}", summary="Ignore a lookalike domain, or stop ignoring it")
async def update_lookalike(request: Request, lookalike_id: int):
    context = await _context(request, write=True)
    if isinstance(context, RedirectResponse):
        return context
    user, company_id, _ = context
    ignored = (await request.form()).get("ignored") == "1"
    name = await _set_ignored(request, user, company_id, lookalike_id, ignored)
    return flash_redirect(
        f"{PAGE_PATH}/lookalikes", f"{name} is {'now ignored' if ignored else 'back on the list'}.", "success"
    )


@router.post(f"{PAGE_PATH}/check", summary="Check all of the company's email domains now")
async def check_all(request: Request):
    context = await _context(request, write=True)
    if isinstance(context, RedirectResponse):
        return context
    user, company_id, _ = context
    started = int(datetime.now(timezone.utc).timestamp())
    if service.start_company_check(company_id):
        await _record_check(request, user, company_id, None)
    return flash_redirect(
        f"{PAGE_PATH}?checking={started}", "Checking your domains. This can take a minute.", "info"
    )


async def _record_check(request: Request, user: dict[str, Any], company_id: int, domain: str | None) -> None:
    await audit_service.record(
        action="email_security.check", request=request, user_id=int(user["id"]),
        entity_type="company", entity_id=company_id, metadata={"domain": domain or "all"},
    )


@router.get(f"{PAGE_PATH}/{{domain}}", response_class=HTMLResponse, summary="Email security of one domain")
async def domain_page(request: Request, domain: str):
    context = await _context(request)
    if isinstance(context, RedirectResponse):
        return context
    user, company_id, can_check = context
    item = await _domain(company_id, domain)
    records = [
        {**record, "check": check["name"]} for check in item["checks"] for record in check["records"]
        if not _in_lockdown(record, item["lockdown"])
    ]
    states = list(RECORD_STATES)
    records.sort(key=lambda record: states.index(record["state"]))
    return await _main()._render_template(
        "email_security/domain.html", request, user,
        extra={
            "title": item["domain"],
            "item": item,
            "records": records,
            "records_to_do": sum(1 for record in records if record["state"] in {"add", "change", "remove"}),
            "can_check": can_check,
            "status_variants": STATUS_VARIANTS,
            "check_purposes": CHECK_PURPOSES,
            "record_states": RECORD_STATES,
        },
    )


@router.post(f"{PAGE_PATH}/{{domain}}/check", summary="Check one email domain now")
async def check_one(request: Request, domain: str):
    context = await _context(request, write=True)
    if isinstance(context, RedirectResponse):
        return context
    user, company_id, _ = context
    name = (await _domain(company_id, domain))["domain"]
    await service.check_company(company_id, [name])
    await _record_check(request, user, company_id, name)
    return flash_redirect(f"{PAGE_PATH}/{name}", "Check finished.", "success")


@router.get(f"{PAGE_PATH}/{{domain}}/mta-sts.txt", summary="Download the MTA-STS policy file for a domain")
async def download_policy(request: Request, domain: str):
    context = await _context(request)
    if isinstance(context, RedirectResponse):
        return context
    item = await _domain(context[1], domain)
    if not item["policy"]:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No policy file for this domain")
    return Response(
        item["policy"]["text"],
        media_type="text/plain",
        headers={"Content-Disposition": 'attachment; filename="mta-sts.txt"', "X-Content-Type-Options": "nosniff"},
    )


@router.get("/api/email-security", summary="List the company's email domains with their latest results")
async def api_domains(request: Request):
    _, company_id, _ = await _context(request, api=True)
    return {"items": [_present(row) for row in await repo.list_domains(company_id)]}


@router.get("/api/email-security/settings", summary="Get the company's email security alert settings")
async def api_settings(request: Request) -> AlertSettings:
    _, company_id, _ = await _context(request, api=True)
    return AlertSettings(**await repo.get_settings(company_id))


@router.put("/api/email-security/settings", summary="Change the company's email security alert settings")
async def api_save_settings(request: Request, payload: AlertSettings) -> AlertSettings:
    user, company_id, _ = await _context(request, write=True, api=True)
    await _save_settings(request, user, company_id, payload)
    return payload


@router.get("/api/email-security/lookalikes", summary="List registered domains that look like the company's own")
async def api_lookalikes(request: Request):
    _, company_id, _ = await _context(request, api=True)
    return {"items": [_present_lookalike(row) for row in await repo.list_company_lookalikes(company_id)]}


@router.put("/api/email-security/lookalikes/{lookalike_id}", summary="Ignore a lookalike domain, or stop ignoring it")
async def api_update_lookalike(request: Request, lookalike_id: int, payload: LookalikeUpdate):
    user, company_id, _ = await _context(request, write=True, api=True)
    await _set_ignored(request, user, company_id, lookalike_id, payload.ignored)
    return {"id": lookalike_id, "ignored": payload.ignored}


@router.get("/api/email-security/{domain}", summary="Get the latest result for one email domain")
async def api_domain(request: Request, domain: str):
    _, company_id, _ = await _context(request, api=True)
    return await _domain(company_id, domain)


@router.post("/api/email-security/{domain}/check", summary="Check one email domain and return the result")
async def api_check(request: Request, domain: str):
    user, company_id, _ = await _context(request, write=True, api=True)
    name = (await _domain(company_id, domain))["domain"]
    await service.check_company(company_id, [name])
    await _record_check(request, user, company_id, name)
    return await _domain(company_id, name)
