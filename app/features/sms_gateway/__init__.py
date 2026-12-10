"""SMS Gate feature pack.

This pack owns the signed SMS Gate webhook
(``POST /api/integration-modules/sms-gate/webhook``) that receives inbound
SMS/MMS and delivery status from the SMS Gate Android app.  Outbound delivery
is handled by ``app.services.modules._invoke_sms_gateway``.
"""

from __future__ import annotations

from app.core.features import FeaturePack

from app.services.sms_gate.registration import run_registration_loop

from .health import router as health_router
from .inbox import router as inbox_router
from .ticket_replies import router as ticket_replies_router
from .webhook import router


PACK = FeaturePack(
    slug="sms_gateway",
    version="1.5.1",
    routers=(router, health_router, ticket_replies_router, inbox_router),
    background_jobs=(run_registration_loop,),
    description=(
        "Receives signed SMS Gate webhooks for inbound SMS/MMS and delivery status, "
        "shows ticket-reply SMS delivery status with Retry, and provides the SMS inbox page."
    ),
)


__all__ = ["PACK"]
