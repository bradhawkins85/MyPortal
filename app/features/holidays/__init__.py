"""Holidays: named periods when the provider is closed.

* ``GET /admin/holidays`` lists current, upcoming and past holidays; super
  admins add, edit, duplicate and delete them
  (``POST /admin/holidays``, ``/{id}``, ``/{id}/delete``)
* ``/api/holidays`` REST CRUD for the same records

Message templates test holidays with ``{{if holiday}} … {{endif}}``,
``{{if not holiday}}`` and ``{{if holiday.name == "Christmas 2026"}}``, and
the global business-hours schedule treats every holiday day as closed, so
customers cannot book time with technicians. Client business hours are not
affected.
"""

from __future__ import annotations

from app.core.features import FeaturePack

from .api import router as api_router
from .routes import router as page_router

PACK = FeaturePack(
    slug="holidays",
    version="1.0.0",
    routers=(page_router, api_router),
)

__all__ = ["PACK"]
