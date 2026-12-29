"""Assets feature pack.

Owns the assets pages and delete endpoint:

* ``GET /assets``
* ``GET /assets/settings``
* ``GET /assets/{asset_id}``
* ``DELETE /assets/{asset_id}``
* the *Power-on alert* section and API (:mod:`.power_alert_routes`)

Handlers are migrated from ``app/main.py`` so they can be hot-reloaded
independently.
"""

from __future__ import annotations

from app.core.features import FeaturePack

from .power_alert_routes import router as power_alert_router
from .routes import router as assets_router


PACK = FeaturePack(
    slug="assets",
    version="1.34.0",
    routers=(assets_router, power_alert_router),
)


__all__ = ["PACK"]
