"""Service catalog feature pack (:mod:`app.services.service_catalog`).

* ``GET /service-catalog`` and ``/service-catalog/{id}`` (portal users who can
  raise tickets) choose a standard request and fill in its form;
  ``POST /service-catalog/{id}`` raises the ticket
* ``GET /admin/service-catalog`` (super admins) request types with their
  fields, defaults, tasks and approval; ``POST /admin/service-catalog`` (and
  ``/{id}``, ``/{id}/delete``) save and remove them
* ``GET /api/service-catalog`` and ``POST /api/service-catalog/{id}/requests``

Disable it with ``DISABLED_FEATURE_PACKS=service_catalog``. Request types stay
in the database; tickets already raised are unchanged.
"""

from __future__ import annotations

from app.core.features import FeaturePack

from .routes import router

PACK = FeaturePack(slug="service_catalog", version="1.0.0", routers=(router,))

__all__ = ["PACK"]
