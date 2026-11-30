"""On-call rotas and escalation policies (:mod:`app.services.on_call`).

* ``GET /admin/on-call`` who is on call now and next, open pages, rotas with
  their cover, and escalation policies; super admins add and edit rotas and
  policies in place, technicians add cover for themselves and acknowledge pages
* ``POST /admin/on-call/rotas`` (and ``/{id}``, ``/{id}/delete``,
  ``/{id}/overrides``), ``/admin/on-call/overrides/{id}/delete``,
  ``/admin/on-call/policies`` (and ``/{id}``, ``/{id}/delete``) and
  ``/admin/on-call/pages/{id}/acknowledge``
* ``GET /api/on-call/now``, ``GET /api/on-call/pages`` and
  ``POST /api/on-call/pages/{id}/acknowledge``

A background job pages and escalates every minute, on one instance at a time,
through the ``oncall.page`` notification event (in-app, email and SMS as each
technician prefers).

Disable it with ``DISABLED_FEATURE_PACKS=on_call``: nothing is paged and the
pages go away; rotas, policies and page history stay in the database.
"""

from __future__ import annotations

from app.core.features import FeaturePack
from app.services import on_call

from .routes import router

PACK = FeaturePack(
    slug="on_call",
    version="1.0.0",
    routers=(router,),
    background_jobs=(on_call.run_job,),
)

__all__ = ["PACK"]
