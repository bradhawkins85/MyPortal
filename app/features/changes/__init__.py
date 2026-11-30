"""Change management feature pack (:mod:`app.services.change_requests`).

* ``GET /admin/changes`` (technicians) change requests by status, with the
  editor (``?change={id}`` or ``?new=1``); ``GET /admin/changes/{id}`` one
  change with its approvals, ticket and maintenance windows
* ``POST /admin/changes`` (and ``/{id}``) save, ``/{id}/submit`` sends it for
  the company's change approval, ``/{id}/close`` completes or cancels it and
  ``/{id}/delete`` removes a draft
* ``GET /api/changes`` and ``GET /api/changes/{id}``

A background job moves changes waiting for approval on once their approvers
decide, and holds RMM alerts over approved changes' planned windows.
Disable it with ``DISABLED_FEATURE_PACKS=changes``.
"""

from __future__ import annotations

from app.core.features import FeaturePack
from app.services import change_requests

from .routes import router

PACK = FeaturePack(slug="changes", version="1.0.0", routers=(router,),
                   background_jobs=(change_requests.refresh_job,))

__all__ = ["PACK"]
