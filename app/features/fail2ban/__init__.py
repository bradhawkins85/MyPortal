"""Fail2ban status feature pack.

Owns the super-admin, view-only status page:

* ``GET  /admin/fail2ban``
* ``HEAD /admin/fail2ban``
* ``GET  /admin/fail2ban/address?ip=…`` (JSON: one address's log entries)
* ``POST /admin/fail2ban/reputation`` (JSON: Shodan reputation for one address)

It reads the snapshot written by the root ``myportal-fail2ban-snapshot``
timer and the last 24 hours of ``FAIL2BAN_LOG_PATH``. Nothing here can ban,
unban or reconfigure Fail2ban; the page only shows commands an admin can run
on the server.
"""

from __future__ import annotations

from app.core.features import FeaturePack

from .routes import router


PACK = FeaturePack(
    slug="fail2ban",
    version="1.3.0",
    routers=(router,),
)


__all__ = ["PACK"]
