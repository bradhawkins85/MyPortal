"""What is sent to each AI provider, and what happens when it goes wrong."""

import asyncio
import json
from types import SimpleNamespace

import httpx
import httpx2
import pytest

from app.services import ai_json, anthropic_provider, llm_request
from app.services import modules as modules_service

SCHEMA = ai_json.shape(mood=ai_json.STRING)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for name in ("OLLAMA_KEEP_ALIVE", "OLLAMA_REQUEST_TIMEOUT_SECONDS", "OLLAMA_FAST_TIMEOUT_SECONDS",
                 "OLLAMA_REASONING_TIMEOUT_SECONDS", "OLLAMA_NUM_CTX"):
        monkeypatch.delenv(name, raising=False)
    llm_request.forget_limits()

    async def _no_wait(_seconds):
        waits.append(_seconds)

    waits: list[float] = []
    monkeypatch.setattr(modules_service.llm_request, "wait_before_retry", _no_wait)
    return waits


@pytest.fixture
def provider(monkeypatch):
    """A provider that gives the queued replies and records each request."""

    state = SimpleNamespace(sent=[], replies=[], timeouts=[], clients=0)

    async def event(**_kwargs):
        return {"id": 1}

    async def success(event_id, **kwargs):
        return {"id": event_id, "status": "succeeded", "response_body": kwargs["response_body"]}

    async def failure(event_id, **kwargs):
        return {"id": event_id, "status": kwargs["status"], "response_status": kwargs["response_status"],
                "response_body": kwargs["response_body"], "last_error": kwargs["error_message"]}

    async def usage(**kwargs):
        state.usage = kwargs

    async def tier(_feature):
        return "standard"

    def respond(request):
        state.sent.append(SimpleNamespace(url=str(request.url), headers=request.headers, body=json.loads(request.content)))
        reply = state.replies.pop(0) if state.replies else (200, {"response": "ok"})
        if isinstance(reply, Exception):
            raise reply
        return reply

    def handle(request):
        status, body = respond(request)
        return httpx.Response(status, json=body)

    real = httpx.AsyncClient

    def client(*_args, timeout=None, **_kwargs):
        state.clients += 1
        state.timeouts.append(timeout.read)
        return real(transport=httpx.MockTransport(handle), timeout=timeout)

    monkeypatch.setattr(modules_service, "_webhook_monitor", lambda: SimpleNamespace(create_manual_event=event))
    monkeypatch.setattr(modules_service, "_record_success", success)
    monkeypatch.setattr(modules_service, "_record_failure", failure)
    monkeypatch.setattr(modules_service.llm_usage, "record_usage", usage)
    monkeypatch.setattr("app.services.llm_routing.tier_for", tier)
    monkeypatch.setattr(modules_service.httpx, "AsyncClient", client)
    state.respond = respond
    return state


def _ask(settings, **payload):
    return asyncio.run(modules_service._invoke_ollama(
        {"base_url": "http://ai.test", "model": "llama3", **settings}, {"prompt": "Hello", **payload}))


def _chat(text="ok"):
    return 200, {"choices": [{"message": {"content": text}}]}


# --- what is sent ---------------------------------------------------------


def test_ollama_is_given_the_schema_and_kept_loaded(provider):
    _ask({}, format="json", json_schema=SCHEMA)
    body = provider.sent[0].body
    assert body["format"] == SCHEMA
    assert body["keep_alive"] == "30m"


def test_answers_have_a_length_limit_and_steady_wording_by_default(provider):
    _ask({})
    options = provider.sent[0].body["options"]
    assert options["num_predict"] == 4096
    assert options["temperature"] == 0.3
    _ask({}, temperature=0.9, max_tokens=50)
    assert provider.sent[1].body["options"]["num_predict"] == 50
    assert provider.sent[1].body["options"]["temperature"] == 0.9


def test_openai_is_given_the_schema(provider):
    provider.replies = [_chat()]
    _ask({"provider": "openai", "model": "gpt-4o"}, format="json", json_schema=SCHEMA)
    body = provider.sent[0].body
    assert body["response_format"]["type"] == "json_schema"
    assert body["response_format"]["json_schema"]["schema"] == SCHEMA
    assert body["max_tokens"] == 4096


@pytest.mark.parametrize("model", ["gpt-5-mini", "o3", "gpt-6"])
def test_newer_openai_models_get_the_options_they_accept(provider, model):
    provider.replies = [_chat()]
    _ask({"provider": "openai", "model": model}, temperature=0.1, max_tokens=100)
    body = provider.sent[0].body
    assert "temperature" not in body and "max_tokens" not in body
    # These models think before answering, and thinking counts towards the limit.
    assert body["max_completion_tokens"] == 4096


@pytest.mark.parametrize(("tier", "seconds"), [("fast", 60), ("standard", 120), ("reasoning", 300), ("image", 300)])
def test_each_tier_has_its_own_time_limit(tier, seconds):
    assert modules_service.ollama_request_timeout(tier).read == seconds


def test_time_limits_can_be_changed(monkeypatch):
    monkeypatch.setenv("OLLAMA_REQUEST_TIMEOUT_SECONDS", "200")
    monkeypatch.setenv("OLLAMA_FAST_TIMEOUT_SECONDS", "20")
    assert modules_service.ollama_request_timeout("fast").read == 20
    assert modules_service.ollama_request_timeout("reasoning").read == 200


# --- servers that reject an option ----------------------------------------


def test_a_server_without_schema_support_is_asked_for_plain_json_and_remembered(provider):
    provider.replies = [(400, {"error": "json_schema is not supported"}), (200, {"response": "{}"}), (200, {"response": "{}"})]
    result = _ask({}, format="json", json_schema=SCHEMA)
    assert modules_service.module_result_succeeded(result)
    assert provider.sent[1].body["format"] == "json"
    _ask({}, format="json", json_schema=SCHEMA)
    assert provider.sent[2].body["format"] == "json"


def test_a_rejected_temperature_is_left_out(provider):
    provider.replies = [(400, {"error": {"message": "Unsupported value: 'temperature' does not support 0.1"}}), _chat()]
    result = _ask({"provider": "openai", "model": "my-gateway-model"}, temperature=0.1)
    assert modules_service.module_result_succeeded(result)
    assert "temperature" not in provider.sent[1].body


def test_another_bad_request_is_not_sent_again(provider):
    provider.replies = [(400, {"error": "model not found"})]
    assert not modules_service.module_result_succeeded(_ask({}))
    assert len(provider.sent) == 1


# --- brief failures -------------------------------------------------------


@pytest.mark.parametrize("failure", [(503, {"error": "busy"}), (429, {"error": "slow down"}), httpx.ConnectError("refused")])
def test_a_brief_failure_is_tried_again(provider, failure, _clean):
    provider.replies = [failure, (200, {"response": "ok"})]
    assert modules_service.module_result_succeeded(_ask({}))
    assert len(provider.sent) == 2
    assert len(_clean) == 1


def test_retries_stop_and_then_the_fallback_is_used(provider):
    provider.replies = [(503, {})] * 3 + [_chat("from fallback")]
    result = _ask({"fallback_provider": "openai", "fallback_base_url": "http://backup.test", "fallback_model": "gpt-4o"})
    assert result["fallback_used"] is True
    assert [item.url.split("/")[2] for item in provider.sent] == ["ai.test"] * 3 + ["backup.test"]


def test_a_slow_answer_is_not_asked_for_again(provider):
    provider.replies = [httpx.ReadTimeout("too slow")]
    assert not modules_service.module_result_succeeded(_ask({}))
    assert len(provider.sent) == 1


def test_a_person_waits_for_at_most_one_retry(provider):
    provider.replies = [(503, {})] * 3
    _ask({}, interactive=True)
    assert len(provider.sent) == 2


def test_connections_are_reused(provider):
    async def twice():
        settings = {"base_url": "http://ai.test", "model": "llama3"}
        await modules_service._invoke_ollama(settings, {"prompt": "One"})
        await modules_service._invoke_ollama(settings, {"prompt": "Two"})

    asyncio.run(twice())
    assert len(provider.sent) == 2
    assert provider.clients == 1


# --- Claude ---------------------------------------------------------------


def _message(text="ok", stop_reason="end_turn", **usage):
    return {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-6",
            "content": [{"type": "text", "text": text}], "stop_reason": stop_reason, "stop_sequence": None,
            "usage": {"input_tokens": 10, "output_tokens": 5, **usage}}


def _events(message):
    text = message["content"][0]["text"]
    start = {**message, "content": [], "stop_reason": None}
    for event in (
        {"type": "message_start", "message": start},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        *({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": part}}
          for part in (text[:2], text[2:]) if part),
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": message["stop_reason"], "stop_sequence": None},
         "usage": {"output_tokens": message["usage"]["output_tokens"]}},
        {"type": "message_stop"},
    ):
        yield f"event: {event['type']}\ndata: {json.dumps(event)}\n\n"


@pytest.fixture
def claude(provider, monkeypatch):
    import anthropic

    def handle(request):
        status, body = provider.respond(request)
        if status != 200:
            return httpx2.Response(status, json=body)
        return httpx2.Response(200, text="".join(_events(body)), headers={"content-type": "text/event-stream"})

    def client(*, api_key, base_url, timeout):
        return anthropic.AsyncAnthropic(
            api_key=api_key, base_url=base_url, max_retries=0,
            http_client=anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handle)))

    monkeypatch.setattr(anthropic_provider, "_client", client)
    return provider


CLAUDE = {"provider": "anthropic", "model": "claude-opus-5-6", "base_url": "", "api_key": "test-key"}


def test_claude_answers(claude):
    claude.replies = [(200, _message("Restart it", cache_read_input_tokens=100))]
    result = _ask(CLAUDE, temperature=0.1, max_tokens=50)
    assert result["status"] == "succeeded"
    assert result["response"]["response"] == "Restart it"
    sent = claude.sent[0]
    assert sent.url.startswith("https://api.anthropic.com/v1/messages")
    assert sent.headers["authorization"] == "Bearer test-key"
    assert sent.body["model"] == "claude-opus-5-6"
    assert sent.body["output_config"] == {"effort": "medium"}
    assert sent.body["fallbacks"] == "default"
    # Current Claude models refuse temperature, and thinking counts as output.
    assert "temperature" not in sent.body
    assert sent.body["max_tokens"] == 4096
    assert claude.usage["usage"] == (110, 5)


def test_claude_is_given_the_schema_instructions_and_images(claude):
    claude.replies = [(200, _message("{}"))]
    _ask(CLAUDE, format="json", json_schema=SCHEMA,
         images=[{"mime_type": "image/png", "data": "aGk="}],
         messages=[{"role": "system", "content": "Be brief"}, {"role": "user", "content": "Hello"}])
    body = claude.sent[0].body
    assert body["output_config"]["format"] == {"type": "json_schema", "schema": SCHEMA}
    # Instructions repeat between requests, so they are cached.
    assert body["system"] == [{"type": "text", "text": "Be brief", "cache_control": {"type": "ephemeral"}}]
    assert [message["role"] for message in body["messages"]] == ["user"]
    assert body["messages"][0]["content"][0]["source"] == {"type": "base64", "media_type": "image/png", "data": "aGk="}


def test_claude_answers_appear_as_they_are_written(claude):
    parts = []

    async def on_delta(text):
        parts.append(text)

    claude.replies = [(200, _message("Restart"))]
    result = _ask(CLAUDE, on_delta=on_delta)
    assert "".join(parts) == "Restart" and len(parts) == 2
    assert result["response"]["response"] == "Restart"


@pytest.mark.parametrize("reason", ["refusal", "schema_enforcement_failed"])
def test_a_declined_claude_answer_is_a_failure(claude, reason):
    claude.replies = [(200, _message("part", stop_reason=reason))]
    result = _ask(CLAUDE)
    assert not modules_service.module_result_succeeded(result)
    assert "part" not in str(result.get("response"))


def test_a_brief_claude_failure_is_tried_again(claude):
    error = {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}
    claude.replies = [(529, error), (200, _message())]
    assert modules_service.module_result_succeeded(_ask(CLAUDE))
    assert len(claude.sent) == 2


def test_the_smallest_claude_model_has_no_fallback_option(claude):
    claude.replies = [(200, _message())]
    _ask({**CLAUDE, "model": "claude-haiku-5-5"})
    assert "fallbacks" not in claude.sent[0].body
    assert claude.sent[0].body["output_config"] == {"effort": "medium"}


def test_a_local_model_name_is_not_sent_to_claude(claude):
    claude.replies = [(200, _message())]
    _ask({**CLAUDE, "model": "llama3"})
    assert claude.sent[0].body["model"] == anthropic_provider.DEFAULT_MODEL
