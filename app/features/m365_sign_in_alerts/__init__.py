"""Microsoft 365 sign-in alerts feature pack.

Owns ``/m365/sign-in-alerts``: signs that someone's Microsoft 365 account may
have been taken over, such as a sign-in from a new country, MFA being removed
or email being forwarded outside the company. Its background job reads each
connected tenant's logs and opens a ticket per person.
"""

from __future__ import annotations

from app.core.features import FeaturePack
from app.services import m365_sign_in_alerts as service

from .routes import router

PACK = FeaturePack(
    slug="m365_sign_in_alerts",
    version="1.1.0",
    routers=(router,),
    background_jobs=(service.schedule_job,),
)

__all__ = ["PACK"]
