"""Connection health for the SMS Gate server, phone and webhooks."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from app.core.config import get_settings

from .client import SMSGateClient, SMSGateError
from .config import load_config
from .registration import WEBHOOK_EVENTS, _webhook_url, last_error

DEVICE_STALE_AFTER = timedelta(hours=1)
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


@dataclass(frozen=True)
class DeviceStatus:
    id: str
    name: str
    last_seen: datetime | None
    stale: bool


@dataclass(frozen=True)
class SMSGateHealth:
    configured: bool
    server_reachable: bool
    credentials_valid: bool
    devices: tuple[DeviceStatus, ...]
    missing_webhooks: tuple[str, ...]
    phone_server_address: str
    problems: tuple[str, ...]

    @property
    def healthy(self) -> bool:
        return bool(
            self.configured
            and self.server_reachable
            and self.credentials_valid
            and self.devices
            and not self.problems
        )


def _parse_last_seen(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _phone_server_address() -> str:
    public_url = str(get_settings().sms_gate_public_url or "").strip()
    return public_url.rstrip("/") + "/api/mobile/v1" if public_url else ""


def _is_local_host(url: str) -> bool:
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return False
    return host in LOCAL_HOSTS or host.endswith(".localhost")


def _webhook_problems() -> list[str]:
    webhook_url = _webhook_url()
    if webhook_url is None or _is_local_host(webhook_url):
        return [
            "The phone cannot reach MyPortal yet; set PUBLIC_BASE_URL or PORTAL_URL "
            "to the portal's public https address."
        ]
    if not webhook_url.lower().startswith("https://"):
        return [
            "The phone only delivers messages to an https:// address; "
            "set PUBLIC_BASE_URL or PORTAL_URL to the portal's https address."
        ]
    return []


def _not_set_up_problem() -> str:
    settings = get_settings()
    has_credentials = all(
        str(getattr(settings, name, "") or "").strip()
        for name in ("sms_gate_url", "sms_gate_username", "sms_gate_password")
    )
    if has_credentials:
        return (
            "SMS Gate is not set up: enter the end-to-end encryption passphrase "
            "shown in the phone app (SMS_GATE_E2E_PASSPHRASE)."
        )
    return "SMS Gate is not set up: enter the SMS Gate username and password shown in the phone app."


async def check_health(
    client: SMSGateClient | None = None, *, now: datetime | None = None
) -> SMSGateHealth:
    address = _phone_server_address()
    config = load_config()
    if config is None:
        return SMSGateHealth(
            configured=False,
            server_reachable=False,
            credentials_valid=False,
            devices=(),
            missing_webhooks=(),
            phone_server_address=address,
            problems=(_not_set_up_problem(), *_webhook_problems()),
        )
    client = client or SMSGateClient(config)
    now = now or datetime.now(timezone.utc)
    problems: list[str] = []
    devices: list[DeviceStatus] = []
    missing: list[str] = []
    credentials_valid = False

    reachable = await client.server_ready()
    if not reachable:
        problems.append("MyPortal could not reach the SMS Gate server.")
    else:
        try:
            raw_devices = await client.list_devices()
            credentials_valid = True
        except SMSGateError as exc:
            raw_devices = []
            if exc.status_code == 401:
                problems.append(
                    "MyPortal could not sign in to SMS Gate; check SMS_GATE_USERNAME and SMS_GATE_PASSWORD."
                )
            else:
                credentials_valid = exc.status_code is not None
                problems.append("SMS Gate could not list the connected phones.")
        if credentials_valid:
            for item in raw_devices:
                if not isinstance(item, dict):
                    continue
                last_seen = _parse_last_seen(item.get("lastSeen"))
                stale = last_seen is None or now - last_seen > DEVICE_STALE_AFTER
                name = str(item.get("name") or item.get("id") or "Phone")
                devices.append(DeviceStatus(str(item.get("id") or ""), name, last_seen, stale))
            if not devices and not problems:
                problems.append("No phone is connected to SMS Gate yet.")
            for device in devices:
                if device.stale:
                    if device.last_seen is None:
                        problems.append(f"{device.name} has not been seen by SMS Gate.")
                    else:
                        minutes = int((now - device.last_seen).total_seconds() // 60)
                        problems.append(f"{device.name} was last seen {minutes} minutes ago.")
            try:
                registered = {
                    str(hook.get("id")) for hook in await client.list_webhooks() if isinstance(hook, dict)
                }
            except SMSGateError:
                problems.append("MyPortal could not read the webhook list from SMS Gate.")
            else:
                missing = [
                    f"myportal-{event.replace(':', '-')}"
                    for event in WEBHOOK_EVENTS
                    if f"myportal-{event.replace(':', '-')}" not in registered
                ]
                if missing:
                    problems.append(
                        "MyPortal's webhooks are not registered with SMS Gate yet; they are retried every 15 minutes."
                    )
                    reason = last_error()
                    if reason:
                        problems.append(f"The last registration attempt failed: {reason}.")

    problems.extend(_webhook_problems())

    return SMSGateHealth(
        configured=True,
        server_reachable=reachable,
        credentials_valid=credentials_valid,
        devices=tuple(devices),
        missing_webhooks=tuple(missing),
        phone_server_address=address,
        problems=tuple(problems),
    )


__all__ = ["DEVICE_STALE_AFTER", "DeviceStatus", "SMSGateHealth", "check_health"]
