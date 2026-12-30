"""Access reviews feature pack.

Owns ``/access-reviews``: on a schedule, a person at each customer confirms who
should keep their accounts, groups and shared mailboxes, from an emailed link.
Its background job starts due reviews, sends reminders and opens the ticket with
what to remove.
"""

from __future__ import annotations

from app.core.features import FeaturePack
from app.services import access_reviews as service

from .reviewer_routes import router as reviewer_router
from .routes import router

PACK = FeaturePack(
    slug="access_reviews",
    version="1.0.0",
    routers=(reviewer_router, router),
    background_jobs=(service.schedule_job,),
)

__all__ = ["PACK"]
