"""AI requests for features that may have an AI server of their own.

The troubleshooter, health check, crash dump analysis, RMM findings and the
marketing assistant use the server named in their settings. Without one they
use the shared AI module, with its model tiers and fallback provider.
"""

from __future__ import annotations

from importlib import import_module
from typing import Any, Mapping
from urllib.parse import urlsplit

from app.services import llm_usage

# Long analyses, and room for a model that thinks before it answers.
_MAX_TOKENS = 16_000


class RequestFailed(RuntimeError):
    """The AI server could not be reached or refused the request."""


def _provider(base_url: str) -> str:
    # "llamacpp" is any server that copies the chat completions API, Ollama's
    # own included; unlike "openai" it never replaces a local address.
    return "anthropic" if urlsplit(base_url).hostname == "api.anthropic.com" else "llamacpp"


def _text(result: Mapping[str, Any]) -> str:
    response = result.get("response")
    if isinstance(response, Mapping):
        response = response.get("response") or response.get("text") or response.get("message")
    if isinstance(response, Mapping):
        response = response.get("content")
    return str(response or "").strip()


async def chat(
    llm: Mapping[str, Any],
    messages: list[dict[str, str]],
    *,
    feature: str,
    json_mode: bool = False,
    limit: int = 64 * 1024,
) -> str:
    """Send one chat request and return the answer; raises when there is none."""

    modules_service = import_module("app.services.modules")

    payload: dict[str, Any] = {
        "messages": messages,
        "prompt": "\n\n".join(str(message.get("content") or "") for message in messages),
        "usage_feature": feature,
    }
    if json_mode:
        payload["format"] = "json"

    shared = False
    if llm.get("shared"):
        module = await modules_service.get_module("ollama", redact=False)
        shared = bool(module and module.get("enabled"))
    if shared:
        if llm.get("model_override"):
            payload["model"] = llm["model_override"]
        result = await modules_service.trigger_module("ollama", payload, background=False)
    else:
        base_url = str(llm.get("base_url") or "").rstrip("/")
        model = str(llm.get("model_override") or llm.get("default_model") or llm.get("model") or "")
        payload.update(model=model, max_tokens=_MAX_TOKENS)
        token = llm_usage.set_current_feature(feature)
        try:
            result = await modules_service.invoke_llm_with_settings(
                {"provider": _provider(base_url), "base_url": base_url, "model": model,
                 "api_key": str(llm.get("api_key") or "")},
                payload,
            )
        finally:
            llm_usage.reset_current_feature(token)

    if not modules_service.module_result_succeeded(result):
        reason = result.get("last_error") or result.get("error") or result.get("reason") or "no answer"
        raise RequestFailed(f"The AI request failed: {reason}")
    text = _text(result)[:limit]
    if not text:
        raise ValueError("The AI model returned an empty response")
    return text
