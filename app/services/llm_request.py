"""Options sent with each AI model request, independent of the calling feature."""

from __future__ import annotations

import os

from app.core.logging import log_warning

# Ollama loads a model again whenever the requested context size changes, so
# sizes grow in a few steps instead of matching each prompt exactly.
_CONTEXT_STEPS = (8192, 16384, 32768, 65536, 131072)
_DEFAULT_CONTEXT_MAX = 32768
_DEFAULT_ANSWER_TOKENS = 1024
_TIER_CONTEXT_ENV = {"fast": "OLLAMA_FAST_NUM_CTX", "reasoning": "OLLAMA_REASONING_NUM_CTX"}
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
