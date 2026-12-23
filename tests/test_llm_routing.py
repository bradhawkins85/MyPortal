"""AI model tiers per feature and the fallback provider."""

from __future__ import annotations

import pytest

from app.services import llm_routing, llm_usage
from app.services import modules as modules_service


@pytest.fixture(autouse=True)
def overrides(monkeypatch):
    store: dict[str, str] = {}

    async def list_overrides():
        return dict(store)

    async def set_override(feature, tier, *, user_id):
        store[feature] = tier

    async def clear_override(feature):
        store.pop(feature, None)

    monkeypatch.setattr(llm_routing.tiers_repo, "list_overrides", list_overrides)
    monkeypatch.setattr(llm_routing.tiers_repo, "set_override", set_override)
    monkeypatch.setattr(llm_routing.tiers_repo, "clear_override", clear_override)
    llm_routing.invalidate_cache()
    yield store
    llm_routing.invalidate_cache()


SETTINGS = {
    "provider": "ollama",
    "base_url": "http://ollama.test",
    "model": "main-model",
    "fast_model": "small-model",
    "reasoning_model": "big-model",
    "image_model": "vision-model",
}


async def _model_for(feature, settings):
    return llm_routing.model_for_tier(await llm_routing.tier_for(feature), settings)


@pytest.mark.anyio
async def test_defaults_route_short_jobs_fast_and_investigations_to_reasoning():
    assert await llm_routing.tier_for("ticket_ai_tags") == "fast"
    assert await llm_routing.tier_for("reporting_ai_query") == "reasoning"
    assert await llm_routing.tier_for("ticket_ai_summary") == "standard"
    assert await _model_for("ticket_ai_tags", SETTINGS) == "small-model"
    assert await _model_for("reporting_ai_query", SETTINGS) == "big-model"
    assert await _model_for("ticket_ai_summary", SETTINGS) is None


@pytest.mark.anyio
async def test_blank_tier_model_keeps_main_model():
    assert await _model_for("ticket_ai_tags", {"model": "main-model"}) is None


@pytest.mark.anyio
async def test_admin_override_wins_and_choosing_the_default_clears_it(overrides):
    await llm_routing.set_tier("ticket_ai_summary", "reasoning", user_id=1)
    assert overrides == {"ticket_ai_summary": "reasoning"}
    assert await _model_for("ticket_ai_summary", SETTINGS) == "big-model"

    await llm_routing.set_tier("ticket_ai_summary", "standard", user_id=1)
    assert overrides == {}
    assert await llm_routing.tier_for("ticket_ai_summary") == "standard"


@pytest.mark.anyio
async def test_set_tier_rejects_unknown_tier_and_unrouted_features(monkeypatch):
    monkeypatch.setattr(llm_routing, "_has_own_provider", lambda feature: feature == "ai_troubleshooter")
    with pytest.raises(ValueError):
        await llm_routing.set_tier("ticket_ai_tags", "huge", user_id=1)
    with pytest.raises(ValueError):
        await llm_routing.set_tier("rag_embeddings", "fast", user_id=1)
    with pytest.raises(ValueError):
        await llm_routing.set_tier("ai_troubleshooter", "fast", user_id=1)


def test_unrouted_notes_explain_missing_tier(monkeypatch):
    monkeypatch.setattr(llm_routing, "_has_own_provider", lambda feature: feature == "ai_health_check")
    assert llm_routing.unrouted_note("rag_embeddings") == "Not a chat model"
    assert llm_routing.unrouted_note("ai_health_check") == "Uses the troubleshooter AI settings"
    assert llm_routing.unrouted_note("ticket_ai_tags") is None


@pytest.mark.anyio
async def test_tier_assignments_mark_overrides(overrides):
    overrides["ticket_ai_tags"] = "standard"
    result = await llm_routing.tier_assignments(["ticket_ai_tags", "agent", "rag_embeddings"])
    assert result["ticket_ai_tags"] == {"tier": "standard", "default": "fast", "overridden": True}
    assert result["agent"] == {"tier": "standard", "default": "standard", "overridden": False}
    assert "rag_embeddings" not in result


def test_fallback_settings_only_when_configured():
    assert llm_routing.fallback_settings(SETTINGS) is None
    fallback = llm_routing.fallback_settings({
        **SETTINGS,
        "fallback_provider": "openai",
        "fallback_model": "gpt-4.1-mini",
        "fallback_api_key": "key",
    })
    assert fallback["provider"] == "openai"
    assert fallback["model"] == "gpt-4.1-mini"
    assert fallback["api_key"] == "key"


def test_routing_summary_describes_tiers_and_fallback():
    summary = llm_routing.routing_summary({"model": "main-model", "fallback_base_url": "http://backup"})
    fast = summary["models"][0]
    assert {key: fast[key] for key in ("tier", "label", "model", "uses_main")} == {
        "tier": "fast", "label": "Fast", "model": "main-model", "uses_main": True,
    }
    assert summary["fallback"] == {"provider": "ollama", "model": "main-model"}


def test_routing_summary_names_the_variables_for_each_route_without_secrets():
    summary = llm_routing.routing_summary({
        **SETTINGS, "base_url": "http://user:hunter2@ollama.test:11434", "fallback_model": "backup",
        "fallback_api_key": "secret-key",
    })
    variables = {item["tier"]: item["variables"] for item in summary["models"]}
    assert variables["fast"] == [{"name": "OLLAMA_FAST_MODEL", "value": "small-model"}]
    assert variables["reasoning"] == [{"name": "OLLAMA_REASONING_MODEL", "value": "big-model"}]
    assert variables["image"] == [{"name": "OLLAMA_IMAGE_MODEL", "value": "vision-model"}]
    assert {"name": "OLLAMA_BASE_URL", "value": "http://ollama.test:11434"} in variables["standard"]
    assert {"name": "OLLAMA_FALLBACK_API_KEY", "value": "Set"} in summary["fallback_variables"]
    assert "secret-key" not in str(summary) and "hunter2" not in str(summary)


def _capture_once(monkeypatch, results):
    calls: list[dict] = []

    async def fake_once(settings, payload, *, event_future=None):
        calls.append({"settings": dict(settings), "payload": dict(payload)})
        return dict(results[len(calls) - 1])

    monkeypatch.setattr(modules_service, "_invoke_ollama_once", fake_once)
    return calls


@pytest.mark.anyio
async def test_invoke_uses_tier_model_for_calling_feature(monkeypatch):
    calls = _capture_once(monkeypatch, [{"status": "succeeded"}])
    token = llm_usage.set_current_feature("ticket_ai_tags")
    try:
        await modules_service._invoke_ollama(SETTINGS, {"prompt": "hi"})
    finally:
        llm_usage.reset_current_feature(token)
    assert calls[0]["payload"]["model"] == "small-model"


IMAGES = [{"mime_type": "image/png", "data": "aGk="}]


@pytest.mark.anyio
@pytest.mark.parametrize(("feature", "override", "settings", "images", "model", "tier"), [
    ("ticket_files", None, SETTINGS, IMAGES, "vision-model", "image"),
    ("ticket_files", "reasoning", SETTINGS, IMAGES, "big-model", "reasoning"),
    ("ai_custom_prompt", "fast", SETTINGS, IMAGES, "vision-model", "image"),
    ("ai_custom_prompt", "fast", SETTINGS, [], "small-model", "fast"),
    ("ai_custom_prompt", "fast", {**SETTINGS, "image_model": ""}, IMAGES, None, "image"),
])
async def test_requests_with_images_use_the_image_model(
    monkeypatch, overrides, feature, override, settings, images, model, tier
):
    if override:
        overrides[feature] = override
    calls = _capture_once(monkeypatch, [{"status": "succeeded"}])
    token = llm_usage.set_current_feature(feature)
    try:
        await modules_service._invoke_ollama(settings, {"prompt": "hi", "images": images})
    finally:
        llm_usage.reset_current_feature(token)
    assert calls[0]["payload"].get("model") == model
    assert calls[0]["payload"]["tier"] == tier


@pytest.mark.anyio
async def test_invoke_keeps_explicit_payload_model(monkeypatch):
    calls = _capture_once(monkeypatch, [{"status": "succeeded"}])
    token = llm_usage.set_current_feature("ticket_ai_tags")
    try:
        await modules_service._invoke_ollama(SETTINGS, {"prompt": "hi", "model": "chosen"})
    finally:
        llm_usage.reset_current_feature(token)
    assert calls[0]["payload"]["model"] == "chosen"


@pytest.mark.anyio
async def test_invoke_tries_fallback_once_when_main_provider_fails(monkeypatch):
    settings = {**SETTINGS, "fallback_provider": "openai", "fallback_model": "gpt-4.1-mini", "fallback_api_key": "k"}
    calls = _capture_once(monkeypatch, [
        {"status": "failed", "last_error": "HTTP 503", "provider": "ollama"},
        {"status": "succeeded"},
    ])
    result = await modules_service._invoke_ollama(settings, {"prompt": "hi"})
    assert len(calls) == 2
    assert calls[1]["settings"]["provider"] == "openai"
    assert calls[1]["payload"]["model"] == "gpt-4.1-mini"
    assert calls[1]["payload"]["provider"] == "openai"
    assert result["status"] == "succeeded"
    assert result["fallback_used"] is True
    assert result["primary_error"] == "HTTP 503"


@pytest.mark.anyio
async def test_invoke_without_fallback_returns_failure(monkeypatch):
    calls = _capture_once(monkeypatch, [{"status": "failed", "last_error": "HTTP 503"}])
    result = await modules_service._invoke_ollama(SETTINGS, {"prompt": "hi"})
    assert len(calls) == 1
    assert result["status"] == "failed"


@pytest.mark.anyio
async def test_invoke_does_not_fall_back_after_streaming_started(monkeypatch):
    settings = {**SETTINGS, "fallback_model": "backup"}
    calls: list[dict] = []
    received: list[str] = []

    async def fake_once(settings, payload, *, event_future=None):
        calls.append(payload)
        await payload["on_delta"]("partial")
        return {"status": "failed", "last_error": "connection reset"}

    async def on_delta(text):
        received.append(text)

    monkeypatch.setattr(modules_service, "_invoke_ollama_once", fake_once)
    result = await modules_service._invoke_ollama(settings, {"prompt": "hi", "on_delta": on_delta})
    assert len(calls) == 1
    assert received == ["partial"]
    assert result["status"] == "failed"


@pytest.mark.anyio
async def test_dedicated_settings_pin_their_model_and_skip_fallback(monkeypatch):
    calls = _capture_once(monkeypatch, [{"status": "failed"}])
    token = llm_usage.set_current_feature("ticket_ai_tags")
    try:
        await modules_service.invoke_llm_with_settings(
            {**SETTINGS, "model": "dedicated", "fallback_model": "backup"}, {"prompt": "hi"},
        )
    finally:
        llm_usage.reset_current_feature(token)
    assert len(calls) == 1
    assert calls[0]["payload"]["model"] == "dedicated"


def test_ollama_module_settings_read_tier_and_fallback_env(monkeypatch):
    monkeypatch.setenv("OLLAMA_FAST_MODEL", "small-model")
    monkeypatch.setenv("OLLAMA_REASONING_MODEL", "big-model")
    monkeypatch.setenv("OLLAMA_IMAGE_MODEL", "vision-model")
    monkeypatch.setenv("OLLAMA_FALLBACK_PROVIDER", "OpenAI")
    monkeypatch.setenv("OLLAMA_FALLBACK_MODEL", "gpt-4.1-mini")
    settings = modules_service._coerce_settings("ollama", {}, None)
    assert settings["fast_model"] == "small-model"
    assert settings["reasoning_model"] == "big-model"
    assert settings["image_model"] == "vision-model"
    assert settings["fallback_provider"] == "openai"
    assert settings["fallback_model"] == "gpt-4.1-mini"


def test_ollama_module_settings_ignore_unknown_fallback_provider():
    settings = modules_service._coerce_settings("ollama", {"fallback_provider": "bogus"}, None)
    assert settings["fallback_provider"] == ""
