import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.dependencies.auth import require_super_admin
from app.features.sms_gateway import health as health_router_module
from app.services.sms_gate import config as gate_config
from app.services.sms_gate import health, registration
from app.services.sms_gate.client import SMSGateClient

CFG = gate_config.SMSGateConfig(
    base_url="https://gate.example.com",
    username="user",
    password="pass",
    passphrase="secret-pass",
    signing_key="sign",
)
NOW = datetime(2026, 12, 8, 10, 20, tzinfo=timezone.utc)
ALL_HOOKS = [
    {"id": f"myportal-{e.replace(':', '-')}"} for e in registration.WEBHOOK_EVENTS
]
DEVICE = {"id": "d1", "name": "Office phone", "lastSeen": "2026-12-08T10:00:00Z"}


def _patch(
    monkeypatch,
    *,
    config=CFG,
    base="https://portal.example.com",
    public="https://portal.example.com/sms-gate",
    portal=None,
    **gate_settings,
):
    monkeypatch.setattr(health, "load_config", lambda: config)
    monkeypatch.setattr(
        health,
        "get_settings",
        lambda: SimpleNamespace(sms_gate_public_url=public, **gate_settings),
    )
    monkeypatch.setattr(
        registration,
        "get_settings",
        lambda: SimpleNamespace(public_base_url=base, portal_url=portal),
    )


def _client(handler):
    return SMSGateClient(CFG, transport=httpx.MockTransport(handler))


def _handler(devices=(DEVICE,), hooks=ALL_HOOKS, devices_status=200):
    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/health/ready":
            return httpx.Response(200, json={"status": "pass"})
        if path.endswith("/devices"):
            return httpx.Response(devices_status, json=list(devices))
        if path.endswith("/webhooks"):
            return httpx.Response(200, json=list(hooks))
        return httpx.Response(404)

    return handle


def _run(client):
    return asyncio.run(health.check_health(client, now=NOW))


def test_not_configured(monkeypatch):
    _patch(monkeypatch, config=None)
    result = _run(None)
    assert result.configured is False
    assert result.healthy is False
    assert result.problems == (
        "SMS Gate is not set up: enter the SMS Gate username and password shown in the phone app.",
    )


def test_url_without_credentials_asks_for_username_and_password(monkeypatch):
    _patch(monkeypatch, config=None, sms_gate_url="http://127.0.0.1:3100", sms_gate_username="", sms_gate_password="")
    result = _run(None)
    assert result.problems == (
        "SMS Gate is not set up: enter the SMS Gate username and password shown in the phone app.",
    )


def test_credentials_without_passphrase_asks_for_passphrase(monkeypatch):
    _patch(monkeypatch, config=None, sms_gate_url="http://127.0.0.1:3100", sms_gate_username="u", sms_gate_password="p")
    result = _run(None)
    assert result.configured is False
    assert "SMS_GATE_E2E_PASSPHRASE" in result.problems[0]
    assert "username and password" not in result.problems[0]


@pytest.mark.parametrize(
    "base,portal",
    [
        ("", None),
        ("", ""),
        ("https://localhost:8000", None),
        ("", "https://127.0.0.1"),
        ("http://[::1]:8000", None),
    ],
)
def test_missing_or_localhost_webhook_base_is_a_problem(monkeypatch, base, portal):
    _patch(monkeypatch, base=base, portal=portal)
    result = _run(_client(_handler()))
    assert any("cannot reach MyPortal" in p for p in result.problems)
    assert result.healthy is False


def test_missing_webhook_base_reported_before_credentials(monkeypatch):
    _patch(monkeypatch, config=None, base="", sms_gate_url="http://127.0.0.1:3100")
    result = _run(None)
    assert any("cannot reach MyPortal" in p for p in result.problems)


def test_healthy_server_with_recent_device(monkeypatch):
    _patch(monkeypatch)
    result = _run(_client(_handler()))
    assert result.healthy is True
    assert result.problems == ()
    assert result.phone_server_address == "https://portal.example.com/sms-gate/api/mobile/v1"
    assert result.devices[0].stale is False


def test_stale_device_reported(monkeypatch):
    _patch(monkeypatch)
    device = {**DEVICE, "lastSeen": "2026-12-08T08:20:00Z"}
    result = _run(_client(_handler(devices=(device,))))
    assert result.devices[0].stale is True
    assert any("Office phone" in p and "120 minutes" in p for p in result.problems)
    assert result.healthy is False


def test_bad_credentials(monkeypatch):
    _patch(monkeypatch)
    result = _run(_client(_handler(devices_status=401)))
    assert result.credentials_valid is False
    assert result.server_reachable is True
    assert any("SMS_GATE_USERNAME" in p for p in result.problems)


def test_server_down(monkeypatch):
    _patch(monkeypatch)

    def boom(request):
        raise httpx.ConnectError("down")

    result = _run(_client(boom))
    assert result.server_reachable is False
    assert result.healthy is False


def test_missing_webhooks_listed(monkeypatch):
    _patch(monkeypatch)
    result = _run(_client(_handler(hooks=[{"id": "myportal-sms-received"}])))
    assert result.missing_webhooks == (
        "myportal-mms-downloaded",
        "myportal-sms-sent",
        "myportal-sms-delivered",
        "myportal-sms-failed",
    )
    assert any("webhooks are not registered" in p for p in result.problems)


def test_failed_registration_reason_is_reported(monkeypatch):
    from app.services.sms_gate import registration

    _patch(monkeypatch)
    monkeypatch.setattr(registration._status, "last_error", "SMS Gate returned HTTP 400 for POST /webhooks")
    result = _run(_client(_handler(hooks=[])))
    assert any(
        p == "The last registration attempt failed: SMS Gate returned HTTP 400 for POST /webhooks." for p in result.problems
    )


def test_no_devices_is_a_problem(monkeypatch):
    _patch(monkeypatch)
    result = _run(_client(_handler(devices=())))
    assert "No phone is connected to SMS Gate yet." in result.problems


def test_http_portal_url_is_a_problem(monkeypatch):
    _patch(monkeypatch, base="http://portal.local")
    result = _run(_client(_handler()))
    assert any("https://" in p for p in result.problems)
    assert result.healthy is False


def test_health_endpoint_requires_super_admin_and_serialises(monkeypatch):
    result = health.SMSGateHealth(
        configured=True,
        server_reachable=True,
        credentials_valid=True,
        devices=(health.DeviceStatus("d1", "Office phone", datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc), False),),
        missing_webhooks=(),
        phone_server_address="https://portal.example.com/sms-gate/api/mobile/v1",
        problems=(),
    )

    async def fake_check():
        return result

    monkeypatch.setattr(health_router_module, "check_health", fake_check)
    app = FastAPI()
    app.include_router(health_router_module.router)
    url = "/api/integration-modules/sms-gate/health"

    assert TestClient(app).get(url).status_code in (401, 403)

    app.dependency_overrides[require_super_admin] = lambda: {"id": 1, "is_super_admin": True}
    response = TestClient(app).get(url)
    assert response.status_code == 200
    body = response.json()
    assert body["healthy"] is True
    assert body["devices"][0]["last_seen"] == "2026-12-08T10:00:00+00:00"


def test_health_endpoint_forbids_non_super_admin(monkeypatch):
    from app.api.dependencies import auth as auth_dependencies

    async def fake_check():
        raise AssertionError("health checked for a non-super-admin")

    monkeypatch.setattr(health_router_module, "check_health", fake_check)
    app = FastAPI()
    app.include_router(health_router_module.router)
    app.dependency_overrides[auth_dependencies.get_current_user] = lambda: {
        "id": 2,
        "is_super_admin": False,
    }
    response = TestClient(app).get("/api/integration-modules/sms-gate/health")
    assert response.status_code == 403
