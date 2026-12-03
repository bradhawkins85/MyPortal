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


__all__ = ["router"]
