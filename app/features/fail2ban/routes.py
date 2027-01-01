"""Fail2ban page routes for the ``fail2ban`` feature pack."""

from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

from . import handlers

router = APIRouter(tags=["Fail2ban"])


router.add_api_route(
    "/admin/fail2ban",
    handlers.admin_fail2ban_page,
    methods=["HEAD", "GET"],
    response_class=HTMLResponse,
)

router.add_api_route(
    "/admin/fail2ban/address",
    handlers.admin_fail2ban_address,
    methods=["GET"],
    summary="Log entries for one address",
    description=(
        "Super admins only. Returns up to 200 of the newest entries from the last 24 hours "
        "of FAIL2BAN_LOG_PATH (and its rotated files) for the address in `ip`: sign-ins, "
        "failed sign-ins, scanner traps, unknown pages and completed requests."
    ),
)


router.add_api_route(
    "/admin/fail2ban/reputation",
    handlers.admin_fail2ban_reputation,
    methods=["POST"],
    summary="Shodan reputation for one address",
    description=(
        "Super admins only. JSON body `{\"ip\": \"203.0.113.5\", \"refresh\": false}`. Returns Shodan's "
        "tags, open ports and CVEs for the address with a Block / Review / No flags verdict. A result younger "
        "than SHODAN_CACHE_DAYS is reused; otherwise one query credit from the Fail2ban share is spent. "
        "Fails with 503 when the Shodan module or Fail2ban checks are off, and 429 when the month's credits "
        "are used up."
    ),
)

router.add_api_route(
    "/admin/fail2ban/whois",
    handlers.admin_fail2ban_whois,
    methods=["GET"],
    summary="Saved WHOIS answer for one address",
    description=(
        "Super admins only. Returns `{\"ip\": …, \"saved\": …}` where `saved` is the WHOIS answer MyPortal "
        "saved for the address in `ip` (ISP, upstream network and AS number, country, abuse contact, network "
        "range and the full text), or null when it hasn't been looked up. Never queries a registry."
    ),
)

router.add_api_route(
    "/admin/fail2ban/whois",
    handlers.admin_fail2ban_whois_lookup,
    methods=["POST"],
    summary="Look up WHOIS for one address",
    description=(
        "Super admins only. JSON body `{\"ip\": \"203.0.113.5\", \"refresh\": false}`. Reuses an answer "
        "younger than FAIL2BAN_WHOIS_CACHE_DAYS (or one saved for the same network range) unless `refresh` is "
        "true, otherwise queries the registry that manages the address. Fails with 429 when that registry's "
        "FAIL2BAN_WHOIS_DAILY_LIMIT is used up or it refused a query in the last 24 hours, and 503 when WHOIS "
        "is switched off or unreachable."
    ),
)

_ACTION_ROUTES = (
    ("/block/options", handlers.block_options, "Check what can be blocked for an address",
     'JSON body `{"ip": "..."}`. Looks the address up in WHOIS, within its daily limit, and returns the range it '
     "belongs to, or why it can't be blocked. Changes nothing."),
    ("/block", handlers.block_address, "Block an address or its range",
     "Form fields `ip` and `scope` (`address` or `range`). The server blocks it in the Manual blocks jail within "
     "about a minute. There is no endpoint to unblock; that is done on the server."),
    ("/isps/block", handlers.block_isp, "Block an ISP",
     "Form field `isp`, a name from the Auto Block ISP list. Blocks the ISP's ranges now and new ones as they appear, "
     "except ranges with a customer's address in them."),
    ("/isps/{isp_block_id:int}/stop", handlers.stop_isp, "Stop adding new ranges for a blocked ISP",
     "Ranges that are already blocked stay blocked."),
    ("/gateway/test", handlers.gateway_test, "Test the UniFi gateway connection",
     "Checks the address, API key, site and lists. Changes nothing."),
    ("/gateway/sync", handlers.gateway_sync, "Update the UniFi gateway now",
     "Puts the addresses Fail2ban blocks on the gateway's lists without waiting for the next minute."),
)
for _path, _handler, _summary, _description in _ACTION_ROUTES:
    router.add_api_route(
        "/admin/fail2ban" + _path,
        _handler,
        methods=["POST"],
        response_class=HTMLResponse,
        summary=_summary,
        description=f"Super admins only. {_description}",
    )


__all__ = ["router"]
