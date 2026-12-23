"""Which model each MyPortal AI function runs on.

Every AI function (an :mod:`app.services.llm_usage` feature) runs on one of
four tiers:

* ``fast`` – short, structured jobs such as tags and classification;
* ``standard`` – everyday writing such as summaries and replies;
* ``reasoning`` – longer analysis such as building report queries;
* ``image`` – reading screenshots and photos, which needs a vision model.

The AI module's ``fast_model``, ``reasoning_model`` and ``image_model`` settings
(``OLLAMA_FAST_MODEL`` / ``OLLAMA_REASONING_MODEL`` / ``OLLAMA_IMAGE_MODEL``)
name the model for those tiers; when a tier has no model the module's main model is used, so nothing
changes until an admin configures one. Built-in defaults below pick a tier per
function and a super admin can override them on the LLM Usage page. A request
that carries images uses the image tier whichever tier its function is on,
because a text-only model rejects or ignores them.

The module can also name a fallback provider (``OLLAMA_FALLBACK_*``) that is
tried once when the main provider fails.
"""

from __future__ import annotations

import time
from importlib import import_module
from typing import Any, Mapping
from urllib.parse import urlsplit

from loguru import logger

from app.repositories import llm_feature_tiers as tiers_repo
from app.services.llm_request import PROVIDERS

FAST = "fast"
STANDARD = "standard"
REASONING = "reasoning"
IMAGE = "image"
TIERS: tuple[str, ...] = (FAST, STANDARD, REASONING, IMAGE)
TIER_LABELS = {FAST: "Fast", STANDARD: "Standard", REASONING: "Reasoning", IMAGE: "Image"}
TIER_USES = {
    FAST: "Short structured jobs such as tags.",
    STANDARD: "Everyday writing such as summaries and replies.",
    REASONING: "Long investigations and report queries.",
    IMAGE: "Any request that includes a screenshot or photo. Needs a model that can read images.",
}
# Module setting and environment variable naming each tier's own model.
_TIER_SETTINGS = {
    FAST: ("fast_model", "OLLAMA_FAST_MODEL"),
    REASONING: ("reasoning_model", "OLLAMA_REASONING_MODEL"),
    IMAGE: ("image_model", "OLLAMA_IMAGE_MODEL"),
}

# Functions that never use a chat model, so they have no tier.
NON_CHAT_FEATURES = frozenset({"rag_embeddings", "rag_rerank", "speech_transcription"})
# Functions that can have an AI server of their own (``TROUBLESHOOT_LLM_*`` and
# similar). A tier applies only while they use the shared AI module.
OWN_PROVIDER_FEATURES = frozenset({
    "ai_troubleshooter",
    "ai_health_check",
    "minidump_analysis",
    "rmm_findings",
    "marketing_assistant",
})

# Functions a person is waiting for; their requests go before background work.
INTERACTIVE_FEATURES = frozenset({
    "agent",
    "agent_actions",
    "agent_lookups",
    "agent_follow_up",
    "ticket_reply_suggestions",
    "ticket_writing",
    "ticket_time_entry_drafts",
    "knowledge_base_search",
    "reporting_ai_query",
    "product_descriptions",
    "rmm_script_summaries",
    "report_summaries",
    "ticket_form_help",
    "form_fill",
    "rmm_script_drafts",
    "automation_drafts",
    "chat_assistant",
    "matrix_waiting_assistant",
})

DEFAULT_TIERS: dict[str, str] = {
    "ticket_ai_tags": FAST,
    "ticket_triage": FAST,
    "ticket_writing": FAST,
    "ticket_form_help": FAST,
    "form_fill": FAST,
    "ticket_history_notes": FAST,
    "chat_assistant": FAST,
    "agent_actions": FAST,
    "agent_lookups": FAST,
    "agent_follow_up": FAST,
    "ticket_sentiment": FAST,
    "ai_rename_ticket": FAST,
    "ai_classify_ticket": FAST,
    "knowledge_base_tags": FAST,
    "service_status_tags": FAST,
    "resolution_step_reviews": FAST,
    "shipment_tracking": FAST,
    "rag_relationships": FAST,
    "reporting_ai_query": REASONING,
    "ticket_files": IMAGE,
}

_CACHE_SECONDS = 60.0
# Loaded overrides and when they were loaded (``time.monotonic()``).
_CACHE: dict[str, Any] = {}


def invalidate_cache() -> None:
    _CACHE.clear()


def default_tier(feature: str) -> str:
    return DEFAULT_TIERS.get(feature, REASONING if feature in OWN_PROVIDER_FEATURES else STANDARD)


def _has_own_provider(feature: str | None) -> bool:
    if feature not in OWN_PROVIDER_FEATURES:
        return False
    from app.core.config import get_settings
    tray = import_module("app.services.tray")

    settings = get_settings()
    prefix = {"rmm_findings": "findings", "marketing_assistant": "marketing_assistant"}.get(str(feature))
    if prefix and any(str(getattr(settings, f"{prefix}_llm_{name}", "") or "").strip()
                      for name in ("base_url", "model", "api_key")):
        return True
    return tray.troubleshooter_has_own_llm()


def unrouted_note(feature: str) -> str | None:
    """Why a function has no tier, in plain language, or ``None``."""

    if feature in NON_CHAT_FEATURES:
        return "Not a chat model"
    if _has_own_provider(feature):
        return "Uses the troubleshooter AI settings"
    if feature == "model_trials":
        return "Uses the model being tried"
    return None


def is_routable(feature: str | None) -> bool:
    return bool(feature) and feature not in NON_CHAT_FEATURES and feature != "model_trials" and not _has_own_provider(feature)


async def _overrides() -> dict[str, str]:
    now = time.monotonic()
    if "overrides" in _CACHE and now - _CACHE["loaded_at"] < _CACHE_SECONDS:
        return _CACHE["overrides"]
    try:
        overrides = await tiers_repo.list_overrides()
    except Exception as exc:  # pragma: no cover - database fault
        logger.warning("Could not load AI model tier overrides", error=str(exc))
        overrides = {}
    overrides = {key: value for key, value in overrides.items() if value in TIERS}
    _CACHE["overrides"] = overrides
    _CACHE["loaded_at"] = now
    return overrides


async def tier_for(feature: str | None) -> str:
    if not is_routable(feature):
        return default_tier(str(feature))
    return (await _overrides()).get(str(feature)) or default_tier(str(feature))


async def tier_for_request(feature: str | None, *, has_images: bool) -> str:
    """The tier one request runs on: images need the image tier.

    A function that is on the image tier by default always sends images, so an
    admin who moved it to another tier chose that tier for its images.
    """

    if has_images and default_tier(str(feature)) != IMAGE:
        return IMAGE
    return await tier_for(feature)


async def tier_assignments(features: list[str]) -> dict[str, dict[str, Any]]:
    """Tier, default tier and whether it was overridden, per feature."""

    overrides = await _overrides()
    result: dict[str, dict[str, Any]] = {}
    for feature in features:
        if not is_routable(feature):
            continue
        default = default_tier(feature)
        tier = overrides.get(feature) or default
        result[feature] = {"tier": tier, "default": default, "overridden": tier != default}
    return result


async def set_tier(feature: str, tier: str, *, user_id: int | None) -> None:
    if tier not in TIERS:
        raise ValueError("Choose fast, standard, reasoning or image.")
    if not is_routable(feature):
        raise ValueError("This function does not use a chat model.")
    if tier == default_tier(feature):
        await tiers_repo.clear_override(feature)
    else:
        await tiers_repo.set_override(feature, tier, user_id=user_id)
    invalidate_cache()


def tier_models(settings: Mapping[str, Any]) -> dict[str, str]:
    """The model each tier runs on; a blank tier uses the main model."""

    main = str(settings.get("model") or "").strip()
    return {
        FAST: str(settings.get("fast_model") or "").strip() or main,
        STANDARD: main,
        REASONING: str(settings.get("reasoning_model") or "").strip() or main,
        IMAGE: str(settings.get("image_model") or "").strip() or main,
    }


def model_for_tier(tier: str, settings: Mapping[str, Any]) -> str | None:
    """The tier's own model, or ``None`` to use the main model."""

    if tier not in _TIER_SETTINGS:
        return None
    return str(settings.get(_TIER_SETTINGS[tier][0]) or "").strip() or None


def fallback_settings(settings: Mapping[str, Any]) -> dict[str, Any] | None:
    """Provider settings for the fallback, or ``None`` when none is set."""

    model = str(settings.get("fallback_model") or "").strip()
    base_url = str(settings.get("fallback_base_url") or "").strip()
    if not (model or base_url):
        return None
    provider = str(settings.get("fallback_provider") or "").strip().lower()
    if provider not in PROVIDERS:
        provider = str(settings.get("provider") or "ollama").strip().lower() or "ollama"
    return {
        "provider": provider,
        "base_url": base_url,
        "model": model or str(settings.get("model") or "").strip(),
        "api_key": str(settings.get("fallback_api_key") or "").strip(),
        "prompt": settings.get("prompt") or "",
    }


def _address(value: Any) -> str:
    """A server address without any user name or password in it."""

    try:
        parts = urlsplit(str(value or "").strip())
    except ValueError:
        return "Set"
    return parts._replace(netloc=parts.netloc.rpartition("@")[2], query="", fragment="").geturl()


def _tier_variables(tier: str, settings: Mapping[str, Any]) -> list[dict[str, str]]:
    """The environment variables that change a tier, with their current values."""

    if tier in _TIER_SETTINGS:
        key, name = _TIER_SETTINGS[tier]
        return [{"name": name, "value": str(settings.get(key) or "").strip()}]
    return [
        {"name": "OLLAMA_MODEL", "value": str(settings.get("model") or "").strip()},
        {"name": "OLLAMA_PROVIDER", "value": str(settings.get("provider") or "ollama")},
        {"name": "OLLAMA_BASE_URL", "value": _address(settings.get("base_url"))},
    ]


def _fallback_variables(settings: Mapping[str, Any]) -> list[dict[str, str]]:
    return [
        {"name": "OLLAMA_FALLBACK_MODEL", "value": str(settings.get("fallback_model") or "").strip()},
        {"name": "OLLAMA_FALLBACK_PROVIDER", "value": str(settings.get("fallback_provider") or "").strip()},
        {"name": "OLLAMA_FALLBACK_BASE_URL", "value": _address(settings.get("fallback_base_url"))},
        # The key itself is never shown.
        {"name": "OLLAMA_FALLBACK_API_KEY", "value": "Set" if str(settings.get("fallback_api_key") or "").strip() else ""},
    ]


def routing_summary(settings: Mapping[str, Any]) -> dict[str, Any]:
    """Plain-language description of the configured tiers and fallback."""

    fallback = fallback_settings(settings)
    models = tier_models(settings)
    return {
        "provider": str(settings.get("provider") or "ollama"),
        "models": [
            {
                "tier": tier,
                "label": TIER_LABELS[tier],
                "model": models[tier],
                "uses_main": tier != STANDARD and models[tier] == models[STANDARD],
                "used_for": TIER_USES[tier],
                "variables": _tier_variables(tier, settings),
            }
            for tier in TIERS
        ],
        "fallback": (
            {"provider": fallback["provider"], "model": fallback["model"]} if fallback else None
        ),
        "fallback_variables": _fallback_variables(settings),
    }
