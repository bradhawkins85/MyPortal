"""Register MyPortal's webhooks with the SMS Gate server."""

from __future__ import annotations

import asyncio

from loguru import logger

from app.core.config import get_settings
from app.services.singleton_jobs import singleton_run

from .client import SMSGateClient, SMSGateError
from .config import load_config

WEBHOOK_EVENTS = ("sms:received", "mms:downloaded", "sms:sent", "sms:delivered", "sms:failed")
WEBHOOK_PATH = "/api/integration-modules/sms-gate/webhook"
DEFAULT_INTERVAL_SECONDS = 900
STARTUP_DELAY_SECONDS = 10

class _Status:
    last_error: str | None = None


_status = _Status()


def last_error() -> str | None:
    """Why the latest registration attempt failed (no secrets), or None."""

    return _status.last_error


def _describe(exc: Exception) -> str:
    if isinstance(exc, SMSGateError):
        return str(exc)
    return f"{type(exc).__name__}"


def _webhook_url() -> str | None:
    settings = get_settings()
    base = str(settings.public_base_url or "").strip()
    if not base and settings.portal_url:
        base = str(settings.portal_url).strip()
    base = base.rstrip("/")
    return f"{base}{WEBHOOK_PATH}" if base else None


async def register_webhooks(client: SMSGateClient | None = None) -> list[str]:
    config = load_config()
    if config is None:
        return []
    if not config.signing_key:
        logger.warning("SMS Gate webhook registration skipped: SMS_GATE_WEBHOOK_SIGNING_KEY is not set")
        return []
    url = _webhook_url()
    if url is None:
        logger.warning("SMS Gate webhook registration skipped: neither PUBLIC_BASE_URL nor PORTAL_URL is set")
        return []
    client = client or SMSGateClient(config)
    registered: list[str] = []
    for event in WEBHOOK_EVENTS:
        webhook_id = f"myportal-{event.replace(':', '-')}"
        await client.upsert_webhook(webhook_id, url, event)
        registered.append(webhook_id)
    return registered


@singleton_run("sms_gate_webhook_registration", ttl_seconds=DEFAULT_INTERVAL_SECONDS)
async def _register_once() -> None:
    try:
        registered = await register_webhooks()
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        _status.last_error = _describe(exc)
        raise
    _status.last_error = None
    if registered:
        logger.info("Registered SMS Gate webhooks", count=len(registered))


async def run_registration_loop(interval_seconds: int = DEFAULT_INTERVAL_SECONDS) -> None:
    """Register at start and every interval; failures are logged, never raised."""

    while True:
        try:
            await _register_once()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("SMS Gate webhook registration failed: {error}", error=_describe(exc))
        await asyncio.sleep(interval_seconds)


__all__ = ["WEBHOOK_EVENTS", "last_error", "register_webhooks", "run_registration_loop"]
