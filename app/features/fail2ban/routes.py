"""Fail2ban status page routes for the ``fail2ban`` feature pack."""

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


__all__ = ["router"]
