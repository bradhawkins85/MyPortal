"""DMARC and SMTP TLS reporting feature pack."""
from app.core.features import FeaturePack
from .routes import router

PACK = FeaturePack(slug="dmarc", version="1.3.1", routers=(router,))
__all__ = ["PACK"]
