"""Receive SMS feature pack."""

from __future__ import annotations

from app.core.features import FeaturePack

from .routes import router


PACK = FeaturePack(
    slug="receive_sms",
    version="1.3.1",
    routers=(router,),
    description="Receives authenticated Android SMS webhooks and files them into the sender's related open ticket or a new ticket.",
)


__all__ = ["PACK"]
