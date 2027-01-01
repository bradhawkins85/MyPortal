"""Handlers for the Fail2ban page and its UniFi gateway settings."""

from __future__ import annotations

import asyncio

from fastapi import Request
from fastapi.responses import JSONResponse

from app.core.logging import log_warning
from app.repositories import fail2ban_gateway as gateway_repo
from app.repositories import wan_ip_history
from app.security.flash import flash_redirect
from app.services import audit as audit_service

from . import gateway
from . import release
from . import service
from . import whois

KNOWN_LABELS = {
    wan_ip_history.KNOWN_CURRENT: "Known",
    wan_ip_history.KNOWN_HISTORICAL: "Historical",
    wan_ip_history.KNOWN_UNKNOWN: "Unknown",
}
BLOCKED_LABEL = "Blocked"
GATEWAY_SECTION = "/admin/fail2ban#f2b-gateway"
LOCATIONS_SECTION = "/admin/fail2ban#f2b-locations-section"


def _main():
    from app import main as main_module

    return main_module


def _filter_bans(bans: list[dict], *, jail: str, query: str) -> list[dict]:
    query = query.strip().lower()
    return [
        row
        for row in bans
        if (not jail or row["jail"] == jail)
        and (not query or query in row["ip"].lower() or query in (row["reason"] or "").lower())
    ]


async def _annotate_known(connections: list[dict]) -> bool:
    """Add ``known`` and ``known_assets`` to each row; ``False`` if the lookup failed."""

    try:
        known = await wan_ip_history.classify_addresses(row["ip"] for row in connections)
        ok = True
    except Exception as exc:  # noqa: BLE001 - the page must render without it
        log_warning("Could not look up known WAN addresses for Fail2ban page", error=str(exc))
        known, ok = {}, False
    for row in connections:
        entry = known.get(wan_ip_history.normalise_address(row["ip"]) or "") or {}
        row["known"] = entry.get("status", wan_ip_history.KNOWN_UNKNOWN)
        # A blocked address shows as Blocked so the Known filter can hide or
        # show blocked addresses; ``known`` keeps the tray-agent status.
        row["known_label"] = BLOCKED_LABEL if row.get("blocked") else KNOWN_LABELS[row["known"]]
        row["known_assets"] = entry.get("assets", [])
    return ok


async def _annotate_reputation(connections: list[dict]) -> dict:
    """Add cached Shodan reputation to each row; never spends a credit."""

    from app.services import shodan as shodan_service

    try:
        state = await shodan_service.fail2ban_state()
        cached = await shodan_service.cached_reputations(row["ip"] for row in connections) if state["enabled"] else {}
    except Exception as exc:  # noqa: BLE001 - the page must render without it
        log_warning("Could not read Shodan reputation for Fail2ban page", error=str(exc))
        state, cached = {"enabled": False, "reason": "error"}, {}
    for row in connections:
        reputation = cached.get(wan_ip_history.normalise_address(row["ip"]) or "")
        row["reputation"] = reputation
        row["reputation_label"] = reputation["label"] if reputation else ("Not checked" if state["enabled"] else "—")
        row["reputation_checkable"] = state["enabled"] and not row.get("private") and row.get("blockable", False)
    return state


def _filter_connections(connections: list[dict], *, query: str) -> list[dict]:
    query = query.strip().lower()
    return [
        row
        for row in connections
        if not query
        or query in row["ip"].lower()
        or query in row["breakdown"].lower()
        or any(query in label.lower() for label in row["known_assets"])
        or any(query in str(row.get(field) or "").lower()
               for field in ("isp_label", "network_label", "country_label", "country_code"))
    ]


async def admin_fail2ban_page(request: Request):
    from app.core.config import get_settings

    main = _main()
    user, redirect = await main._require_super_admin_page(request)
    if redirect:
        return redirect

    settings = get_settings()
    overview = await asyncio.to_thread(
        service.build_overview,
        settings.fail2ban_log_path,
        getattr(settings, "fail2ban_status_path", None),
    )
    jail_names = {jail["name"] for jail in overview["jails"]}
    jail_filter = (request.query_params.get("jail") or "").strip()
    if jail_filter not in jail_names:
        jail_filter = ""
    search = (request.query_params.get("q") or "").strip()[:100]
    gateway_view = await gateway.view(overview["bans"])
    if overview["snapshot"]["fail2ban_running"]:
        overview["health"].append(release.health_check(
            getattr(settings, "fail2ban_release_known", True), overview["snapshot"]["release"]))
    if gateway_check := gateway.health_check(gateway_view):
        overview["health"].append(gateway_check)
    known_lookup_ok = await _annotate_known(
        overview["connections"] + overview["bans"] + gateway_view.get("locations", []))
    shodan_state = await _annotate_reputation(overview["connections"])
    whois_ok = await whois.annotate(
        overview["connections"] + overview["activity"]["top_addresses"] + overview["activity"]["latest"]
    )
    connection_search = (request.query_params.get("conn_q") or "").strip()[:100]

    response = await main._render_template(
        "admin/fail2ban.html",
        request,
        user,
        extra={
            "title": "Fail2ban",
            "f2b": overview,
            "f2b_bans": _filter_bans(overview["bans"], jail=jail_filter, query=search),
            "f2b_jail_filter": jail_filter,
            "f2b_search": search,
            "f2b_connections": _filter_connections(overview["connections"], query=connection_search),
            "f2b_known_lookup_ok": known_lookup_ok,
            "f2b_connection_search": connection_search,
            "f2b_shodan": shodan_state,
            "f2b_gateway": gateway_view,
            "f2b_whois": {"enabled": whois.current_limits().enabled, "ok": whois_ok},
        },
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


async def admin_fail2ban_address(request: Request):
    """Return the newest Fail2ban log entries (last 24 hours) for one address."""

    from app.core.config import get_settings

    main = _main()
    user, redirect = await main._require_super_admin_page(request)
    if redirect:
        return JSONResponse({"detail": "Sign in as a super admin."}, status_code=401)

    raw = (request.query_params.get("ip") or "").strip()[:64]
    settings = get_settings()
    try:
        result = await asyncio.to_thread(service.read_address_lines, settings.fail2ban_log_path, raw)
    except ValueError:
        return JSONResponse({"detail": "Enter a valid IP address."}, status_code=400)
    except OSError:
        return JSONResponse({"detail": "The Fail2ban log can't be read."}, status_code=503)
    response = JSONResponse(result)
    response.headers["Cache-Control"] = "no-store"
    return response


async def admin_fail2ban_reputation(request: Request):
    """Shodan reputation for one address (cached when fresh, otherwise one credit)."""

    from app.services import shodan as shodan_service

    main = _main()
    user, redirect = await main._require_super_admin_page(request)
    if redirect:
        return JSONResponse({"detail": "Sign in as a super admin."}, status_code=401)
    try:
        payload = await request.json()
    except ValueError:
        payload = {}
    raw = str((payload or {}).get("ip") or "").strip()[:64]
    refresh = bool((payload or {}).get("refresh"))
    try:
        result = await shodan_service.fail2ban_reputation(raw, user_id=user.get("id"), refresh=refresh)
    except ValueError:
        return JSONResponse({"detail": "Enter a valid IP address."}, status_code=400)
    except shodan_service.ShodanError as exc:
        log_warning("Shodan reputation check failed", ip=raw, error=str(exc))
        code = 429 if isinstance(exc, shodan_service.BudgetExhausted) else 503
        return JSONResponse({"detail": shodan_service.public_message(exc.reason)}, status_code=code)
    response = JSONResponse(result)
    response.headers["Cache-Control"] = "no-store"
    return response


async def admin_fail2ban_whois(request: Request):
    """The saved WHOIS answer for one address; never queries a registry."""

    main = _main()
    user, redirect = await main._require_super_admin_page(request)
    if redirect:
        return JSONResponse({"detail": "Sign in as a super admin."}, status_code=401)
    raw = (request.query_params.get("ip") or "").strip()[:64]
    try:
        result = await whois.saved(raw)
    except ValueError:
        return JSONResponse({"detail": "Enter a valid IP address."}, status_code=400)
    response = JSONResponse({"ip": whois.normalise_ip(raw), "saved": result})
    response.headers["Cache-Control"] = "no-store"
    return response


async def admin_fail2ban_whois_lookup(request: Request):
    """Look up WHOIS for one address (reusing a fresh answer unless ``refresh``)."""

    main = _main()
    user, redirect = await main._require_super_admin_page(request)
    if redirect:
        return JSONResponse({"detail": "Sign in as a super admin."}, status_code=401)
    try:
        payload = await request.json()
    except ValueError:
        payload = {}
    payload = payload if isinstance(payload, dict) else {}
    raw = str(payload.get("ip") or "").strip()[:64]
    refresh = bool(payload.get("refresh"))
    try:
        result = await whois.lookup(raw, purpose=whois.PURPOSE_MANUAL, refresh=refresh)
    except ValueError:
        return JSONResponse({"detail": "Enter a valid IP address."}, status_code=400)
    except whois.WhoisError as exc:
        log_warning("WHOIS lookup failed", ip=raw, reason=exc.reason, detail=exc.detail)
        if isinstance(exc, whois.LimitReached):
            code = 429
        elif exc.reason == "private":
            code = 400
        else:
            code = 503
        return JSONResponse({"detail": whois.public_message(exc.reason)}, status_code=code)
    response = JSONResponse({"ip": result["ip"], "saved": result})
    response.headers["Cache-Control"] = "no-store"
    return response


# --------------------------------------------------------------------------- #
# UniFi gateway
# --------------------------------------------------------------------------- #


async def _record(request: Request, user: dict, action: str, metadata: dict, entity_id: int | None = None) -> None:
    await audit_service.record(
        action=f"fail2ban_gateway.{action}", request=request, user_id=user.get("id"),
        entity_type="fail2ban_gateway", entity_id=entity_id, metadata=metadata,
    )


async def _sync_and_redirect(target: str, message: str):
    """Update the gateway now and say how it went along with ``message``."""

    outcome = await gateway.sync()
    if outcome is None:
        return flash_redirect(target, message, "success")
    return flash_redirect(target, f"{message} {outcome.message}".strip(), "success" if outcome.ok else "warning")


async def gateway_switch(request: Request):
    """Turn blocking on the UniFi gateway on or off."""

    user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    enabled = (await request.form()).get("enabled") == "on"
    if enabled:
        outcome = await gateway.check_connection()
        if not outcome.ok:
            return flash_redirect(GATEWAY_SECTION, f"Not turned on. {outcome.message}", "error")
    await gateway_repo.set_enabled(enabled, user_id=user.get("id"), now=gateway.utcnow())
    await _record(request, user, "enable" if enabled else "disable", {})
    return await _sync_and_redirect(GATEWAY_SECTION, "Turned on." if enabled else "Turned off.")


async def gateway_test(request: Request):
    """Check the connection to the gateway without changing anything."""

    _user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    outcome = await gateway.check_connection()
    return flash_redirect(GATEWAY_SECTION, outcome.message, "success" if outcome.ok else "error")


async def gateway_sync(request: Request):
    """Update the gateway now instead of waiting for the next minute."""

    user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    await _record(request, user, "sync", {})
    return await _sync_and_redirect(GATEWAY_SECTION, "")


async def gateway_add_rule(request: Request):
    """Add an address that is never blocked, or always unblocked automatically, on the gateway."""

    user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    form = await request.form()
    action = str(form.get("action") or "")
    target = LOCATIONS_SECTION if form.get("from") == "locations" else GATEWAY_SECTION
    if action not in gateway_repo.RULE_ACTIONS:
        return flash_redirect(target, "Choose what the rule should do.", "error")
    try:
        network = gateway.validate_rule_network(str(form.get("network") or "")[:64])
    except ValueError as exc:
        return flash_redirect(target, str(exc), "error")
    if await gateway_repo.find_rule(action, network):
        return flash_redirect(target, f"There is already a rule for {network}.", "warning")
    note = str(form.get("note") or "").strip()[:255] or None
    rule_id = await gateway_repo.create_rule(
        action=action, network=network, note=note, user_id=user.get("id"), now=gateway.utcnow())
    await _record(request, user, "rule_create", {"action": action, "network": network}, rule_id)
    done = "will never be blocked" if action == gateway_repo.RULE_NEVER_BLOCK else "will be unblocked automatically"
    return await _sync_and_redirect(target, f"{network} {done} on the gateway.")


async def gateway_delete_rule(rule_id: int, request: Request):
    """Remove an address rule."""

    user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    rule = await gateway_repo.get_rule(rule_id)
    if rule is None:
        return flash_redirect(GATEWAY_SECTION, "That rule has already been removed.", "warning")
    await gateway_repo.delete_rule(rule_id)
    await _record(request, user, "rule_delete", {"action": rule["action"], "network": rule["network"]}, rule_id)
    return await _sync_and_redirect(GATEWAY_SECTION, f"Removed the rule for {rule['network']}.")


async def gateway_unblock(request: Request):
    """Unblock an address the gateway kept after Fail2ban released it."""

    user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    try:
        network = gateway.validate_rule_network(str((await request.form()).get("network") or "")[:64])
    except ValueError as exc:
        return flash_redirect(LOCATIONS_SECTION, str(exc), "error")
    await gateway_repo.delete_kept_network(network)
    await _record(request, user, "unblock", {"network": network})
    return await _sync_and_redirect(LOCATIONS_SECTION, f"Unblocked {network} on the gateway.")
