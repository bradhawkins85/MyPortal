"""Shodan feature pack.

Owns the company *Internet exposure* page (``/shodan``), the super-admin
settings page (``/admin/shodan``) and their JSON APIs, plus the hourly job
that keeps every company address in scope looked up at least once a month
within the plan's credits (see :mod:`app.services.shodan`).

The API key and plan limits are ``SHODAN_*`` environment variables; the
integration is switched on with the ``shodan`` module in Admin -> Modules.
Fail2ban reputation checks are served by the ``fail2ban`` pack.
"""

from __future__ import annotations

from app.core.features import FeaturePack
from app.services import shodan as shodan_service

from .routes import router


PACK = FeaturePack(
    slug="shodan",
    version="1.1.0",
    routers=(router,),
    background_jobs=(shodan_service.schedule_job,),
)


__all__ = ["PACK"]
