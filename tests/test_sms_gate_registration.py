import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.sms_gate import config as gate_config
from app.services.sms_gate import registration

CFG = gate_config.SMSGateConfig(
    base_url="https://gate.example.com",
    username="user",
    password="pass",
    passphrase="secret-pass",
    signing_key="sign",
)


class FakeClient:
    def __init__(self):
        self.calls = []

    async def set_webhook_signing_key(self, key):
        self.calls.append(("key", key))

    async def upsert_webhook(self, webhook_id, url, event):
        self.calls.append(("upsert", webhook_id, url, event))


def _patch(monkeypatch, *, config=CFG, public_base_url=None, portal_url=None):
    monkeypatch.setattr(registration, "load_config", lambda: config)
    monkeypatch.setattr(
        registration,
        "get_settings",
        lambda: SimpleNamespace(public_base_url=public_base_url, portal_url=portal_url),
    )


def test_register_webhooks_ids_and_url(monkeypatch):
    _patch(monkeypatch, portal_url="https://portal.example.com/")
    client = FakeClient()
    ids = asyncio.run(registration.register_webhooks(client))
    assert ids == [
        "myportal-sms-received",
        "myportal-mms-downloaded",
        "myportal-sms-sent",
        "myportal-sms-delivered",
        "myportal-sms-failed",
    ]
    assert client.calls[0] == ("key", "sign")
    upserts = client.calls[1:]
    assert [c[3] for c in upserts] == list(registration.WEBHOOK_EVENTS)
    for call in upserts:
        assert call[2] == "https://portal.example.com/api/integration-modules/sms-gate/webhook"


def test_public_base_url_takes_precedence(monkeypatch):
    _patch(monkeypatch, public_base_url="https://public.example.com//", portal_url="https://portal.example.com")
    client = FakeClient()
    asyncio.run(registration.register_webhooks(client))
    assert client.calls[1][2] == "https://public.example.com/api/integration-modules/sms-gate/webhook"


def test_register_skips_when_not_configured(monkeypatch):
    _patch(monkeypatch, config=None, portal_url="https://portal.example.com")
    client = FakeClient()
    assert asyncio.run(registration.register_webhooks(client)) == []
    assert client.calls == []


def test_register_skips_without_portal_url(monkeypatch):
    _patch(monkeypatch)
    client = FakeClient()
    assert asyncio.run(registration.register_webhooks(client)) == []
    assert client.calls == []


def test_register_skips_without_signing_key(monkeypatch):
    cfg = gate_config.SMSGateConfig(**{**CFG.__dict__, "signing_key": ""})
    _patch(monkeypatch, config=cfg, portal_url="https://portal.example.com")
    client = FakeClient()
    assert asyncio.run(registration.register_webhooks(client)) == []
    assert client.calls == []


def test_registration_loop_logs_failures_and_continues(monkeypatch):
    attempts = []

    async def fake_register():
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("boom")
        return []

    async def fake_sleep(_seconds):
        if len(attempts) >= 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(registration, "_register_once", fake_register)
    monkeypatch.setattr(registration.asyncio, "sleep", fake_sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(registration.run_registration_loop(1))
    assert len(attempts) == 2


def test_sms_gate_webhook_is_ip_whitelist_exempt():
    source = (Path(__file__).resolve().parents[1] / "app" / "main.py").read_text(encoding="utf-8")
    start = source.index("exempt_paths = [")
    end = source.index("]", start)
    assert '"/api/integration-modules/sms-gate/webhook"' in source[start:end]
