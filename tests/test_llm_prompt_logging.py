"""AI prompts and replies stay out of the webhook monitor unless an admin asks for them."""

import json

import httpx
import pytest

from app.services import modules, webhook_monitor

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def monitor(monkeypatch):
    stored = {"events": [], "attempts": []}
    state = {"id": 1, "status": "pending"}
    reply = {"status": 200, "body": {"response": "SECRET-REPLY"}}

    async def create(**kwargs):
        stored["events"].append(kwargs)
        return dict(state)

    async def attempt(**kwargs):
        stored["attempts"].append(kwargs)

    async def finished(event_id, **kwargs):
        state.update(status="succeeded" if reply["status"] == 200 else "failed", response_body=kwargs["response_body"])

    async def get_event(event_id):
        return dict(state)

    async def ignore(*args, **kwargs):
        return None

    monkeypatch.setattr(webhook_monitor, "create_manual_event", create)
    monkeypatch.setattr(modules.webhook_repo, "record_attempt", attempt)
    monkeypatch.setattr(modules.webhook_repo, "mark_event_completed", finished)
    monkeypatch.setattr(modules.webhook_repo, "mark_event_failed", finished)
    monkeypatch.setattr(modules.webhook_repo, "get_event", get_event)
    monkeypatch.setattr(modules.llm_usage, "record_usage", ignore)
    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda request: httpx.Response(reply["status"], json=reply["body"]))
    monkeypatch.setattr(modules.httpx, "AsyncClient", lambda *a, **kw: real_client(transport=transport))
    return stored, reply


async def _ask(**extra):
    return await modules._invoke_ollama_once(
        {"base_url": "http://ai.test", "model": "m"}, {"prompt": "SECRET-PROMPT", **extra}
    )


async def test_prompt_and_reply_are_not_stored_by_default(monitor):
    stored, _reply = monitor
    result = await _ask()
    text = json.dumps(stored, default=str)
    assert "SECRET" not in text
    assert stored["events"][0]["payload"]["characters"] == len("SECRET-PROMPT")
    assert result["response"] == {"response": "SECRET-REPLY"}


async def test_failure_keeps_the_reason_but_not_the_request(monitor):
    stored, reply = monitor
    error = {"message": "too long", "type": "exceed_context_size_error", "n_ctx": 512, "input": "SECRET-PROMPT"}
    reply.update(status=400, body={"error": error, "input": "SECRET-PROMPT"})
    await _ask()
    text = json.dumps(stored, default=str)
    assert "too long" in text and "SECRET" not in text
    # The monitor still explains that resending an oversized input can't work.
    assert "context size" in webhook_monitor.replay_blocker({"response_body": stored["attempts"][0]["response_body"]})


async def test_admin_can_turn_storage_on(monitor, monkeypatch):
    stored, _reply = monitor
    monkeypatch.setattr(modules.get_settings(), "llm_log_prompts", True)
    await _ask()
    text = json.dumps(stored, default=str)
    assert "SECRET-PROMPT" in text and "SECRET-REPLY" in text


async def test_private_features_stay_private_when_storage_is_on(monitor, monkeypatch):
    stored, _reply = monitor
    monkeypatch.setattr(modules.get_settings(), "llm_log_prompts", True)
    await _ask(monitor_redacted=True)
    assert "SECRET" not in json.dumps(stored, default=str)


def test_request_without_its_text_cannot_be_resent():
    event = {"payload": {"model": "m", "characters": 5, "redacted": True}}
    assert "cannot be resent" in webhook_monitor.replay_blocker(event)
    assert webhook_monitor.replay_blocker({"payload": {"model": "m", "prompt": "x"}}) is None
