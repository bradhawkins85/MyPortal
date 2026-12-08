import asyncio
import base64
import json

import httpx
import pytest

from app.core.config import get_settings
from app.security import sms_crypto
from app.services.sms_gate import config as gate_config
from app.services.sms_gate import e2e
from app.services.sms_gate.client import OutboundAttachment, SMSGateClient, SMSGateError

CFG = gate_config.SMSGateConfig(
    base_url="https://gate.example.com",
    username="user",
    password="pass",
    passphrase="secret-pass",
    signing_key="sign",
)


def _client(handler):
    return SMSGateClient(CFG, transport=httpx.MockTransport(handler))


def test_send_text_encrypts_numbers_and_text():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["request"] = request
        return httpx.Response(202, json={"id": "msg-1"})

    result = asyncio.run(_client(handler).send(["+61400000000"], "hi \U0001F600"))
    assert result == "msg-1"
    request = seen["request"]
    assert str(request.url) == "https://gate.example.com/api/3rdparty/v1/messages"
    expected = "Basic " + base64.b64encode(b"user:pass").decode()
    assert request.headers["authorization"] == expected
    body = json.loads(request.content)
    assert body["isEncrypted"] is True
    assert e2e.decrypt(body["phoneNumbers"][0], "secret-pass") == "+61400000000"
    assert e2e.decrypt(body["textMessage"]["text"], "secret-pass") == "hi \U0001F600"
    assert "mmsMessage" not in body


def test_send_mms_shape():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"id": "msg-2"})

    att = OutboundAttachment("pic.png", "image/png", b"\x89PNG\x00\x01")
    result = asyncio.run(_client(handler).send(["0400"], "see", [att]))
    assert result == "msg-2"
    body = seen["body"]
    assert "textMessage" not in body
    mms = body["mmsMessage"]
    assert e2e.decrypt(mms["text"], "secret-pass") == "see"
    entry = mms["attachments"][0]
    assert entry["contentType"] == "image/png"
    assert e2e.decrypt(entry["name"], "secret-pass") == "pic.png"
    assert base64.b64decode(e2e.decrypt(entry["data"], "secret-pass")) == b"\x89PNG\x00\x01"


def test_upsert_webhook_and_signing_key():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={})

    client = _client(handler)
    asyncio.run(client.upsert_webhook("portal", "https://p.example.com/hook", "sms:received"))
    asyncio.run(client.set_webhook_signing_key("k1"))
    assert calls[0] == (
        "POST",
        "/api/3rdparty/v1/webhooks",
        {"id": "portal", "url": "https://p.example.com/hook", "event": "sms:received"},
    )
    assert calls[1] == ("PATCH", "/api/3rdparty/v1/settings", {"webhooks": {"signing_key": "k1"}})
    assert all("passphrase" not in json.dumps(c[2]) for c in calls)


def test_list_devices():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/3rdparty/v1/devices"
        return httpx.Response(200, json=[{"id": "d1"}])

    assert asyncio.run(_client(handler).list_devices()) == [{"id": "d1"}]


def test_inbox_attachment_decrypts_encrypted_body():
    raw = b"\xff\xd8jpeg-bytes"
    token = e2e.encrypt(base64.b64encode(raw).decode(), "secret-pass", iterations=1000)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/3rdparty/v1/inbox/m1/attachments/2"
        return httpx.Response(200, content=token.encode())

    assert asyncio.run(_client(handler).get_inbox_attachment("m1", 2)) == raw


def test_inbox_attachment_returns_raw_when_not_encrypted():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"plain-bytes")

    assert asyncio.run(_client(handler).get_inbox_attachment("m1", 0)) == b"plain-bytes"


def test_http_error_raises_without_body_echo():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="boom +61400000000 secret text")

    with pytest.raises(SMSGateError) as excinfo:
        asyncio.run(_client(handler).send(["+61400000000"], "secret text"))
    assert excinfo.value.status_code == 500
    assert "61400000000" not in str(excinfo.value)
    assert "secret text" not in str(excinfo.value)


def test_transport_error_wrapped():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("nope")

    with pytest.raises(SMSGateError) as excinfo:
        asyncio.run(_client(handler).list_devices())
    assert excinfo.value.status_code is None


def _set_env(monkeypatch, **values):
    for name in (
        "SMS_GATE_URL",
        "SMS_GATE_USERNAME",
        "SMS_GATE_PASSWORD",
        "SMS_GATE_E2E_PASSPHRASE",
        "SMS_GATE_WEBHOOK_SIGNING_KEY",
    ):
        monkeypatch.setenv(name, values.get(name, ""))
    get_settings.cache_clear()


def test_load_config_none_when_incomplete(monkeypatch):
    _set_env(monkeypatch, SMS_GATE_URL="https://g", SMS_GATE_USERNAME="u", SMS_GATE_PASSWORD="p")
    try:
        assert gate_config.load_config() is None
    finally:
        get_settings.cache_clear()


def test_load_config_complete_strips_slash(monkeypatch):
    _set_env(
        monkeypatch,
        SMS_GATE_URL="https://g.example.com/",
        SMS_GATE_USERNAME="u",
        SMS_GATE_PASSWORD="p",
        SMS_GATE_E2E_PASSPHRASE="pp",
    )
    try:
        cfg = gate_config.load_config()
        assert cfg is not None
        assert cfg.base_url == "https://g.example.com"
        assert cfg.signing_key == ""
    finally:
        get_settings.cache_clear()


def test_require_config_raises_when_missing(monkeypatch):
    _set_env(monkeypatch)
    try:
        with pytest.raises(gate_config.SMSGateNotConfigured):
            gate_config.require_config()
    finally:
        get_settings.cache_clear()


def test_require_config_reraises_crypto_not_configured(monkeypatch):
    _set_env(
        monkeypatch,
        SMS_GATE_URL="https://g",
        SMS_GATE_USERNAME="u",
        SMS_GATE_PASSWORD="p",
        SMS_GATE_E2E_PASSPHRASE="pp",
    )

    def boom() -> None:
        raise sms_crypto.SMSCryptoNotConfigured("missing")

    monkeypatch.setattr(sms_crypto, "ensure_configured", boom)
    try:
        with pytest.raises(gate_config.SMSGateNotConfigured):
            gate_config.require_config()
    finally:
        get_settings.cache_clear()


def test_inbox_attachment_quotes_message_id():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["raw_path"] = request.url.raw_path
        return httpx.Response(200, content=b"x")

    asyncio.run(_client(handler).get_inbox_attachment("a/../b?x=1", 0))
    assert b"a%2F..%2Fb%3Fx%3D1" in seen["raw_path"]
