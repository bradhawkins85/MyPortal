"""Ollama must be told how much context a prompt needs; its default is small."""

import json

import pytest

from app.services import llm_request
from app.services import modules as modules_service


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ("OLLAMA_NUM_CTX", "OLLAMA_FAST_NUM_CTX", "OLLAMA_REASONING_NUM_CTX", "OLLAMA_NUM_CTX_MAX"):
        monkeypatch.delenv(name, raising=False)


def test_window_grows_in_steps_so_the_model_is_not_reloaded_for_every_prompt():
    assert llm_request.context_window("x" * 100) == 8192
    assert llm_request.context_window("x" * 12_000) == 8192
    assert llm_request.context_window("x" * 40_000) == 16384
    assert llm_request.context_window("x" * 60_000) == 32768


def test_window_leaves_room_for_the_answer():
    assert llm_request.context_window("x" * 20_000, max_tokens=8000) == 16384


def test_window_is_capped(monkeypatch):
    assert llm_request.context_window("x" * 900_000) == 32768
    monkeypatch.setenv("OLLAMA_NUM_CTX_MAX", "16384")
    assert llm_request.context_window("x" * 900_000) == 16384


def test_admin_can_fix_the_window_overall_and_per_tier(monkeypatch):
    monkeypatch.setenv("OLLAMA_NUM_CTX", "12000")
    monkeypatch.setenv("OLLAMA_FAST_NUM_CTX", "4096")
    assert llm_request.context_window("x", tier="standard") == 12000
    assert llm_request.context_window("x", tier="fast") == 4096
    assert llm_request.context_window("x", tier="reasoning") == 12000


@pytest.mark.parametrize("value", ["0", "server"])
def test_admin_can_leave_the_choice_to_the_server(monkeypatch, value):
    monkeypatch.setenv("OLLAMA_NUM_CTX", value)
    assert llm_request.context_window("x" * 50_000) is None


def _fake_provider(monkeypatch):
    sent: list[dict] = []

    class Response:
        status_code = 200
        headers: dict = {}
        text = json.dumps({"response": "ok"})

        def raise_for_status(self):
            return None

        def json(self):
            return json.loads(self.text)

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, _endpoint, json=None, headers=None, **_kwargs):
            sent.append(json)
            return Response()

    class Monitor:
        async def create_manual_event(self, **_kwargs):
            return {"id": 1}

    async def recorded(*_args, **_kwargs):
        return {"id": 1, "status": "succeeded"}

    async def no_usage(**_kwargs):
        return None

    monkeypatch.setattr(modules_service.httpx, "AsyncClient", Client)
    monkeypatch.setattr(modules_service, "_webhook_monitor", lambda: Monitor())
    monkeypatch.setattr(modules_service, "_record_success", recorded)
    monkeypatch.setattr(modules_service.llm_usage, "record_usage", no_usage)
    return sent


@pytest.mark.anyio
async def test_ollama_requests_carry_a_context_window(monkeypatch):
    sent = _fake_provider(monkeypatch)
    await modules_service._invoke_ollama({"provider": "ollama", "model": "m"}, {"prompt": "x" * 40_000})
    assert sent[0]["options"]["num_ctx"] == 16384


@pytest.mark.anyio
async def test_explicit_window_wins_and_other_providers_are_unaffected(monkeypatch):
    sent = _fake_provider(monkeypatch)
    await modules_service._invoke_ollama({"provider": "ollama", "model": "m"}, {"prompt": "x", "num_ctx": 2048})
    assert sent[0]["options"]["num_ctx"] == 2048
    await modules_service._invoke_ollama({"provider": "openai", "model": "m"}, {"prompt": "x"})
    assert "options" not in sent[1] and "num_ctx" not in sent[1]


@pytest.mark.anyio
async def test_a_prompt_that_cannot_fit_is_reported(monkeypatch):
    _fake_provider(monkeypatch)
    warnings = []
    monkeypatch.setattr(llm_request, "log_warning", lambda message, **meta: warnings.append((message, meta)))
    await modules_service._invoke_ollama({"provider": "ollama", "model": "m"}, {"prompt": "x" * 900_000})
    assert warnings and warnings[0][1]["num_ctx"] == 32768
    assert "xxx" not in str(warnings)
