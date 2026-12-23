"""Options sent with each AI model request, independent of the calling feature."""

from __future__ import annotations

import asyncio
import os
import re
import weakref
from typing import Any, Callable, Mapping, Sequence

import httpx

from app.core.logging import log_warning

# Ollama loads a model again whenever the requested context size changes, so
# sizes grow in a few steps instead of matching each prompt exactly.
_CONTEXT_STEPS = (8192, 16384, 32768, 65536, 131072)
_DEFAULT_CONTEXT_MAX = 32768
_DEFAULT_ANSWER_TOKENS = 1024
_TIER_CONTEXT_ENV = {
    "fast": "OLLAMA_FAST_NUM_CTX",
    "reasoning": "OLLAMA_REASONING_NUM_CTX",
    "image": "OLLAMA_IMAGE_NUM_CTX",
}
_SERVER_DEFAULT = {"0", "server"}


def _positive_int(name: str) -> int | None:
    try:
        value = int(os.getenv(name, "").strip())
    except ValueError:
        return None
    return value if value > 0 else None


def estimate_tokens(text: str) -> int:
    """Cautious token estimate; logs and addresses tokenise worse than prose."""

    return (len(text) + 2) // 3


def context_window(prompt: str, *, max_tokens: int | None = None, tier: str = "standard") -> int | None:
    """Context size to request from Ollama, or ``None`` for the server's own.

    Ollama silently discards the start of a prompt that is longer than its
    context, which is where the instructions are.
    """

    for name in (_TIER_CONTEXT_ENV.get(tier), "OLLAMA_NUM_CTX"):
        raw = os.getenv(name, "").strip().lower() if name else ""
        if raw in _SERVER_DEFAULT:
            return None
        if name and (fixed := _positive_int(name)):
            size = fixed
            break
    else:
        size = 0
    needed = estimate_tokens(prompt) + (max_tokens or _DEFAULT_ANSWER_TOKENS)
    if not size:
        limit = _positive_int("OLLAMA_NUM_CTX_MAX") or _DEFAULT_CONTEXT_MAX
        size = next((step for step in _CONTEXT_STEPS if needed <= step <= limit), limit)
    if needed > size:
        log_warning(
            "AI prompt may be longer than the model context window",
            estimated_tokens=needed,
            num_ctx=size,
            tier=tier,
        )
    return size


# --- Building the request ---------------------------------------------------

PROVIDERS = frozenset({"ollama", "openai", "llamacpp", "anthropic"})
_LOCAL_OLLAMA = re.compile(r"https?://(?:127\.0\.0\.1|localhost):11434")
_HOSTED = {"openai": "https://api.openai.com", "anthropic": "https://api.anthropic.com"}
DEFAULT_OLLAMA_BASE_URL = "http://127.0.0.1:11434"

DEFAULT_TEMPERATURE = 0.3
# Stops a model that keeps repeating itself; longer than any normal answer.
_DEFAULT_MAX_TOKENS = {"fast": 2048, "standard": 4096, "reasoning": 8192}
_THINKING_MIN_MAX_TOKENS = 4096
# llama.cpp counts a reasoning model's thinking (``reasoning_content``)
# against ``max_tokens``. Budgets sized for the final answer alone ran out
# mid-thought with finish_reason="length" and an empty answer, so local
# llama.cpp requests always leave this much room for reasoning first.
_LLAMACPP_MIN_MAX_TOKENS = 2048
# OpenAI models that think first: no temperature, and a differently named limit.
_OPENAI_THINKING_MODEL = re.compile(r"(?:o\d|gpt-(?:[5-9]|\d\d))")

# Options a server has refused, by (base URL, model), so they are not sent again.
_refused: dict[tuple[str, str], set[str]] = {}


def forget_limits() -> None:
    _refused.clear()


def provider_base_url(provider: str, configured: Any) -> str:
    url = str(configured or "").strip().rstrip("/")
    hosted = _HOSTED.get(provider)
    if hosted and _LOCAL_OLLAMA.fullmatch(url):
        url = ""  # The built-in default address, which only suits Ollama.
    return url or hosted or DEFAULT_OLLAMA_BASE_URL


def _whole_number(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def max_tokens(payload: Mapping[str, Any], tier: str) -> int:
    return _whole_number(payload.get("max_tokens"), _DEFAULT_MAX_TOKENS.get(tier, 4096))


def _with_images(messages: list[Any], images: Sequence[Mapping[str, Any]]) -> list[Any]:
    """Add images to the last user message as chat-completions content parts."""

    from app.services.ai_attachments import image_message_parts

    updated = list(messages)
    for index in range(len(updated) - 1, -1, -1):
        message = updated[index]
        if isinstance(message, Mapping) and message.get("role") == "user":
            content = message.get("content")
            parts = list(content) if isinstance(content, list) else [{"type": "text", "text": str(content or "")}]
            updated[index] = {**message, "content": parts + image_message_parts(list(images))}
            break
    return updated


def ollama_body(
    payload: Mapping[str, Any], *, model: str, prompt: str, images: Sequence[Mapping[str, Any]],
    base_url: str, streaming: bool,
) -> dict[str, Any]:
    tier = str(payload.get("tier") or "standard")
    refused = _refused.get((base_url, model), set())
    body: dict[str, Any] = {
        "model": model,
        "prompt": prompt,
        "stream": streaming,
        # Loading a model takes far longer than answering, so keep it loaded.
        "keep_alive": os.getenv("OLLAMA_KEEP_ALIVE", "").strip() or "30m",
    }
    if images:
        body["images"] = [str(image["data"]) for image in images]
    if payload.get("json_schema") and "schema" not in refused:
        body["format"] = payload["json_schema"]
    elif payload.get("format") is not None:
        body["format"] = payload["format"]
    temperature = payload.get("temperature")
    options: dict[str, Any] = {
        "temperature": DEFAULT_TEMPERATURE if temperature is None else temperature,
        "num_predict": max_tokens(payload, tier),
    }
    num_ctx = payload.get("num_ctx")
    if num_ctx is None:
        num_ctx = context_window(prompt, max_tokens=payload.get("max_tokens"), tier=tier)
    if num_ctx is not None:
        options["num_ctx"] = num_ctx
    body["options"] = options
    return body


def chat_body(
    payload: Mapping[str, Any], *, provider: str, model: str, prompt: str, images: Sequence[Mapping[str, Any]],
    base_url: str, streaming: bool,
) -> dict[str, Any]:
    """Body for OpenAI and servers that copy its chat completions API."""

    refused = _refused.get((base_url, model), set())
    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        messages = [{"role": "user", "content": prompt}]
    if images:
        messages = _with_images(messages, images)
    body: dict[str, Any] = {"model": model, "messages": messages, "stream": streaming}
    limit = max_tokens(payload, str(payload.get("tier") or "standard"))
    thinks = provider == "openai" and bool(_OPENAI_THINKING_MODEL.match(model))
    if thinks or "max_tokens" in refused:
        body["max_completion_tokens"] = max(limit, _THINKING_MIN_MAX_TOKENS)
    else:
        body["max_tokens"] = max(limit, _LLAMACPP_MIN_MAX_TOKENS) if provider == "llamacpp" else limit
    if not thinks and "temperature" not in refused:
        temperature = payload.get("temperature")
        body["temperature"] = DEFAULT_TEMPERATURE if temperature is None else temperature
    if payload.get("response_format") is not None:
        body["response_format"] = payload["response_format"]
    elif payload.get("json_schema") and "schema" not in refused:
        body["response_format"] = {
            "type": "json_schema",
            "json_schema": {"name": "answer", "strict": True, "schema": payload["json_schema"]},
        }
    elif payload.get("format") == "json":
        body["response_format"] = {"type": "json_object"}
    if streaming and provider == "openai":
        # OpenAI only reports token usage for streamed responses on request.
        body["stream_options"] = {"include_usage": True}
    return body


# --- When a request fails ---------------------------------------------------

_BRIEF_FAILURES = frozenset({408, 429, 500, 502, 503, 504, 529})


def is_brief_failure(status_code: int) -> bool:
    return status_code in _BRIEF_FAILURES


def learn_from_rejection(base_url: str, model: str, body: Mapping[str, Any], error: str) -> bool:
    """Note an option the server refused; whether sending again could work."""

    error = error.casefold()
    refused = _refused.setdefault((base_url, model), set())
    uses_schema = isinstance(body.get("format"), Mapping) or (
        isinstance(body.get("response_format"), Mapping) and body["response_format"].get("type") == "json_schema"
    )
    option = None
    if "max_tokens" in body and "max_completion_tokens" in error:
        option = "max_tokens"
    elif "temperature" in body and "temperature" in error:
        option = "temperature"
    elif uses_schema and any(word in error for word in ("schema", "format", "unmarshal", "grammar")):
        option = "schema"
    if option is None or option in refused:
        return False
    refused.add(option)
    return True


def retry_delay(attempt: int, retry_after: str | None) -> float:
    try:
        asked = float(retry_after or "")
    except ValueError:
        asked = 0.0
    return min(asked if asked > 0 else 2.0 * 3**attempt, 30.0)


async def wait_before_retry(seconds: float) -> None:
    await asyncio.sleep(seconds)


# --- Connections ------------------------------------------------------------

_clients: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[Any, Any]]" = weakref.WeakKeyDictionary()


async def shared_client(factory: Callable[..., Any], timeout: httpx.Timeout) -> Any:
    """An HTTP client that stays open, so later requests skip connecting."""

    clients = _clients.setdefault(asyncio.get_running_loop(), {})
    key = (factory, timeout.read)
    client = clients.get(key)
    if client is None or getattr(client, "is_closed", False) is True:
        client = clients[key] = await factory(timeout=timeout).__aenter__()
    return client
