"""Signed SMS Gate webhook: signatures, dedupe, MMS attachments and status."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import time
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.api.dependencies.modules import require_module_enabled
from app.features.receive_sms.routes import FiledSMS
from app.features.sms_gateway import webhook
from app.services import webhook_monitor
from app.services.incoming_webhooks import IncomingWebhookMonitorMiddleware
from app.services.sms_gate import config as gate_config
from app.services.sms_gate.client import SMSGateError

KEY = "test-signing-key"
CFG = gate_config.SMSGateConfig(
    base_url="https://gate.example.com",
    username="user",
    password="pass",
    passphrase="secret-pass",
    signing_key=KEY,
)
URL = "/api/integration-modules/sms-gate/webhook"


def _sign(body: bytes, timestamp: str, key: str = KEY) -> str:
    return hmac.new(key.encode("utf-8"), body + timestamp.encode("utf-8"), hashlib.sha256).hexdigest()


def _request(event: str, payload: dict, *, ts: int | None = None, key: str = KEY) -> tuple[bytes, dict]:
    body = json.dumps(
        {"id": "evt-1", "webhookId": "mp-sms", "event": event, "deviceId": "dev-1", "payload": payload}
    ).encode("utf-8")
    timestamp = str(int(time.time()) if ts is None else ts)
    headers = {
        "Content-Type": "application/json",
        "X-Timestamp": timestamp,
        "X-Signature": _sign(body, timestamp, key),
    }
    return body, headers


def _sms_payload(message_id: str = "m-1", text: str = "Hello there") -> dict:
    return {
        "messageId": message_id,
        "sender": "+61400123456",
        "recipient": "+61400999000",
        "simNumber": 1,
        "message": text,
        "receivedAt": "2026-12-08T10:15:00.000+10:00",
    }


def _mms_payload(attachments: list[dict], *, subject: str | None = "Photo", body: str | None = "See this") -> dict:
    return {
        "messageId": "mms-1",
        "sender": "+61400123456",
        "recipient": "+61400999000",
        "simNumber": 1,
        "subject": subject,
        "body": body,
        "attachments": attachments,
        "receivedAt": "2026-12-08T10:15:00.000+10:00",
    }


class FakeClient:
    def __init__(self, data: dict | None = None, error: Exception | None = None):
        self.data = data or {}
        self.error = error
        self.calls: list[tuple[str, int]] = []

    async def get_inbox_attachment(self, message_id: str, part_id: int) -> bytes:
        self.calls.append((message_id, part_id))
        if self.error:
            raise self.error
        return self.data[part_id]


@pytest.fixture
def env(monkeypatch):
    state: dict = {
        "rows": [],
        "updates": [],
        "filed": [],
        "receive_enabled": True,
        "client": FakeClient(),
        "file_error": None,
        "create_error": None,
        "locks_seen": [],
        "stored": [],
        "store_error": None,
    }
    locks: dict[str, asyncio.Lock] = {}

    @asynccontextmanager
    async def acquire_lock(name, timeout=10):
        state["locks_seen"].append(name)
        lock = locks.setdefault(name, asyncio.Lock())
        async with lock:
            yield True

    async def create_message(**kwargs):
        if state["create_error"]:
            raise state["create_error"]
        state["rows"].append({"id": len(state["rows"]) + 1, **kwargs})
        return len(state["rows"])

    async def find_by_gateway_message(direction, gateway_message_id, phone_fingerprint=None):
        return [
            row
            for row in state["rows"]
            if row["direction"] == direction
            and row.get("gateway_message_id") == gateway_message_id
            and (phone_fingerprint is None or row.get("phone_fingerprint") == phone_fingerprint)
        ]

    async def update_status(message_id, **kwargs):
        state["updates"].append({"id": message_id, **kwargs})

    async def file_inbound_sms(message):
        # Yield so a concurrent duplicate gets the chance to race us.
        await asyncio.sleep(0.01)
        if state["file_error"]:
            raise state["file_error"]
        state["filed"].append(message)
        return FiledSMS(action="created", ticket_id=42, reply_id=None, sms_day=date(2026, 12, 8), ai_choice=None)

    async def get_module(slug, *, redact=True):
        assert slug == "receive-sms"
        return {"slug": slug, "enabled": state["receive_enabled"]}

    async def store_pictures(message_ids, pictures):
        if state["store_error"]:
            raise state["store_error"]
        state["stored"].append((list(message_ids), list(pictures)))
        return len(pictures)

    monkeypatch.setattr(webhook.media_service, "store_pictures", store_pictures)
    monkeypatch.setattr(webhook, "require_config", lambda: CFG)
    monkeypatch.setattr(webhook.db, "acquire_lock", acquire_lock)
    monkeypatch.setattr(webhook.sms_messages, "create_message", create_message)
    monkeypatch.setattr(webhook.sms_messages, "find_by_gateway_message", find_by_gateway_message)
    monkeypatch.setattr(webhook.sms_messages, "update_status", update_status)
    monkeypatch.setattr(webhook, "file_inbound_sms", file_inbound_sms)
    monkeypatch.setattr(webhook.modules_service, "get_module", get_module)
    monkeypatch.setattr(webhook, "SMSGateClient", lambda config: state["client"])
    monkeypatch.setattr(webhook, "phone_fingerprint", lambda number: "fp:" + "".join(c for c in number if c.isdigit()))
    return state


def _app() -> FastAPI:
    app = FastAPI()
    app.include_router(webhook.router)

    async def enabled():
        return {"slug": "sms-gateway", "enabled": True}

    app.dependency_overrides[require_module_enabled_dependency()] = enabled
    return app


def require_module_enabled_dependency():
    return webhook.router.dependencies[0].dependency


@pytest.fixture
def client(env):
    return TestClient(_app())


# --- signature -------------------------------------------------------------


def test_verify_signature_accepts_spec_algorithm():
    body = b'{"event":"sms:received"}'
    assert webhook.verify_signature(body, "1700000000", _sign(body, "1700000000"), KEY, now=1700000100)
    assert not webhook.verify_signature(body, "1700000000", _sign(body, "1700000000"), KEY, now=1700000301)
    assert not webhook.verify_signature(body, "1700000000", _sign(body, "1700000000"), KEY, now=1699999699)
    assert not webhook.verify_signature(body, "17e8", _sign(body, "17e8"), KEY, now=1700000000)
    assert not webhook.verify_signature(body, None, _sign(body, "1700000000"), KEY, now=1700000000)
    assert not webhook.verify_signature(body, "1700000000", None, KEY, now=1700000000)
    assert not webhook.verify_signature(body, "1700000000", "zzé", KEY, now=1700000000)


def test_rejects_bad_signature(client, env):
    body, headers = _request("sms:received", _sms_payload(), key="wrong-key")
    response = client.post(URL, content=body, headers=headers)
    assert response.status_code == 401
    assert env["filed"] == [] and env["rows"] == []


def test_rejects_missing_signature(client, env):
    body, headers = _request("sms:received", _sms_payload())
    del headers["X-Signature"]
    assert client.post(URL, content=body, headers=headers).status_code == 401
    assert env["filed"] == [] and env["rows"] == []


def test_rejects_stale_timestamp(client, env):
    body, headers = _request("sms:received", _sms_payload(), ts=int(time.time()) - 301)
    response = client.post(URL, content=body, headers=headers)
    assert response.status_code == 401
    assert env["filed"] == [] and env["rows"] == []


def test_rejects_non_integer_timestamp(client, env):
    body, headers = _request("sms:received", _sms_payload())
    headers["X-Timestamp"] = "abc"
    headers["X-Signature"] = _sign(body, "abc")
    assert client.post(URL, content=body, headers=headers).status_code == 401


def test_503_when_not_configured(env, monkeypatch):
    # Real config loader with the SMS encryption keys empty.
    monkeypatch.setattr(webhook, "require_config", gate_config.require_config)
    settings = gate_config.get_settings()
    monkeypatch.setattr(settings, "sms_gate_url", "https://gate.example.com")
    monkeypatch.setattr(settings, "sms_gate_username", "user")
    monkeypatch.setattr(settings, "sms_gate_password", "pass")
    monkeypatch.setattr(settings, "sms_gate_e2e_passphrase", "secret")
    monkeypatch.setattr(settings, "sms_gate_webhook_signing_key", KEY)
    monkeypatch.setattr(settings, "sms_encryption_keys", "")
    monkeypatch.setattr(settings, "sms_encryption_active_key_id", "")
    monkeypatch.setattr(settings, "sms_fingerprint_key", "")
    body, headers = _request("sms:received", _sms_payload())
    response = TestClient(_app()).post(URL, content=body, headers=headers)
    assert response.status_code == 503
    assert env["filed"] == [] and env["rows"] == []


def test_503_when_signing_key_empty(env, monkeypatch):
    monkeypatch.setattr(webhook, "require_config", lambda: gate_config.SMSGateConfig(**{**CFG.__dict__, "signing_key": ""}))
    body, headers = _request("sms:received", _sms_payload(), key="")
    response = TestClient(_app()).post(URL, content=body, headers=headers)
    assert response.status_code == 503


def test_malformed_envelope_returns_422_without_echo(client, env):
    body = b'{"event": "sms:received", "payload": {"messageId": "m-1", "message": "secret text"}}'
    ts = str(int(time.time()))
    response = client.post(URL, content=body, headers={"X-Timestamp": ts, "X-Signature": _sign(body, ts)})
    assert response.status_code == 422
    assert "secret text" not in response.text
    assert env["filed"] == [] and env["rows"] == []


def test_invalid_json_returns_422(client, env):
    body = b"not json"
    ts = str(int(time.time()))
    response = client.post(URL, content=body, headers={"X-Timestamp": ts, "X-Signature": _sign(body, ts)})
    assert response.status_code == 422


# --- inbound SMS -----------------------------------------------------------


def test_sms_received_files_and_logs(client, env):
    body, headers = _request("sms:received", _sms_payload())
    response = client.post(URL, content=body, headers=headers)
    assert response.status_code == 200
    assert response.json() == {"status": "created", "ticket_id": 42}
    [message] = env["filed"]
    assert message.from_number == "+61400123456"
    assert message.sender_name is None
    assert message.text == "Hello there"
    assert message.received_at == datetime(2026, 12, 8, 0, 15, tzinfo=timezone.utc)
    assert message.attachments == ()
    [row] = env["rows"]
    assert row["direction"] == "inbound"
    assert row["status"] == "received"
    assert row["source"] == "sms_gate"
    assert row["gateway_message_id"] == "m-1"
    assert row["phone_number"] == "+61400123456"
    assert row["body"] == "Hello there"
    assert row["ticket_id"] == 42
    assert row["ticket_reply_id"] is None
    assert row["media_count"] == 0
    assert env["locks_seen"] == ["sms_gate_m-1"]


def test_lock_name_is_truncated_to_64_characters(client, env):
    long_id = "x" * 100
    body, headers = _request("sms:received", _sms_payload(message_id=long_id))
    assert client.post(URL, content=body, headers=headers).status_code == 200
    assert env["locks_seen"] == [f"sms_gate_{long_id}"[:64]]


def test_duplicate_delivery_filed_once(env):
    body, headers = _request("sms:received", _sms_payload())

    async def _run():
        transport = httpx.ASGITransport(app=_app())
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            return await asyncio.gather(
                http.post(URL, content=body, headers=headers),
                http.post(URL, content=body, headers=headers),
            )

    responses = asyncio.run(_run())
    assert [r.status_code for r in responses] == [200, 200]
    statuses = sorted(r.json()["status"] for r in responses)
    assert statuses == ["created", "duplicate"]
    assert len(env["filed"]) == 1
    assert len(env["rows"]) == 1


def test_filing_failure_returns_500_and_logs_nothing(client, env):
    env["file_error"] = HTTPException(status_code=500, detail="Failed to process inbound SMS")
    body, headers = _request("sms:received", _sms_payload())
    response = client.post(URL, content=body, headers=headers)
    assert response.status_code == 500
    assert env["rows"] == []


def test_unexpected_filing_error_returns_500(client, env):
    env["file_error"] = RuntimeError("boom with Hello there")
    body, headers = _request("sms:received", _sms_payload())
    response = client.post(URL, content=body, headers=headers)
    assert response.status_code == 500
    assert "Hello there" not in response.text
    assert env["rows"] == []


def test_log_insert_failure_after_filing_returns_500(client, env):
    env["create_error"] = RuntimeError("db down")
    body, headers = _request("sms:received", _sms_payload())
    response = client.post(URL, content=body, headers=headers)
    assert response.status_code == 500
    assert len(env["filed"]) == 1


def test_receive_sms_disabled_logs_only(client, env):
    env["receive_enabled"] = False
    body, headers = _request("sms:received", _sms_payload())
    response = client.post(URL, content=body, headers=headers)
    assert response.status_code == 200
    assert response.json() == {"status": "logged", "ticket_id": None}
    assert env["filed"] == []
    [row] = env["rows"]
    assert row.get("ticket_id") is None
    assert row["gateway_message_id"] == "m-1"
    assert row["body"] == "Hello there"


def test_receive_sms_missing_module_logs_only(client, env, monkeypatch):
    async def get_module(slug, *, redact=True):
        return None

    monkeypatch.setattr(webhook.modules_service, "get_module", get_module)
    body, headers = _request("sms:received", _sms_payload())
    response = client.post(URL, content=body, headers=headers)
    assert response.json()["status"] == "logged"
    assert env["filed"] == []


def test_lock_not_acquired_returns_503(client, env, monkeypatch):
    @asynccontextmanager
    async def busy_lock(name, timeout=10):
        yield False

    monkeypatch.setattr(webhook.db, "acquire_lock", busy_lock)
    body, headers = _request("sms:received", _sms_payload())
    assert client.post(URL, content=body, headers=headers).status_code == 503
    assert env["filed"] == [] and env["rows"] == []


# --- inbound MMS -----------------------------------------------------------


def test_mms_uses_inline_and_fetches_missing_attachment_data(client, env):
    env["client"] = FakeClient(data={2: b"fetched-bytes"})
    attachments = [
        {"partId": 1, "contentType": "image/jpeg", "name": "a.jpg", "size": 3, "data": base64.b64encode(b"abc").decode()},
        {"partId": 2, "contentType": "image/png", "name": "b.png", "size": 13, "data": None},
    ]
    body, headers = _request("mms:downloaded", _mms_payload(attachments))
    response = client.post(URL, content=body, headers=headers)
    assert response.status_code == 200
    assert env["client"].calls == [("mms-1", 2)]
    [message] = env["filed"]
    assert message.text == "Photo\nSee this"
    assert [(a.filename, a.content_type, a.data) for a in message.attachments] == [
        ("a.jpg", "image/jpeg", b"abc"),
        ("b.png", "image/png", b"fetched-bytes"),
    ]
    [row] = env["rows"]
    assert row["media_count"] == 2
    assert row["body"] == "Photo\nSee this"


def test_mms_drops_empty_text_parts(client, env):
    attachments = [{"partId": 1, "contentType": "image/jpeg", "name": "", "size": 3, "data": base64.b64encode(b"abc").decode()}]
    body, headers = _request("mms:downloaded", _mms_payload(attachments, subject=None, body=""))
    assert client.post(URL, content=body, headers=headers).status_code == 200
    assert env["filed"][0].text == ""


def test_mms_fetch_failure_returns_502_and_files_nothing(client, env):
    env["client"] = FakeClient(error=SMSGateError("SMS Gate returned HTTP 500", 500))
    attachments = [{"partId": 7, "contentType": "image/jpeg", "name": "a.jpg", "size": 3, "data": None}]
    body, headers = _request("mms:downloaded", _mms_payload(attachments))
    response = client.post(URL, content=body, headers=headers)
    assert response.status_code == 502
    assert env["filed"] == [] and env["rows"] == []


def test_mms_invalid_base64_returns_502_and_files_nothing(client, env):
    attachments = [{"partId": 1, "contentType": "image/jpeg", "name": "a.jpg", "size": 3, "data": "!!not-base64!!"}]
    body, headers = _request("mms:downloaded", _mms_payload(attachments))
    assert client.post(URL, content=body, headers=headers).status_code == 502
    assert env["filed"] == [] and env["rows"] == []


def test_mms_duplicate_does_not_refetch(client, env):
    env["client"] = FakeClient(data={2: b"x"})
    attachments = [{"partId": 2, "contentType": "image/png", "name": "b.png", "size": 1, "data": None}]
    body, headers = _request("mms:downloaded", _mms_payload(attachments))
    assert client.post(URL, content=body, headers=headers).json()["status"] == "created"
    assert client.post(URL, content=body, headers=headers).json() == {"status": "duplicate"}
    assert env["client"].calls == [("mms-1", 2)]
    assert len(env["filed"]) == 1


# --- delivery status -------------------------------------------------------


def _outbound(env, *, gateway_id="g-1", number="+61400123456", status="queued"):
    env["rows"].append(
        {
            "id": len(env["rows"]) + 1,
            "direction": "outbound",
            "gateway_message_id": gateway_id,
            "phone_fingerprint": "fp:" + "".join(c for c in number if c.isdigit()),
            "status": status,
        }
    )
    return len(env["rows"])


def _status_payload(event_time_key: str, *, recipient="+61400123456", **extra) -> dict:
    return {
        "messageId": "g-1",
        "sender": "+61400999000",
        "recipient": recipient,
        "simNumber": 1,
        event_time_key: "2026-12-08T10:20:00.000+10:00",
        **extra,
    }


def test_delivery_status_updates_matching_row(client, env):
    _outbound(env, number="+61400000001")
    target = _outbound(env, number="+61400123456")
    body, headers = _request("sms:delivered", _status_payload("deliveredAt"))
    response = client.post(URL, content=body, headers=headers)
    assert response.status_code == 200
    assert [u["id"] for u in env["updates"]] == [target]
    assert env["updates"][0]["status"] == "delivered"
    assert env["updates"][0]["at"] == datetime(2026, 12, 8, 0, 20, tzinfo=timezone.utc)


def test_legacy_receipt_updates_only_its_recipient_and_logs_safe_details(env, monkeypatch):
    logged = AsyncMock()
    monkeypatch.setattr(webhook_monitor, "log_incoming_webhook", logged)
    app = _app()
    app.add_middleware(IncomingWebhookMonitorMiddleware)
    _outbound(env, number="+61400000001")
    target = _outbound(env, number="+61400123456")
    payload = _status_payload("deliveredAt")
    payload["phoneNumber"] = payload.pop("recipient")
    body, headers = _request("sms:delivered", payload)

    with TestClient(app) as client:
        assert client.post(URL, content=body, headers=headers).json() == {"status": "updated", "updated": 1}
        assert [update["id"] for update in env["updates"]] == [target]
        logged.assert_awaited_once()
        receipt = logged.await_args.kwargs
        assert receipt["name"] == "SMS Gate delivery receipt"
        assert receipt["payload"] == {
            "event": "sms:delivered", "delivery_status": "delivered", "sms_message_ids": [target],
            "redacted": True, "bytes": len(body),
        }
        assert receipt["headers"]["x-signature"] == "***REDACTED***"

        logged.reset_mock()
        headers["X-Signature"] = "0" * 64
        assert client.post(URL, content=body, headers=headers).status_code == 401
        logged.assert_awaited_once()
        rejected = logged.await_args.kwargs
        assert rejected["name"] == "SMS Gate incoming callback"
        assert rejected["payload"] == {"redacted": True, "bytes": len(body)}
        assert rejected["headers"]["x-signature"] == "***REDACTED***"


def test_delivery_status_updates_row_with_reformatted_number(client, env):
    row_id = _outbound(env, number="+61400123456")
    body, headers = _request("sms:delivered", _status_payload("deliveredAt", recipient="0400123456"))
    response = client.post(URL, content=body, headers=headers)
    assert response.status_code == 200
    assert [(u["id"], u["status"]) for u in env["updates"]] == [(row_id, "delivered")]


def test_reformatted_number_with_several_rows_is_ignored(client, env):
    _outbound(env, number="+61400000001")
    _outbound(env, number="+61400123456")
    body, headers = _request("sms:delivered", _status_payload("deliveredAt", recipient="0400123456"))
    response = client.post(URL, content=body, headers=headers)
    assert response.json() == {"status": "ignored"}
    assert env["updates"] == []


def test_sent_status_updates_row(client, env):
    row_id = _outbound(env)
    body, headers = _request("sms:sent", _status_payload("sentAt"))
    assert client.post(URL, content=body, headers=headers).status_code == 200
    assert [(u["id"], u["status"], u.get("error")) for u in env["updates"]] == [(row_id, "sent", None)]


def test_late_sent_does_not_downgrade_delivered(client, env):
    _outbound(env, status="delivered")
    body, headers = _request("sms:sent", _status_payload("sentAt"))
    assert client.post(URL, content=body, headers=headers).status_code == 200
    assert env["updates"] == []


def test_failed_status_records_reason(client, env):
    row_id = _outbound(env)
    body, headers = _request("sms:failed", _status_payload("failedAt", reason="RESULT_ERROR_GENERIC_FAILURE"))
    assert client.post(URL, content=body, headers=headers).status_code == 200
    [update] = env["updates"]
    assert update["id"] == row_id
    assert update["status"] == "failed"
    assert update["error"] == "RESULT_ERROR_GENERIC_FAILURE"


def test_status_for_unknown_message_is_ignored(client, env):
    body, headers = _request("sms:delivered", _status_payload("deliveredAt"))
    response = client.post(URL, content=body, headers=headers)
    assert response.status_code == 200
    assert response.json() == {"status": "ignored"}


def test_unknown_event_ignored(client, env):
    body, headers = _request("system:ping", {"health": "pass"})
    response = client.post(URL, content=body, headers=headers)
    assert response.status_code == 200
    assert response.json() == {"status": "ignored"}
    assert env["filed"] == [] and env["rows"] == [] and env["updates"] == []


def test_route_is_guarded_by_sms_gateway_module():
    [dependency] = webhook.router.dependencies
    assert dependency.dependency.__qualname__ == require_module_enabled("sms-gateway").__qualname__


def test_webhook_is_exempt_from_session_csrf():
    """SMS Gate authenticates with its signature; it has no portal session."""
    from app.main import app as main_app
    from app.security.csrf import CSRFMiddleware

    csrf = next(m for m in main_app.user_middleware if m.cls is CSRFMiddleware)
    assert "/api/integration-modules/sms-gate/webhook" in csrf.kwargs.get("exempt_paths", ())


# --- permanently unfileable messages (ruling R6) ---------------------------


def test_alphanumeric_sender_is_rejected_with_200_and_not_stored(client, env, monkeypatch):
    warnings: list[tuple[str, dict]] = []
    monkeypatch.setattr(webhook, "log_warning", lambda message, **meta: warnings.append((message, meta)))
    payload = {**_sms_payload(text="Your code is 123456"), "sender": "MYBANK"}
    body, headers = _request("sms:received", payload)
    response = client.post(URL, content=body, headers=headers)
    assert response.status_code == 200
    assert response.json() == {"status": "rejected", "reason": "no_sender_number"}
    assert env["filed"] == [] and env["rows"] == []
    [(_, meta)] = warnings
    assert meta["message_id"] == "m-1"
    assert meta["event"] == "sms:received"
    assert "123456" not in repr(warnings) and "MYBANK" not in repr(warnings)


def test_empty_sms_is_rejected_logged_and_deduped(client, env, monkeypatch):
    warnings: list[tuple[str, dict]] = []
    monkeypatch.setattr(webhook, "log_warning", lambda message, **meta: warnings.append((message, meta)))
    body, headers = _request("sms:received", _sms_payload(text="   "))
    first = client.post(URL, content=body, headers=headers)
    assert first.status_code == 200
    assert first.json() == {"status": "rejected", "reason": "empty"}
    assert env["filed"] == []
    [row] = env["rows"]
    assert row["direction"] == "inbound"
    assert row["status"] == "received"
    assert row["gateway_message_id"] == "m-1"
    assert row.get("ticket_id") is None
    assert env["locks_seen"] == ["sms_gate_m-1"]
    [(_, meta)] = warnings
    assert meta["message_id"] == "m-1" and meta["event"] == "sms:received"
    assert meta["from_number"] == "…456"

    retry = client.post(URL, content=body, headers=headers)
    assert retry.json() == {"status": "duplicate"}
    assert len(env["rows"]) == 1


def test_empty_mms_without_attachments_is_rejected(client, env):
    body, headers = _request("mms:downloaded", _mms_payload([], subject="", body=None))
    response = client.post(URL, content=body, headers=headers)
    assert response.status_code == 200
    assert response.json() == {"status": "rejected", "reason": "empty"}
    assert env["filed"] == []
    assert len(env["rows"]) == 1


def test_unfiled_mms_pictures_are_stored(client, env):
    env["receive_enabled"] = False
    env["client"] = FakeClient(data={3: b"jpegbytes"})
    attachments = [{"partId": 3, "contentType": "image/jpeg", "name": "a.jpg", "size": 1, "data": None}]
    body, headers = _request("mms:downloaded", _mms_payload(attachments))
    response = client.post(URL, content=body, headers=headers)
    assert response.status_code == 200
    assert response.json()["status"] == "logged"
    assert env["client"].calls == [("mms-1", 3)]
    [row] = env["rows"]
    assert row["media_count"] == 1
    [(ids, pictures)] = env["stored"]
    assert ids == [1]
    assert [(p.filename, p.content_type, p.data) for p in pictures] == [("a.jpg", "image/jpeg", b"jpegbytes")]


def test_unfiled_mms_drops_non_picture_types_without_fetching(client, env):
    env["receive_enabled"] = False
    env["client"] = FakeClient(data={3: b"x", 4: b"png"})
    attachments = [
        {"partId": 3, "contentType": "application/pdf", "name": "a.pdf", "size": 1, "data": None},
        {"partId": 4, "contentType": "IMAGE/PNG; charset=x", "name": "", "size": 1, "data": None},
    ]
    body, headers = _request("mms:downloaded", _mms_payload(attachments))
    response = client.post(URL, content=body, headers=headers)
    assert response.status_code == 200
    assert env["client"].calls == [("mms-1", 4)]
    [(_, pictures)] = env["stored"]
    assert [(p.content_type, p.filename) for p in pictures] == [("image/png", "picture")]
    assert env["rows"][0]["media_count"] == 2


def test_unfiled_mms_fetch_failure_keeps_text(client, env):
    env["receive_enabled"] = False
    env["client"] = FakeClient(error=RuntimeError("boom"))
    attachments = [{"partId": 3, "contentType": "image/jpeg", "name": "a.jpg", "size": 1, "data": None}]
    body, headers = _request("mms:downloaded", _mms_payload(attachments))
    response = client.post(URL, content=body, headers=headers)
    assert response.status_code == 200
    assert response.json()["status"] == "logged"
    assert env["stored"] == []
    [row] = env["rows"]
    assert row["body"] and row["media_count"] == 1


def test_unfiled_mms_storage_failure_never_fails_webhook(client, env):
    env["receive_enabled"] = False
    env["client"] = FakeClient(data={3: b"jpeg"})
    env["store_error"] = OSError("disk full")
    attachments = [{"partId": 3, "contentType": "image/jpeg", "name": "a.jpg", "size": 1, "data": None}]
    body, headers = _request("mms:downloaded", _mms_payload(attachments))
    response = client.post(URL, content=body, headers=headers)
    assert response.status_code == 200
    assert response.json()["status"] == "logged"
    assert len(env["rows"]) == 1


def test_unfiled_mms_oversize_picture_is_dropped(client, env, monkeypatch):
    env["receive_enabled"] = False
    monkeypatch.setattr(webhook, "MAX_UNFILED_PICTURE_BYTES", 4)
    env["client"] = FakeClient(data={3: b"toolarge"})
    attachments = [{"partId": 3, "contentType": "image/jpeg", "name": "a.jpg", "size": 1, "data": None}]
    body, headers = _request("mms:downloaded", _mms_payload(attachments))
    assert client.post(URL, content=body, headers=headers).status_code == 200
    assert env["stored"] == []


def test_oversize_message_id_rejected_before_filing(client, env):
    body, headers = _request("sms:received", {**_sms_payload(), "messageId": "m" * 129})
    response = client.post(URL, content=body, headers=headers)
    assert response.status_code == 422
    assert env["filed"] == [] and env["rows"] == []
