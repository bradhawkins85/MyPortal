"""SMS Gate configuration loaded from the environment-backed settings."""

from __future__ import annotations

from dataclasses import dataclass

from app.core.config import get_settings
from app.security import sms_crypto


class SMSGateNotConfigured(RuntimeError):
    """Raised when SMS Gate or the SMS encryption keys are not configured."""


@dataclass(frozen=True)
class SMSGateConfig:
    base_url: str
    username: str
    password: str
    passphrase: str
    signing_key: str


def load_config() -> SMSGateConfig | None:
    settings = get_settings()
    url = (settings.sms_gate_url or "").strip().rstrip("/")
    username = settings.sms_gate_username or ""
    password = settings.sms_gate_password or ""
    passphrase = settings.sms_gate_e2e_passphrase or ""
    if not (url and username and password and passphrase):
        return None
    return SMSGateConfig(
        base_url=url,
        username=username,
        password=password,
        passphrase=passphrase,
        signing_key=settings.sms_gate_webhook_signing_key or "",
    )


def require_config() -> SMSGateConfig:
    config = load_config()
    if config is None:
        settings = get_settings()
        missing = [
            name
            for name, value in (
                ("SMS_GATE_URL", settings.sms_gate_url),
                ("SMS_GATE_USERNAME", settings.sms_gate_username),
                ("SMS_GATE_PASSWORD", settings.sms_gate_password),
                ("SMS_GATE_E2E_PASSPHRASE", settings.sms_gate_e2e_passphrase),
            )
            if not (value or "").strip()
        ]
        raise SMSGateNotConfigured(
            "SMS Gate is not configured; missing: " + ", ".join(missing)
        )
    try:
        sms_crypto.ensure_configured()
    except sms_crypto.SMSCryptoNotConfigured as exc:
        raise SMSGateNotConfigured(str(exc)) from exc
    return config
