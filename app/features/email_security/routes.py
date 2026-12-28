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
}
CHECK_PURPOSES = {
    "mx": "Where email for this domain is delivered.",
    "spf": "Which servers may send email as this domain.",
    "dkim": "Signs email, so receivers can tell it's genuine and unchanged.",
    "dmarc": "What receivers do with email that fails SPF and DKIM.",
    "mta_sts": "Makes other mail servers use a secure connection when they deliver here.",
    "tls_rpt": "Asks other providers to report problems with secure delivery.",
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


def _present(row: dict[str, Any]) -> dict[str, Any]:
    result = row.get("result") or {}
    checked_at = row.get("checked_at")
    if isinstance(checked_at, datetime):
        checked_at = checked_at.isoformat() + "Z"
    elif checked_at:
        checked_at = str(checked_at).replace(" ", "T") + "Z"
    return {
        "domain": row["domain"],
        "status": row.get("status"),
        "status_label": rules.STATUS_LABELS.get(row.get("status") or "", "Not checked yet"),
        "checked_at": checked_at or None,
        "checks": result.get("checks") or [],
        "policy": result.get("policy"),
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
        },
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
    records = [{**record, "check": check["name"]} for check in item["checks"] for record in check["records"]]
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
