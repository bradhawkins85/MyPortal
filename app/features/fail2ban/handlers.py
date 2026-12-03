"""Handlers for the read-only Fail2ban status page."""

from __future__ import annotations

import asyncio

from fastapi import Request
from fastapi.responses import JSONResponse

from app.core.logging import log_warning
from app.repositories import wan_ip_history

from . import service

KNOWN_LABELS = {
    wan_ip_history.KNOWN_CURRENT: "Known",
    wan_ip_history.KNOWN_HISTORICAL: "Historical",
    wan_ip_history.KNOWN_UNKNOWN: "Unknown",
}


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
        row["known_label"] = KNOWN_LABELS[row["known"]]
        row["known_assets"] = entry.get("assets", [])
    return ok


def _filter_connections(connections: list[dict], *, known: str, query: str) -> list[dict]:
    query = query.strip().lower()
    return [
        row
        for row in connections
        if (not known or row["known"] == known)
        and (
            not query
            or query in row["ip"].lower()
            or query in row["breakdown"].lower()
            or any(query in label.lower() for label in row["known_assets"])
        )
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
    known_lookup_ok = await _annotate_known(overview["connections"])
    known_filter = (request.query_params.get("known") or "").strip()
    if known_filter not in KNOWN_LABELS:
        known_filter = ""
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
            "f2b_connections": _filter_connections(
                overview["connections"], known=known_filter, query=connection_search
            ),
            "f2b_known_filter": known_filter,
            "f2b_known_labels": KNOWN_LABELS,
            "f2b_known_lookup_ok": known_lookup_ok,
            "f2b_connection_search": connection_search,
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
