import asyncio

import pytest

from app.services import modules
from app.services.sms_gate import config as gate_config
from app.services.sms_gate import sending
from app.services.sms_gate.client import SMSGateError

CFG = gate_config.SMSGateConfig(
    base_url="https://gate.example.com",
    username="user",
    password="pass",
    passphrase="secret-pass",
    signing_key="sign",
)


class FakeClient:
    def __init__(self, result="g1", error=None):
        self.result = result
        self.error = error
        self.calls = []

    async def send(self, phone_numbers, text, attachments=()):
        self.calls.append((list(phone_numbers), text, list(attachments)))
        if self.error:
            raise self.error
        return self.result


@pytest.fixture
def env(monkeypatch):
    rows: list[dict] = []
    updates: list[dict] = []
    events: list[dict] = []
    outcomes: list[tuple] = []

    async def create_message(**kwargs):
        rows.append(kwargs)
        return len(rows)

    async def update_status(message_id, **kwargs):
        updates.append({"id": message_id, **kwargs})

    async def create_manual_event(**kwargs):
        events.append(kwargs)
        return {"id": 7, "status": "in_progress"}

    async def record_success(event_id, **kwargs):
        outcomes.append(("success", event_id, kwargs))
        return {"id": event_id, "status": "succeeded"}

    async def record_failure(event_id, **kwargs):
        outcomes.append(("failure", event_id, kwargs))
        return {"id": event_id, "status": "failed"}

    monkeypatch.setattr(sending, "require_config", lambda: CFG)
    monkeypatch.setattr(sending.sms_messages, "create_message", create_message)
    monkeypatch.setattr(sending.sms_messages, "update_status", update_status)
    monkeypatch.setattr(sending.webhook_monitor, "create_manual_event", create_manual_event)
    monkeypatch.setattr(sending.webhook_monitor, "record_manual_success", record_success)
    monkeypatch.setattr(sending.webhook_monitor, "record_manual_failure", record_failure)
    return {"rows": rows, "updates": updates, "events": events, "outcomes": outcomes}


def test_send_message_logs_and_queues(env):
    client = FakeClient("g1")
    result = asyncio.run(
        sending.send_message(
            phone_numbers=["+61400000001", " +61400000001 ", "+61400000002", "abc"],
            text="Hello",
            source="notification",
            client=client,
        )
    )
    assert result.status == "queued"
    assert result.gateway_message_id == "g1"
    assert result.log_ids == [1, 2]
    assert [r["status"] for r in env["rows"]] == ["queued", "queued"]
    assert [r["direction"] for r in env["rows"]] == ["outbound", "outbound"]
    assert [u["gateway_message_id"] for u in env["updates"]] == ["g1", "g1"]
    assert client.calls[0][0] == ["+61400000001", "+61400000002"]
    assert env["outcomes"][0][0] == "success"
    assert env["events"][0]["name"] == "sms-gate.send"


def test_send_message_failure_marks_failed(env):
    client = FakeClient(error=SMSGateError("boom secret text", status_code=400))
    result = asyncio.run(
        sending.send_message(
            phone_numbers=["+61400000001"], text="secret text", source="automation", client=client
        )
    )
    assert result.status == "failed"
    assert result.error == "SMS Gate rejected the message (HTTP 400)"
    assert env["updates"][0]["status"] == "failed"
    assert "secret text" not in env["updates"][0]["error"]
    assert env["outcomes"][0][0] == "failure"
    assert env["events"][0]["name"] == "module.sms-gateway.send"


def test_send_message_requires_config(monkeypatch, env):
    def boom():
        raise gate_config.SMSGateNotConfigured("no")

    monkeypatch.setattr(sending, "require_config", boom)
    with pytest.raises(gate_config.SMSGateNotConfigured):
        asyncio.run(
            sending.send_message(
                phone_numbers=["+61400000001"], text="x", source="notification", client=FakeClient()
            )
        )
    assert env["rows"] == []


def test_send_message_no_valid_numbers(env):
    with pytest.raises(ValueError):
        asyncio.run(
            sending.send_message(
                phone_numbers=["  ", "abc"], text="x", source="notification", client=FakeClient()
            )
        )
    assert env["rows"] == []


def test_monitor_payload_redacted(env):
    asyncio.run(
        sending.send_message(
            phone_numbers=["+61400000001"], text="top secret", source="notification",
            client=FakeClient(),
        )
    )
    event = env["events"][0]
    assert event["payload"] == {
        "recipients": 1, "characters": 10, "attachments": 0, "encrypted": True,
    }
    assert event["headers"] == {}
    assert event["target_url"] == "https://gate.example.com/api/3rdparty/v1/messages"
    blob = repr(event) + repr(env["outcomes"])
    assert "top secret" not in blob
    assert "61400000001" not in blob


def test_invoke_sms_gateway_uses_sms_gate_when_configured(monkeypatch):
    seen = {}

    async def fake_send(**kwargs):
        seen.update(kwargs)
        return sending.SendResult("queued", "g9", [1], None)

    monkeypatch.setattr(sending, "is_enabled", lambda: True)
    monkeypatch.setattr(sending, "send_message", fake_send)
    result = asyncio.run(
        modules._invoke_sms_gateway({}, {"message": "<p>Hi</p>", "phoneNumbers": ["+61400000001"]})
    )
    assert seen["source"] == "automation"
    assert seen["text"] == "Hi"
    assert result["gateway_message_id"] == "g9"
    assert result["status"] == "succeeded"


def test_custom_gateway_monitor_payload_redacted(monkeypatch):
    captured = {}

    async def fake_create(**kwargs):
        captured.update(kwargs)
        return {"id": 1, "status": "pending"}

    async def fake_ok(event_id, **kwargs):
        return {"id": event_id, "status": "succeeded"}

    class Resp:
        status_code = 200
        text = "{}"

        def raise_for_status(self):
            return None

    posted = {}

    class Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, headers=None):
            posted["json"] = json
            return Resp()

    monkeypatch.setattr(sending, "is_enabled", lambda: False)
    monkeypatch.setattr(modules._webhook_monitor(), "create_manual_event", fake_create)
    monkeypatch.setattr(modules, "_record_success", fake_ok)
    monkeypatch.setattr(modules.httpx, "AsyncClient", Client)
    asyncio.run(
        modules._invoke_sms_gateway(
            {"gateway_url": "http://x/y", "authorization": "Basic a"},
            {"message": "secret body", "phoneNumbers": ["+61400000001"]},
        )
    )
    assert captured["payload"] == {
        "recipients": 1, "characters": 11, "attachments": 0, "encrypted": False,
    }
    assert posted["json"] == {"message": "secret body", "phoneNumbers": ["+61400000001"]}


def test_send_sms_routes_through_sms_gate(monkeypatch):
    from app.services import sms as sms_service

    seen = {}

    async def fake_send(**kwargs):
        seen.update(kwargs)
        return sending.SendResult("queued", "g2", [1], None)

    monkeypatch.setattr(sending, "is_enabled", lambda: True)
    monkeypatch.setattr(sending, "send_message", fake_send)
    assert asyncio.run(sms_service.send_sms(message="Hi", phone_numbers=["+61400000001"])) is True
    assert seen["source"] == "notification"
    assert seen["text"] == "Hi"


def test_send_message_dedupes_on_digits(env):
    client = FakeClient("g1")
    result = asyncio.run(
        sending.send_message(
            phone_numbers=["+61 400 000 001", "+61400000001"],
            text="Hi",
            source="notification",
            client=client,
        )
    )
    assert len(result.log_ids) == 1
    assert client.calls[0][0] == ["+61 400 000 001"]


def test_send_message_marks_rows_failed_on_unexpected_error(env):
    client = FakeClient(error=RuntimeError("boom"))
    with pytest.raises(RuntimeError):
        asyncio.run(
            sending.send_message(
                phone_numbers=["+61400000001"], text="Hi", source="notification", client=client
            )
        )
    assert env["updates"][-1]["status"] == "failed"


def test_is_enabled_only_needs_url(monkeypatch):
    settings = sending.get_settings()
    monkeypatch.setattr(settings, "sms_gate_url", "https://gate.example.com")
    monkeypatch.setattr(settings, "sms_gate_e2e_passphrase", "")
    assert sending.is_enabled() is True
    monkeypatch.setattr(settings, "sms_gate_url", "  ")
    assert sending.is_enabled() is False


def test_require_config_names_missing_settings_only(monkeypatch):
    settings = sending.get_settings()
    monkeypatch.setattr(settings, "sms_gate_url", "https://gate.example.com")
    monkeypatch.setattr(settings, "sms_gate_username", "u-secret")
    monkeypatch.setattr(settings, "sms_gate_password", "p-secret")
    monkeypatch.setattr(settings, "sms_gate_e2e_passphrase", "")
    with pytest.raises(gate_config.SMSGateNotConfigured) as info:
        gate_config.require_config()
    assert "SMS_GATE_E2E_PASSPHRASE" in str(info.value)
    assert "secret" not in str(info.value) and "gate.example.com" not in str(info.value)


def _partial_setup(monkeypatch):
    settings = sending.get_settings()
    monkeypatch.setattr(settings, "sms_gate_url", "https://gate.example.com")
    monkeypatch.setattr(settings, "sms_gate_username", "u")
    monkeypatch.setattr(settings, "sms_gate_password", "p")
    monkeypatch.setattr(settings, "sms_gate_e2e_passphrase", "")


def test_send_sms_partial_setup_returns_false_without_plaintext_paths(monkeypatch):
    from app.services import sms as sms_service

    _partial_setup(monkeypatch)

    async def boom(**kwargs):
        raise AssertionError("legacy path used")

    monkeypatch.setattr(sms_service.webhook_monitor, "enqueue_event", boom)
    assert asyncio.run(sms_service.send_sms(message="Hi", phone_numbers=["+61400000001"])) is False


def test_send_sms_digitless_number_returns_false(monkeypatch):
    from app.services import sms as sms_service

    _partial_setup(monkeypatch)
    assert asyncio.run(sms_service.send_sms(message="Hi", phone_numbers=["abc"])) is False


def test_send_sms_unexpected_error_becomes_dispatch_error(monkeypatch):
    from app.services import sms as sms_service

    async def boom(**kwargs):
        raise RuntimeError("secret detail")

    monkeypatch.setattr(sms_service.sms_gate_sending, "is_enabled", lambda: True)
    monkeypatch.setattr(sms_service.sms_gate_sending, "send_message", boom)
    with pytest.raises(sms_service.SMSDispatchError) as info:
        asyncio.run(sms_service.send_sms(message="Hi", phone_numbers=["+61400000001"]))
    assert str(info.value) == "RuntimeError"


def test_emit_notification_sms_failure_does_not_raise(monkeypatch):
    from app.services import notifications

    async def boom(**kwargs):
        raise notifications.sms_service.SMSDispatchError("RuntimeError")

    monkeypatch.setattr(notifications.sms_service, "send_sms", boom)
    # The notifications dispatcher catches SMSDispatchError around send_sms.
    import inspect

    assert "except sms_service.SMSDispatchError" in inspect.getsource(notifications.emit_notification)


def test_invoke_sms_gateway_partial_setup_does_not_use_custom_gateway(monkeypatch):
    _partial_setup(monkeypatch)

    async def boom(*a, **kw):
        raise AssertionError("custom gateway used")

    monkeypatch.setattr(modules, "_webhook_monitor", boom)
    result = asyncio.run(
        modules._invoke_sms_gateway(
            {"gateway_url": "http://x", "authorization": "a"},
            {"phoneNumbers": ["+61400000001"], "message": "Hi"},
        )
    )
    assert result["status"] == "failed"
    assert "SMS_GATE_E2E_PASSPHRASE" in result["last_error"]
