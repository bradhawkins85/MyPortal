"""Routes for the ``shodan`` feature pack.

Company side (scoped to the selected company, needs Assets access; checking
an address, asking for a rescan and changing ticket settings need Assets
write access):

* ``GET  /shodan`` the company's public addresses with open ports, services,
  CVEs and Shodan tags
* ``POST /shodan/check`` look one of the company's addresses up now
* ``POST /shodan/rescan`` ask Shodan to crawl one address again (scan credit)
* ``POST /shodan/tickets`` raise tickets for new services: default, on or off
* ``GET  /api/shodan/exposure`` the same data as JSON

Super admins (``/admin/shodan``): monthly credits and plan, switches for
company scanning and Fail2ban checks, include/exclude rules, every company's
addresses with their schedule, and *Run schedule now*.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import Any

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse

from app.core.logging import log_warning
from app.repositories import shodan as repo
from app.security.flash import flash_redirect
from app.services import audit as audit_service
from app.services import shodan as shodan_service

router = APIRouter(tags=["Shodan"])

PAGE_PATH = "/shodan"
ADMIN_PATH = "/admin/shodan"
PERMISSION = "menu.assets"


def _assets_routes():
    from app.features.assets import routes

    return routes


def _main():
    return _assets_routes()._main()


def _iso(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat() + ("Z" if value.tzinfo is None else "")
    return value


async def _company_context(request: Request, *, write: bool = False, api: bool = False):
    routes = _assets_routes()
    main_module = _main()
    user, membership, company, company_id, redirect = await routes._load_asset_context(request, PERMISSION)
    if redirect:
        if api:
            if user is None:
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Assets access required")
        return redirect
    can_edit = bool(user.get("is_super_admin")) or main_module._membership_menu_can(
        user, membership, PERMISSION, write=True)
    if write and not can_edit:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Permission to manage assets is required")
    return user, company, int(company_id), can_edit


async def _super_admin(request: Request, *, api: bool = False):
    user, redirect = await _main()._require_super_admin_page(request)
    if redirect is not None:
        if api:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
        return redirect
    return user


# --------------------------------------------------------------------------- #
# Company report
# --------------------------------------------------------------------------- #


async def company_report(company_id: int, now: datetime | None = None) -> dict[str, Any]:
    now = now or shodan_service.utcnow()
    settings = await repo.get_settings()
    plan = shodan_service.current_plan()
    rules = await repo.list_rules()
    all_targets = shodan_service.cap_targets(
        await shodan_service.company_targets(settings=settings, rules=rules), plan.monitored_ips)
    targets = [t for t in all_targets if t["company_id"] == company_id]
    results = await repo.get_results(t["ip"] for t in targets)
    services = await repo.list_company_services(company_id)
    new_since = now - timedelta(days=shodan_service.NEW_SERVICE_DAYS)
    first_seen = {(r["ip_address"], int(r["port"]), r["transport"]): r for r in services}
    start = shodan_service.month_start(now)
    addresses = []
    totals = {"addresses": len(targets), "ports": 0, "vulns": 0, "at_risk": 0, "new": 0}
    for target in targets:
        result = results.get(target["ip"]) or {}
        summary = result.get("summary") if result.get("status") == "found" else None
        assessment = shodan_service.assess_exposure(summary) if result.get("status") in ("found", "not_found") \
            else {"level": "neutral", "label": "Not checked yet", "reasons": []}
        rows = []
        for service in (summary or {}).get("services") or []:
            stored = first_seen.get((target["ip"], service["port"], service["transport"])) or {}
            seen = stored.get("first_seen_at")
            is_new = bool(seen and seen >= new_since)
            totals["new"] += 1 if is_new else 0
            rows.append({**service, "first_seen_at": _iso(seen), "is_new": is_new, "ticket_id": stored.get("ticket_id")})
        looked_up = result.get("looked_up_at")
        if target["scheduled"]:
            next_due = "This month" if not looked_up or looked_up < start else "Next month"
        else:
            next_due = None
        totals["ports"] += len((summary or {}).get("ports") or [])
        totals["vulns"] += len((summary or {}).get("vulns") or [])
        totals["at_risk"] += 1 if assessment["level"] == "danger" else 0
        addresses.append({
            **target,
            "status": result.get("status"),
            "summary": summary,
            "assessment": assessment,
            "services": rows,
            "tags": shodan_service.describe_tags((summary or {}).get("tags") or []),
            "looked_up_at": _iso(looked_up),
            "next_due": next_due,
        })
    order = {"danger": 0, "warning": 1, "info": 2, "neutral": 3, "success": 4}
    addresses.sort(key=lambda a: (not a["in_scope"], order.get(a["assessment"]["level"], 5), a["ip"]))
    override = await repo.get_company_ticket_setting(company_id)
    return {
        "addresses": addresses,
        "totals": totals,
        "settings": settings,
        "ticket_override": override,
        "ticket_effective": settings["ticket_new_services"] if override is None else override,
        "configured": bool(shodan_service.api_key()),
        "module_enabled": await shodan_service.module_enabled(),
    }


@router.get(PAGE_PATH, response_class=HTMLResponse, summary="Internet exposure of the company's public addresses")
async def exposure_page(request: Request):
    context = await _company_context(request)
    if isinstance(context, RedirectResponse):
        return context
    user, company, company_id, can_edit = context
    report = await company_report(company_id)
    now = shodan_service.utcnow()
    budget = shodan_service.build_budget(
        shodan_service.current_plan(), await repo.usage_since(shodan_service.month_start(now)),
        fail2ban_enabled=report["settings"]["fail2ban_lookups_enabled"])
    return await _main()._render_template(
        "shodan/exposure.html",
        request,
        user,
        extra={
            "title": "Internet exposure",
            "company": company,
            "report": report,
            "budget": budget,
            "can_edit": can_edit,
            "is_super_admin": bool(user.get("is_super_admin")),
        },
    )


async def _owned_address(company_id: int, raw_ip: str) -> dict[str, Any] | None:
    ip = shodan_service.normalise_ip(raw_ip)
    if not ip:
        return None
    for target in await shodan_service.company_targets(company_id):
        if target["ip"] == ip:
            return target
    return None


@router.post(PAGE_PATH + "/check", response_class=HTMLResponse, summary="Look up one of the company's addresses now")
async def check_address(request: Request):
    context = await _company_context(request, write=True)
    if isinstance(context, RedirectResponse):
        return context
    user, _company, company_id, _can_edit = context
    form = await request.form()
    target = await _owned_address(company_id, str(form.get("ip") or ""))
    if target is None:
        return flash_redirect(PAGE_PATH, "That address doesn't belong to this company.", "error")
    if not target["in_scope"]:
        return flash_redirect(PAGE_PATH, f"{target['ip']} isn't scanned: {target['scope_reason'].lower()}.", "warning")
    settings = await repo.get_settings()
    if not settings["company_scanning_enabled"]:
        return flash_redirect(PAGE_PATH, "Company scanning is switched off on Admin → Shodan.", "warning")
    if not await shodan_service.module_enabled():
        return flash_redirect(PAGE_PATH, "Turn on the Shodan module in Admin → Modules first.", "warning")
    try:
        result = await shodan_service.check_company_address(
            company_id, target["ip"], purpose=shodan_service.PURPOSE_MANUAL, user_id=user.get("id"), settings=settings)
    except shodan_service.ShodanError as exc:
        log_warning("Shodan request failed", company_id=company_id, ip=target["ip"], error=str(exc))
        return flash_redirect(PAGE_PATH, shodan_service.public_message(exc.reason), "error")
    await audit_service.record(action="shodan.check", request=request, user_id=user.get("id"),
                               entity_type="company", entity_id=company_id, metadata={"ip": target["ip"]})
    new = len(result.get("new_services") or [])
    message = f"Checked {target['ip']}." + (f" {new} new service{'s' if new != 1 else ''} found." if new else "")
    return flash_redirect(PAGE_PATH, message, "success")


@router.post(PAGE_PATH + "/rescan", response_class=HTMLResponse, summary="Ask Shodan to rescan one address")
async def rescan_address(request: Request):
    context = await _company_context(request, write=True)
    if isinstance(context, RedirectResponse):
        return context
    user, _company, company_id, _can_edit = context
    form = await request.form()
    target = await _owned_address(company_id, str(form.get("ip") or ""))
    if target is None or not target["in_scope"]:
        return flash_redirect(PAGE_PATH, "That address can't be rescanned.", "error")
    if not await shodan_service.module_enabled():
        return flash_redirect(PAGE_PATH, "Turn on the Shodan module in Admin → Modules first.", "warning")
    try:
        await shodan_service.request_rescan(target["ip"], company_id=company_id, user_id=user.get("id"))
    except shodan_service.ShodanError as exc:
        log_warning("Shodan request failed", company_id=company_id, ip=target["ip"], error=str(exc))
        return flash_redirect(PAGE_PATH, shodan_service.public_message(exc.reason), "error")
    await audit_service.record(action="shodan.rescan", request=request, user_id=user.get("id"),
                               entity_type="company", entity_id=company_id, metadata={"ip": target["ip"]})
    return flash_redirect(
        PAGE_PATH, f"Shodan will rescan {target['ip']}. Check it again in an hour or so to see the result.", "success")


@router.post(PAGE_PATH + "/tickets", response_class=HTMLResponse, summary="Raise tickets for new services")
async def set_ticket_setting(request: Request):
    context = await _company_context(request, write=True)
    if isinstance(context, RedirectResponse):
        return context
    user, _company, company_id, _can_edit = context
    form = await request.form()
    choice = str(form.get("ticket_new_services") or "default")
    value = {"on": True, "off": False}.get(choice)
    await repo.set_company_ticket_setting(company_id, value, shodan_service.utcnow())
    await audit_service.record(action="shodan.tickets", request=request, user_id=user.get("id"),
                               entity_type="company", entity_id=company_id, metadata={"ticket_new_services": choice})
    return flash_redirect(PAGE_PATH, "Saved the ticket setting.", "success")


@router.get("/api/shodan/exposure", summary="Internet exposure of the company's public addresses",
            description="Addresses of the selected company with their scan scope, open ports, services, CVEs and "
                        "Shodan tags, from the latest cached lookups. Never spends credits.")
async def api_exposure(request: Request) -> dict[str, Any]:
    _user, _company, company_id, _can_edit = await _company_context(request, api=True)
    report = await company_report(company_id)
    keys = ("ip", "assets", "source", "in_scope", "scope_reason", "scheduled", "over_limit", "status",
            "assessment", "services", "looked_up_at", "next_due")
    return {"totals": report["totals"],
            "addresses": [{**{k: a.get(k) for k in keys},
                           "vulns": (a["summary"] or {}).get("vulns") or [],
                           "tags": (a["summary"] or {}).get("tags") or []} for a in report["addresses"]]}


# --------------------------------------------------------------------------- #
# Super-admin settings
# --------------------------------------------------------------------------- #


async def admin_overview(now: datetime | None = None, *, include_api_info: bool = True) -> dict[str, Any]:
    now = now or shodan_service.utcnow()
    settings = await repo.get_settings()
    plan = shodan_service.current_plan()
    rules = await repo.list_rules()
    targets = shodan_service.cap_targets(
        await shodan_service.company_targets(settings=settings, rules=rules), plan.monitored_ips)
    results = await repo.get_results(t["ip"] for t in targets)
    start = shodan_service.month_start(now)
    for target in targets:
        result = results.get(target["ip"]) or {}
        looked_up = result.get("looked_up_at")
        target["looked_up_at"] = _iso(looked_up)
        target["last_seen_at"] = _iso(target.get("last_seen_at"))
        target["done_this_month"] = bool(looked_up and looked_up >= start)
        target["assessment"] = shodan_service.assess_exposure(result.get("summary")) \
            if result.get("status") in ("found", "not_found") else None
    budget = shodan_service.build_budget(plan, await repo.usage_since(start),
                                         fail2ban_enabled=settings["fail2ban_lookups_enabled"])
    scheduled = [t for t in targets if t["scheduled"]]
    remaining_due = sum(1 for t in scheduled if not t["done_this_month"])
    warnings = []
    over = sum(1 for t in targets if t["over_limit"])
    if over:
        warnings.append(f"{over} address{'es are' if over != 1 else ' is'} over the monitored-IP limit "
                        f"(SHODAN_MONITORED_IP_LIMIT={plan.monitored_ips}) and won't be scanned. "
                        "Exclude addresses you don't need or raise the limit.")
    if remaining_due > budget["schedule_available"] + budget["reserve"] and settings["company_scanning_enabled"]:
        warnings.append(f"{remaining_due} scheduled lookups are still due this month but only "
                        f"{budget['schedule_available']} credits are free for the schedule. Some addresses "
                        "won't be checked until next month.")
    if len(scheduled) > max(0, plan.query_credits - budget["reserve"]):
        warnings.append(f"The plan allows {plan.query_credits} lookups a month with {budget['reserve']} held in "
                        f"reserve, which is fewer than the {len(scheduled)} scheduled addresses.")
    return {
        "settings": settings,
        "plan": plan,
        "budget": budget,
        "rules": rules,
        "targets": targets,
        "scheduled_count": len(scheduled),
        "remaining_due": remaining_due,
        "resets_at": _iso(shodan_service.next_month_start(now)),
        "warnings": warnings,
        "configured": bool(shodan_service.api_key()),
        "module_enabled": await shodan_service.module_enabled(),
        "api_info": await shodan_service.api_info() if include_api_info else None,
        "finish_days_early": shodan_service.FINISH_DAYS_EARLY,
    }


@router.get(ADMIN_PATH, response_class=HTMLResponse, summary="Shodan credits, switches and address rules")
async def admin_page(request: Request):
    user = await _super_admin(request)
    if isinstance(user, RedirectResponse):
        return user
    from app.repositories import companies as company_repo

    overview = await admin_overview()
    companies = await company_repo.list_companies()
    return await _main()._render_template(
        "shodan/admin.html",
        request,
        user,
        extra={"title": "Shodan", "overview": overview,
               "companies": [{"id": c["id"], "name": c.get("name")} for c in companies]},
    )


@router.post(ADMIN_PATH + "/settings", response_class=HTMLResponse, summary="Save Shodan switches")
async def admin_save_settings(request: Request):
    user = await _super_admin(request)
    if isinstance(user, RedirectResponse):
        return user
    form = await request.form()
    values = {
        "company_scanning_enabled": form.get("company_scanning_enabled") == "on",
        "fail2ban_lookups_enabled": form.get("fail2ban_lookups_enabled") == "on",
        "scope_mode": shodan_service.SCOPE_INCLUDED if form.get("scope_mode") == shodan_service.SCOPE_INCLUDED
        else shodan_service.SCOPE_DETECTED,
        "ticket_new_services": form.get("ticket_new_services") == "on",
    }
    await repo.save_settings(**values, user_id=user.get("id"), now=shodan_service.utcnow())
    await audit_service.record(action="shodan.settings", request=request, user_id=user.get("id"),
                               entity_type="shodan_settings", entity_id=1, metadata=values)
    return flash_redirect(ADMIN_PATH, "Saved the Shodan settings.", "success")


@router.post(ADMIN_PATH + "/rules", response_class=HTMLResponse, summary="Add an include or exclude rule")
async def admin_add_rule(request: Request):
    user = await _super_admin(request)
    if isinstance(user, RedirectResponse):
        return user
    form = await request.form()
    action = str(form.get("action") or "")
    if action not in (shodan_service.RULE_INCLUDE, shodan_service.RULE_EXCLUDE):
        return flash_redirect(ADMIN_PATH + "#rules", "Choose whether to include or exclude the address.", "error")
    try:
        network = shodan_service.parse_network(str(form.get("network") or ""))
    except ValueError:
        return flash_redirect(ADMIN_PATH + "#rules", "Enter a valid address or range, no larger than a /16 "
                                                     "(IPv4) or /32 (IPv6), such as 203.0.113.0/24.", "error")
    company_raw = str(form.get("company_id") or "").strip()
    company_id = int(company_raw) if company_raw.isdigit() else None
    if company_id is not None:
        from app.repositories import companies as company_repo

        if not await company_repo.get_company_by_id(company_id):
            return flash_redirect(ADMIN_PATH + "#rules", "That company doesn't exist.", "error")
    note = str(form.get("note") or "").strip()[:255] or None
    rule_id = await repo.create_rule(action=action, network=network, company_id=company_id, note=note,
                                     user_id=user.get("id"), now=shodan_service.utcnow())
    await audit_service.record(action="shodan.rule.create", request=request, user_id=user.get("id"),
                               entity_type="shodan_ip_rule", entity_id=rule_id,
                               metadata={"action": action, "network": network, "company_id": company_id})
    verb = "Including" if action == shodan_service.RULE_INCLUDE else "Excluding"
    return flash_redirect(ADMIN_PATH + "#rules", f"{verb} {network}.", "success")


@router.post(ADMIN_PATH + "/rules/{rule_id:int}/delete", response_class=HTMLResponse, summary="Remove a rule")
async def admin_delete_rule(rule_id: int, request: Request):
    user = await _super_admin(request)
    if isinstance(user, RedirectResponse):
        return user
    rule = await repo.get_rule(rule_id)
    if not rule:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Rule not found")
    await repo.delete_rule(rule_id)
    await audit_service.record(action="shodan.rule.delete", request=request, user_id=user.get("id"),
                               entity_type="shodan_ip_rule", entity_id=rule_id,
                               metadata={k: rule.get(k) for k in ("action", "network", "company_id")})
    return flash_redirect(ADMIN_PATH + "#rules", f"Removed the rule for {rule['network']}.", "success")


async def _run_schedule_in_background() -> None:
    try:
        await shodan_service.run_schedule()
    except Exception as exc:  # noqa: BLE001 - background work reports through the log
        log_warning("Shodan schedule run failed", error=str(exc))


@router.post(ADMIN_PATH + "/run", response_class=HTMLResponse, summary="Run the Shodan schedule now")
async def admin_run_now(request: Request):
    user = await _super_admin(request)
    if isinstance(user, RedirectResponse):
        return user
    asyncio.create_task(_run_schedule_in_background())
    await audit_service.record(action="shodan.run", request=request, user_id=user.get("id"),
                               entity_type="shodan_settings", entity_id=1, metadata={})
    return flash_redirect(ADMIN_PATH, "Running the schedule. Addresses due now are checked over the next "
                                      "few minutes, one a second.", "success")


@router.get("/api/shodan/budget", summary="Shodan credits used and available this month",
            description="Super admins only. The month's credit allowance from the SHODAN_* settings, what each kind "
                        "of check has used, and how many scheduled lookups are still due.")
async def api_budget(request: Request) -> dict[str, Any]:
    await _super_admin(request, api=True)
    overview = await admin_overview(include_api_info=False)
    return {"budget": overview["budget"], "scheduled": overview["scheduled_count"],
            "remaining_due": overview["remaining_due"], "resets_at": overview["resets_at"],
            "warnings": overview["warnings"]}


__all__ = ["router", "company_report", "admin_overview"]
