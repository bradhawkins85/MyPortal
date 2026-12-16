"""Fail2ban status feature pack.

Owns the super-admin, view-only status page:

* ``GET  /admin/fail2ban``
* ``HEAD /admin/fail2ban``
* ``GET  /admin/fail2ban/address?ip=…`` (JSON: one address's log entries)
* ``POST /admin/fail2ban/reputation`` (JSON: Shodan reputation for one address)
* ``GET  /admin/fail2ban/whois?ip=…`` (JSON: saved WHOIS answer for one address)
* ``POST /admin/fail2ban/whois`` (JSON: look up or refresh WHOIS for one address)

A background job backfills WHOIS details (ISP, network, country) for the
addresses in the log window and the ban list, within each registry's daily
query limit (see :mod:`.whois`).

It reads the snapshot written by the root ``myportal-fail2ban-snapshot``
timer and the last 24 hours of ``FAIL2BAN_LOG_PATH``. Nothing here can ban,
unban or reconfigure Fail2ban; the page only shows commands an admin can run
on the server.
"""

from __future__ import annotations

from app.core.features import FeaturePack

from .routes import router
from .whois import backfill_job


PACK = FeaturePack(
    slug="fail2ban",
    version="1.5.0",
    routers=(router,),
    background_jobs=(backfill_job,),
)


__all__ = ["PACK"]
