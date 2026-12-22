"""Sends AI requests to Claude with Anthropic's own library."""

from __future__ import annotations

import re
from typing import Any, Awaitable, Callable, Mapping, Sequence

BASE_URL = "https://api.anthropic.com"
DEFAULT_MODEL = "claude-opus-5-6"
# Thinking counts towards the limit, so a small one leaves no room to answer.
MIN_MAX_TOKENS = 4096
_EFFORT = {"fast": "low", "standard": "medium", "reasoning": "high"}
_TAKES_EFFORT = re.compile(r"claude-(?:(?:fable|mythos|opus|sonnet|haiku)-5|(?:opus|sonnet)-4-[6-9])")
# Models whose declined requests Anthropic can pass to another Claude model.
_HAS_FALLBACK = re.compile(r"claude-(?:fable-5(?:-[12])?|opus-5(?:-[56])?|sonnet-5-[56])")
_FALLBACK_BETA = "server-side-fallback-2026-07-01"


class ProviderRejected(Exception):
    """Claude answered with an HTTP error."""

    def __init__(self, status_code: int, text: str, retry_after: str | None = None) -> None:
        super().__init__(f"HTTP {status_code}")
        self.status_code = status_code
        self.text = text
        self.retry_after = retry_after


class ProviderUnreachable(Exception):
    """No connection could be made, so the request can be tried again."""


class AnswerDeclined(Exception):
    """Claude did not give a usable answer, although the request worked."""

    def __init__(self, message: str, usage: tuple[int, int]) -> None:
        super().__init__(message)
        self.usage = usage


def model_name(model: str) -> str:
    """The Claude model to use; a local model's name means none was chosen."""

    return model if "claude" in model else DEFAULT_MODEL


def _message_content(content: Any) -> Any:
    if not isinstance(content, list):
        return str(content or "")
    return [part for part in content if isinstance(part, Mapping)]


def build_body(
    *,
    model: str,
    prompt: str,
    messages: Sequence[Mapping[str, Any]] | None,
    images: Sequence[Mapping[str, Any]],
    schema: Mapping[str, Any] | None,
    max_tokens: int,
    tier: str,
    base_url: str,
) -> dict[str, Any]:
    """The request for ``client.beta.messages.stream``."""

    messages = list(messages or [{"role": "user", "content": prompt}])
    system = "\n\n".join(str(item.get("content") or "") for item in messages if item.get("role") == "system")
    turns = [
        {"role": item["role"], "content": _message_content(item.get("content"))}
        for item in messages
        if item.get("role") in {"user", "assistant"}
    ]
    if images and turns:
        content = turns[-1]["content"]
        text = content if isinstance(content, list) else [{"type": "text", "text": content}]
        turns[-1]["content"] = [
            {"type": "image",
             "source": {"type": "base64", "media_type": image["mime_type"], "data": str(image["data"])}}
            for image in images
        ] + text
    body: dict[str, Any] = {"model": model, "messages": turns, "max_tokens": max(max_tokens, MIN_MAX_TOKENS)}
    if system:
        # Instructions are the same on every request, so they can be cached.
        body["system"] = [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
    output: dict[str, Any] = {}
    if _TAKES_EFFORT.match(model):
        output["effort"] = _EFFORT.get(tier, "medium")
    if schema:
        output["format"] = {"type": "json_schema", "schema": dict(schema)}
    if output:
        body["output_config"] = output
    if base_url == BASE_URL and _HAS_FALLBACK.fullmatch(model):
        body["fallbacks"] = "default"
        body["betas"] = [_FALLBACK_BETA]
    return body


def _client(*, api_key: str, base_url: str, timeout: float) -> Any:
    import anthropic

    # Retries are made by the caller, which records each attempt.
    return anthropic.AsyncAnthropic(api_key=api_key or None, base_url=base_url, timeout=timeout, max_retries=0)


async def send(
    body: Mapping[str, Any],
    *,
    api_key: str,
    base_url: str,
    timeout: float,
    on_delta: Callable[[str], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    """Send one request and return the answer in MyPortal's own shape."""

    import anthropic

    try:
        async with _client(api_key=api_key, base_url=base_url, timeout=timeout) as client:
            async with client.beta.messages.stream(**body) as stream:
                async for text in stream.text_stream:
                    if on_delta:
                        await on_delta(text)
                message = await stream.get_final_message()
    except anthropic.APITimeoutError as exc:
        raise TimeoutError("Claude did not answer in time") from exc
    except anthropic.APIConnectionError as exc:
        raise ProviderUnreachable("Could not connect to Claude") from exc
    except anthropic.APIStatusError as exc:
        raise ProviderRejected(exc.status_code, exc.response.text, exc.response.headers.get("retry-after")) from exc
    used = message.usage
    usage = (
        used.input_tokens + (used.cache_creation_input_tokens or 0) + (used.cache_read_input_tokens or 0),
        used.output_tokens,
    )
    if message.stop_reason == "refusal":
        raise AnswerDeclined("Claude declined to answer this request", usage)
    if message.stop_reason == "schema_enforcement_failed":
        raise AnswerDeclined("Claude's answer did not match the expected format", usage)
    texts = [block.text for block in message.content if block.type == "text"]
    # With a schema the last text block holds the whole JSON answer.
    has_schema = "format" in (body.get("output_config") or {})
    text = (texts[-1] if texts else "") if has_schema else "".join(texts)
    return {
        "response": text,
        "message": text,
        "model": message.model,
        "stop_reason": message.stop_reason,
        "usage": {"input_tokens": usage[0], "output_tokens": usage[1]},
    }
