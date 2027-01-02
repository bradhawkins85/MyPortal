"""Microsoft 365 apps feature pack.

Owns ``/m365/apps``: the apps connected to each company's Microsoft 365 tenant,
and the alert list of apps to open a ticket about wherever they are found. Its
background job reads each connected tenant every hour.
"""

from __future__ import annotations

from app.core.features import FeaturePack
from app.services import m365_apps as service

from .alert_list_routes import router as alert_list_router
from .routes import router

PACK = FeaturePack(
    slug="m365_apps",
    version="1.0.0",
    routers=(router, alert_list_router),
    background_jobs=(service.schedule_job,),
)

__all__ = ["PACK"]
