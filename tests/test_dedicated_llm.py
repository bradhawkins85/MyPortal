"""The troubleshooter family's AI requests: shared AI module or its own server."""

import pytest

from app.services import dedicated_llm, llm_routing, llm_usage
from app.services import modules as modules_service
from app.services import tray as tray_service

pytestmark = pytest.mark.anyio
MESSAGES = [{"role": "system", "content": "Be brief"}, {"role": "user", "content": "Why is it slow?"}]


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def calls(monkeypatch):
    state = {"shared": [], "own": [], "reply": {"status": "succeeded", "response": {"response": "Full disk"}},
             "enabled": True}

    async def get_module(slug, *, redact=True):
        return {"slug": slug, "enabled": state["enabled"], "settings": {}}

    async def trigger(slug, payload, *, background=True, **_kwargs):
        state["shared"].append(payload)
        return state["reply"]

    async def invoke(settings, payload):
        state["own"].append((dict(settings), payload, llm_usage.current_feature()))
        return state["reply"]

    monkeypatch.setattr(modules_service, "get_module", get_module)
    monkeypatch.setattr(modules_service, "trigger_module", trigger)
    monkeypatch.setattr(modules_service, "invoke_llm_with_settings", invoke)
    return state


def _configure(monkeypatch, **values):
    for name in ("troubleshoot_llm_base_url", "troubleshoot_llm_model", "troubleshoot_llm_api_key",
                 "matrixbot_ai_ollama_url", "matrixbot_ai_ollama_model", "matrixbot_ai_ollama_api_key"):
        monkeypatch.setattr(tray_service._settings, name, values.get(name, ""))


async def test_without_its_own_settings_the_shared_ai_module_answers(monkeypatch, calls):
    _configure(monkeypatch)
    llm = tray_service.build_troubleshoot_llm_config()

    assert await dedicated_llm.chat(llm, MESSAGES, feature="ai_troubleshooter", json_mode=True) == "Full disk"
    sent = calls["shared"][0]
    assert sent["usage_feature"] == "ai_troubleshooter" and sent["messages"] == MESSAGES
    assert "Be brief" in sent["prompt"] and "Why is it slow?" in sent["prompt"]
    assert sent["format"] == "json" and "model" not in sent  # the tier decides
    assert not calls["own"]


async def test_a_model_chosen_for_one_run_is_used_with_the_shared_module(monkeypatch, calls):
    _configure(monkeypatch)
    await dedicated_llm.chat(tray_service.build_troubleshoot_llm_config("big"), MESSAGES, feature="ai_troubleshooter")
    assert calls["shared"][0]["model"] == "big"


async def test_the_old_local_default_still_works_without_the_ai_module(monkeypatch, calls):
    _configure(monkeypatch)
    calls["enabled"] = False
    await dedicated_llm.chat(tray_service.build_troubleshoot_llm_config(), MESSAGES, feature="ai_troubleshooter")
    settings = calls["own"][0][0]
    assert (settings["base_url"], settings["model"]) == ("http://127.0.0.1:11434", "llama3")


async def test_its_own_settings_are_used_on_their_own(monkeypatch, calls):
    _configure(monkeypatch, troubleshoot_llm_base_url="https://llm.test", troubleshoot_llm_model="big",
               troubleshoot_llm_api_key="k")
    await dedicated_llm.chat(tray_service.build_troubleshoot_llm_config(), MESSAGES, feature="ai_health_check")
    settings, payload, feature = calls["own"][0]
    assert settings == {"provider": "llamacpp", "base_url": "https://llm.test", "model": "big", "api_key": "k"}
    assert feature == "ai_health_check" and payload["model"] == "big"
    assert not calls["shared"]


async def test_claude_can_be_the_dedicated_provider(monkeypatch, calls):
    _configure(monkeypatch, troubleshoot_llm_base_url="https://api.anthropic.com", troubleshoot_llm_model="claude-x")
    await dedicated_llm.chat(tray_service.build_troubleshoot_llm_config(), MESSAGES, feature="ai_health_check")
    assert calls["own"][0][0]["provider"] == "anthropic"


async def test_failures_and_empty_answers_raise(monkeypatch, calls):
    _configure(monkeypatch)
    llm = tray_service.build_troubleshoot_llm_config()
    calls["reply"] = {"status": "failed", "last_error": "HTTP 503"}
    with pytest.raises(dedicated_llm.RequestFailed, match="HTTP 503"):
        await dedicated_llm.chat(llm, MESSAGES, feature="ai_troubleshooter")
    calls["reply"] = {"status": "succeeded", "response": {"response": "  "}}
    with pytest.raises(ValueError, match="empty"):
        await dedicated_llm.chat(llm, MESSAGES, feature="ai_troubleshooter")


async def test_a_tier_can_be_chosen_only_when_the_shared_module_is_used(monkeypatch):
    async def none():
        return {}

    monkeypatch.setattr(llm_routing.tiers_repo, "list_overrides", none)
    llm_routing.invalidate_cache()
    _configure(monkeypatch)
    assert llm_routing.is_routable("ai_troubleshooter")
    assert llm_routing.unrouted_note("ai_troubleshooter") is None

    _configure(monkeypatch, troubleshoot_llm_model="big")
    assert not llm_routing.is_routable("ai_troubleshooter")
    assert llm_routing.unrouted_note("ai_troubleshooter") == "Uses the troubleshooter AI settings"
    # Long investigations keep the long timeout either way.
    assert await llm_routing.tier_for("ai_troubleshooter") == "reasoning"
    llm_routing.invalidate_cache()
