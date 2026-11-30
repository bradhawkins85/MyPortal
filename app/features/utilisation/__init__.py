"""Technician utilisation and profitability report (:mod:`app.services.utilisation`).

* ``GET /admin/utilisation?month=YYYY-MM`` (super admins) each technician's
  logged, billable and non-billable hours against their capacity, and each
  company's agreement fees, billable time, effective hourly rate and margin
* ``GET /admin/utilisation.csv`` the same as a spreadsheet
* ``GET /api/utilisation?month=YYYY-MM`` the report as JSON

Disable it with ``DISABLED_FEATURE_PACKS=utilisation``.
"""

from __future__ import annotations

from app.core.features import FeaturePack

from .routes import router

PACK = FeaturePack(slug="utilisation", version="1.0.0", routers=(router,))

__all__ = ["PACK"]
