"""Email domain security feature pack.

Owns ``/email-security``: whether each of the selected company's email domains
has working MX, SPF, DKIM, DMARC, MTA-STS and TLS-RPT, advice on DNSSEC, DANE,
renewal and BIMI, and the DNS records and MTA-STS policy file to publish. Its
background job checks every domain daily, reports the ones that got worse, and
looks for lookalike domains weekly where a company asks for it.
"""

from __future__ import annotations

from app.core.features import FeaturePack
from app.services import email_security as email_security_service

from .routes import router

PACK = FeaturePack(
    slug="email_security",
    version="1.1.0",
    routers=(router,),
    background_jobs=(email_security_service.schedule_job,),
)

__all__ = ["PACK"]
