"""AI Insights: reports the AI writes from MyPortal's records (:mod:`app.services.ai_insights`).

* ``GET /admin/ai-insights`` every report with its latest result, recent
  reports and, for super admins, what the AI may do by itself
* ``POST /admin/ai-insights/run`` writes a report in the background
* ``GET /admin/ai-insights/{id}`` one report; ``POST …/findings/{n}/ticket``
  makes a finding into a ticket; ``POST …/delete`` removes the report
* ``POST /admin/ai-insights/options`` saves the AI options
* ``GET /api/ai-insights``, ``POST /api/ai-insights``,
  ``GET /api/ai-insights/{id}``, ``GET`` and ``PUT /api/ai-insights/options``

A background job writes the reports a super admin scheduled, on one instance.

Disable it with ``DISABLED_FEATURE_PACKS=ai_insights``: the pages go away and
no report is written; stored reports and options stay in the database.
"""

from __future__ import annotations

from app.core.features import FeaturePack
from app.services.ai_insights import schedule

from .routes import router

PACK = FeaturePack(
    slug="ai_insights",
    version="1.0.0",
    description="AI reports about tickets, devices, customers and the business, with the records behind each finding.",
    routers=(router,),
    background_jobs=(schedule.run_job,),
)
