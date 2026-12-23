"""M365 Admin feature pack.

This pack makes the ``m365-admin`` integration module a first-class
hot-reloadable feature-pack unit, even though it does not currently
own standalone routes.
"""

from __future__ import annotations

from app.core.features import FeaturePack

from .addin_routes import router as addin_router
from .api_routes import oof_router, router as api_router
from .group_cleanup_routes import router as group_cleanup_router
from .org_chart_routes import router as org_chart_router
from .routes import router as ui_router


PACK = FeaturePack(
    slug="m365_admin",
    version="1.10.0",
    routers=(api_router, oof_router, addin_router, ui_router, group_cleanup_router, org_chart_router),
)


__all__ = ["PACK"]
