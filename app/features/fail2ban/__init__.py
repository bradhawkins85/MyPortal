"""Fail2ban status feature pack.

Owns the super-admin Fail2ban page:

* ``GET  /admin/fail2ban``
* ``HEAD /admin/fail2ban``
* ``GET  /admin/fail2ban/address?ip=…`` (JSON: one address's log entries)
* ``POST /admin/fail2ban/reputation`` (JSON: Shodan reputation for one address)
* ``GET  /admin/fail2ban/whois?ip=…`` (JSON: saved WHOIS answer for one address)
* ``POST /admin/fail2ban/whois`` (JSON: look up or refresh WHOIS for one address)
* ``POST /admin/fail2ban/block/options`` and ``/block`` (block an address or
  the WHOIS range it belongs to)
* ``POST /admin/fail2ban/isps/…`` (block an ISP, or stop adding its new ranges)
* ``POST /admin/fail2ban/gateway/…`` (test or update the UniFi gateway)

A background job backfills WHOIS details (ISP, network, country) for the
addresses in the log window and the ban list, within each registry's daily
query limit (see :mod:`.whois`).

Every minute :mod:`.gateway` copies the ban list to a UniFi gateway when that
is turned on, and :mod:`.blocks` hands blocks asked for on the page to the
root job. Every hour :mod:`.release` asks for addresses of devices with the tray
agent to be unblocked.

It reads the snapshot written by the root ``myportal-fail2ban-snapshot``
timer and the last 24 hours of ``FAIL2BAN_LOG_PATH``. Nothing in
the web UI or API can unblock an address; that is done on the server.
"""

from __future__ import annotations

from app.core.features import FeaturePack

from .blocks import block_job
from .gateway import gateway_job
from .release import release_job
from .routes import router
from .whois import backfill_job


PACK = FeaturePack(
    slug="fail2ban",
    version="1.6.0",
    routers=(router,),
    background_jobs=(backfill_job, block_job, gateway_job, release_job),
)


__all__ = ["PACK"]
