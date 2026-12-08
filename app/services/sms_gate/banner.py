"""Cached connection banner for the SMS inbox page."""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Literal

from loguru import logger

from app.services.sms_gate import health as health_service
from app.services.sms_gate.config import load_config

BANNER_TTL_SECONDS = 60

BannerState = Literal[
    "checking", "ok", "not_configured", "phone_offline", "unreachable", "attention", "unknown"
]

MESSAGE_CHECKING = "Checking the connection to your phone…"
MESSAGE_NOT_CONFIGURED = "SMS Gate isn't set up yet."
MESSAGE_PHONE_OFFLINE = "The phone hasn't connected recently, so messages may be delayed."
MESSAGE_UNREACHABLE = "MyPortal couldn't reach the SMS Gate server."
MESSAGE_UNKNOWN = "Couldn't check the connection to your phone."
MESSAGE_ATTENTION = "SMS Gate needs attention."


@dataclass(frozen=True)
class ConnectionBanner:
    state: BannerState
    message: str


_cache: tuple[float, ConnectionBanner] | None = None
_lock: asyncio.Lock | None = None
_lock_loop: asyncio.AbstractEventLoop | None = None


def _monotonic() -> float:
    return time.monotonic()


def initial_banner() -> ConnectionBanner:
    """Banner for the first paint; never touches the network."""
    if load_config() is None:
        return ConnectionBanner("not_configured", MESSAGE_NOT_CONFIGURED)
    return ConnectionBanner("checking", MESSAGE_CHECKING)


def reset_cache() -> None:
    global _cache
    _cache = None


def _get_lock() -> asyncio.Lock:
    global _lock, _lock_loop
    loop = asyncio.get_running_loop()
    if _lock is None or _lock_loop is not loop:
        _lock, _lock_loop = asyncio.Lock(), loop
    return _lock


def _from_health(report: health_service.SMSGateHealth) -> ConnectionBanner:
    if report.healthy:
        return ConnectionBanner("ok", "Connected to your phone.")
    if not report.configured:
        return ConnectionBanner("not_configured", MESSAGE_NOT_CONFIGURED)
    if not report.server_reachable:
        return ConnectionBanner("unreachable", MESSAGE_UNREACHABLE)
    if not report.devices or any(device.stale for device in report.devices):
        return ConnectionBanner("phone_offline", MESSAGE_PHONE_OFFLINE)
    return ConnectionBanner("attention", report.problems[0] if report.problems else MESSAGE_ATTENTION)


async def connection_banner() -> ConnectionBanner:
    """Current connection state, checked at most once per ``BANNER_TTL_SECONDS``."""
    global _cache
    cached = _cache
    if cached and _monotonic() - cached[0] < BANNER_TTL_SECONDS:
        return cached[1]
    async with _get_lock():
        cached = _cache
        if cached and _monotonic() - cached[0] < BANNER_TTL_SECONDS:
            return cached[1]
        try:
            banner = _from_health(await health_service.check_health())
        except Exception as exc:
            logger.warning("SMS connection check failed", error=type(exc).__name__)
            banner = ConnectionBanner("unknown", MESSAGE_UNKNOWN)
        _cache = (_monotonic(), banner)
        return banner
