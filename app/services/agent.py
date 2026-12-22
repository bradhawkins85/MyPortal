from __future__ import annotations

import asyncio
import importlib
import json
import os
import re
import time
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Any, Awaitable, Callable, Mapping, Sequence, get_args

from app.core.ai_identity import (
    agent_instructions,
    get_agent_name,
    personalise_agent_text,
)
from app.core.database import db
from app.core.features import get_registry, module_name_for_slug
from app.core.logging import log_error, log_info, log_warning
from app.repositories import m365_best_practices as m365_bp_repo
from app.repositories import rag_index as rag_index_repo
from app.repositories import reporting as reporting_repo
from app.repositories import shop as shop_repo
from app.repositories import staff as staff_repo
from app.repositories import staff_custom_fields as staff_custom_fields_repo
from app.repositories import tickets as tickets_repo
from app.repositories import ticket_attachments as ticket_attachments_repo
from app.schemas.agent import AgentSourceFeaturePackItem, AgentSources
from app.services import agent_lookups, ai_citations, ai_consent
from app.services import company_access
from app.services import backup_jobs as backup_jobs_service
from app.services import issues as issues_service
from app.services import reports as reports_service
from app.services import knowledge_base as knowledge_base_service
from app.services import modules as modules_service
from app.services import rag_index as rag_index_service
from app.services import rag_relationships as rag_relationship_service
from app.services import rag_permissions
from app.services import rag_retrieval
from app.services.agent_sources import (
    SOURCE_REGISTRY,
    SOURCE_TYPE_CAPS as _SOURCE_TYPE_CAPS,
    canonical_source_type,
)
from app.services.ai_prompt_security import (
    UntrustedRecord,
    build_prompt,
    fit_prompt,
)

tiktoken = None
try:
    import tiktoken as _tiktoken
except ImportError:  # pragma: no cover - optional runtime dependency fallback
    pass
else:
    tiktoken = _tiktoken

# Live searches only back up an index that found nothing, for the source list
# in the UI. Index jobs read every record.
_LIVE_RESULT_LIMIT = 25
_INDEX_RESULT_LIMIT = 1_000_000
_MAX_SNIPPET_LENGTH = 320
_LLM_SOURCE_LIMIT = 5
_LLM_RAG_CANDIDATE_LIMIT = 30
_LLM_PROMPT_CHAR_LIMIT = 64000
# Indexed passages run to about 180 words; send them whole rather than cutting
# off the part that answers the question.
_LLM_SNIPPET_LENGTH = 2000
_EVIDENCE_SUMMARY_LENGTH = 500
_CONVERSATION_CONTEXT_CHARS = 4000
_CONVERSATION_TURN_CHARS = 1200
_TICKET_EVIDENCE_CHARS = 6000
_TICKET_EVIDENCE_REPLIES = 12
_DEFAULT_CONTEXT_TOKEN_BUDGET = 12000
# Defensive timeouts so the SSE stream cannot stall indefinitely.
# The RAG retrieval involves DB queries (no command_timeout in the aiomysql
# pool) and a possible remote embedding call; 60 s is generous but bounded.
_RAG_RETRIEVAL_TIMEOUT_S = 60.0
_LIVE_LOOKUP_TIMEOUT_S = 20.0
# The LLM call uses a 15 s httpx timeout for non-streaming, but streaming
# responses can keep the socket alive. 120 s covers slow local models with
# large prompts while still preventing an infinite hang.
_LLM_INVOKE_TIMEOUT_S = 120.0
_MAX_TICKET_ID_QUERY_LENGTH = 1000
_TICKET_MARKER_KEYWORD = "ticket"
_MIN_MARKED_TICKET_ID_DIGITS = 3
_MIN_STANDALONE_TICKET_ID_DIGITS = 4
_SUPPORTED_SOURCE_FILTERS = frozenset(SOURCE_REGISTRY)


_SOURCE_MODELS = {
    name: get_args(field.annotation)[0]
    for name, field in AgentSources.model_fields.items()
    if name != "feature_packs"
}
# Where the source list expects each record's identifier.
_SOURCE_ID_FIELDS = {
    "knowledge_base": ("slug",),
    "orders": ("order_number",),
    "reports": ("key",),
    "best_practices": ("check_id",),
    "mailboxes": ("user_principal_name",),
}


class AgentContextMode(str, Enum):
    RAG_ONLY = "rag_only"
    DISCOVERY = "discovery"
    FALLBACK = "fallback"


def _context_token_budget() -> int:
    raw_value = os.getenv("AI_CONTEXT_BUDGET", "").strip()
    if not raw_value:
        return _DEFAULT_CONTEXT_TOKEN_BUDGET
    try:
        return max(1024, int(raw_value))
    except ValueError:
        return _DEFAULT_CONTEXT_TOKEN_BUDGET


def _rag_context_token_budget() -> int:
    return min(
        _context_token_budget(),
        int(rag_index_service.get_settings().rag_max_context_tokens),
    )


def _count_tokens(text: str) -> int:
    """Estimate token usage with tiktoken when available, with a safe fallback."""

    if not text:
        return 0
    if tiktoken is None:
        return max(1, (len(text) + 3) // 4)
    try:
        encoding = tiktoken.get_encoding("cl100k_base")
        return len(encoding.encode(text))
    except Exception:  # pragma: no cover - defensive fallback for model data issues
        return max(1, (len(text) + 3) // 4)


def _utc_iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if not isinstance(dt, datetime):
        return str(dt)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def _format_currency(amount: Decimal | None) -> str | None:
    if amount is None:
        return None
    quantized = amount.quantize(Decimal("0.01"))
    return f"${quantized:,.2f}"


def _truncate(value: str | None, limit: int = _MAX_SNIPPET_LENGTH) -> str | None:
    if not value:
        return None
    text = " ".join(str(value).split())
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _for_llm(
    items: Sequence[Mapping[str, Any]], limit: int = _LLM_SOURCE_LIMIT
) -> list[Mapping[str, Any]]:
    """Return the small, highest-ranked subset that is safe to send to the LLM."""

    return list(items[:limit])


def _truncate_prompt_sections(
    sections: list[str], *, limit: int = _LLM_PROMPT_CHAR_LIMIT
) -> str:
    """Join prompt sections while enforcing a hard character budget.

    Source searches can return many records for the UI, but the model should only
    receive the minimum necessary context.  If a future source type adds too much
    text, this guard truncates the prompt rather than leaking excess portal data
    or exhausting the model context window.
    """

    prompt = "\n".join(sections)
    if len(prompt) <= limit:
        return prompt
    notice = "\n\n[Context truncated to keep the LLM prompt within the configured data-minimisation budget.]"
    return prompt[: max(0, limit - len(notice))].rstrip() + notice


def _normalise_memberships(
    memberships: Sequence[Mapping[str, Any]] | None,
) -> list[Mapping[str, Any]]:
    if not memberships:
        return []
    normalised: list[Mapping[str, Any]] = []
    for membership in memberships:
        if isinstance(membership, Mapping):
            normalised.append(membership)
    return normalised


def _extract_company_ids(memberships: Sequence[Mapping[str, Any]]) -> list[int]:
    identifiers: list[int] = []
    for membership in memberships:
        company_id = membership.get("company_id")
        try:
            company_id_int = int(company_id)
        except (TypeError, ValueError):
            continue
        if company_id_int > 0:
            identifiers.append(company_id_int)
    return sorted(set(identifiers))


def _can_access_shop(
    memberships: Sequence[Mapping[str, Any]], *, is_super_admin: bool
) -> bool:
    if is_super_admin:
        return True
    for membership in memberships:
        if any(
            bool(membership.get(flag))
            for flag in ("can_access_shop", "can_access_orders", "can_access_cart")
        ):
            return True
    return False


def _company_summary(memberships: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    summary: list[dict[str, Any]] = []
    for membership in memberships:
        try:
            company_id = int(membership.get("company_id"))
        except (TypeError, ValueError):
            continue
        summary.append(
            {
                "company_id": company_id,
                "company_name": membership.get("company_name")
                or f"Company #{company_id}",
            }
        )
    return summary


def _has_membership_flag(
    memberships: Sequence[Mapping[str, Any]],
    flag: str,
    *,
    is_super_admin: bool,
) -> bool:
    if is_super_admin:
        return True
    return any(bool(membership.get(flag)) for membership in memberships)


def _coerce_user_id(user: Mapping[str, Any]) -> int:
    try:
        return int(user.get("id") or 0)
    except (TypeError, ValueError):
        return 0


def _extract_explicit_ticket_ids(query: str) -> list[int]:
    ids: list[int] = []
    query_text = query or ""
    if len(query_text) > _MAX_TICKET_ID_QUERY_LENGTH:
        return ids

    def _is_word_char(char: str) -> bool:
        return char.isalnum() or char == "_"

    def _has_word_boundaries(start: int, end: int) -> bool:
        no_word_before = start <= 0 or not _is_word_char(query_text[start - 1])
        no_word_after = end == len(query_text) or not _is_word_char(query_text[end])
        return no_word_before and no_word_after

    def _has_explicit_ticket_marker(start: int) -> bool:
        marker_index = start
        while marker_index > 0 and query_text[marker_index - 1].isspace():
            marker_index -= 1
        if marker_index > 0 and query_text[marker_index - 1] == "#":
            return True

        word_end = marker_index
        word_start = word_end
        while word_start > 0 and query_text[word_start - 1].isalpha():
            word_start -= 1
        return query_text[word_start:word_end].casefold() == _TICKET_MARKER_KEYWORD

    index = 0
    while index < len(query_text):
        if not query_text[index].isdigit():
            index += 1
            continue
        start = index
        while index < len(query_text) and query_text[index].isdigit():
            index += 1
        end = index
        value = query_text[start:end]
        if len(value) < _MIN_MARKED_TICKET_ID_DIGITS:
            continue
        if not (
            _has_explicit_ticket_marker(start)
            or (
                len(value) >= _MIN_STANDALONE_TICKET_ID_DIGITS
                and _has_word_boundaries(start, end)
            )
        ):
            continue
        try:
            ticket_id = int(value)
        except (TypeError, ValueError):
            continue
        if ticket_id > 0 and ticket_id not in ids:
            ids.append(ticket_id)
    return ids


_NAMES_A_TICKET = re.compile(r"(#|\bticket)\s*\d", re.IGNORECASE)


def ticket_ids_for(query: str, about_ticket_id: int | None) -> list[int]:
    """The tickets a message is about: those it names, else the page it came from."""

    named = _extract_explicit_ticket_ids(query)
    if named or not about_ticket_id or _NAMES_A_TICKET.search(query or ""):
        return named
    return [about_ticket_id]


def _threshold_for_source(source_type: str | None) -> float:
    thresholds = getattr(rag_retrieval, "_SOURCE_THRESHOLDS", {})
    default = 0.35
    if not source_type:
        return default
    return float(thresholds.get(str(source_type), default))


def _infer_allowed_rag_sources(query: str) -> set[str]:
    """Return all plausible sources without making intent routing an exclusion gate."""
    lowered = (query or "").casefold()
    matched = {
        source_type
        for source_type, definition in SOURCE_REGISTRY.items()
        if any(keyword in lowered for keyword in definition.keywords)
    }
    if _extract_explicit_ticket_ids(query):
        matched.update({"tickets", "ticket_comments"})
    # Broad retrieval is intentional: ranking and per-source caps prioritise matches,
    # while this inclusive set ensures an imperfect keyword guess cannot hide evidence.
    return matched | set(SOURCE_REGISTRY)


def _infer_intent_sources(query: str) -> set[str]:
    """Return only source types explicitly indicated by the user's wording."""

    lowered = (query or "").casefold()
    matched = {
        source_type
        for source_type, definition in SOURCE_REGISTRY.items()
        if any(keyword in lowered for keyword in definition.keywords)
    }
    if _extract_explicit_ticket_ids(query):
        matched.update({"tickets", "ticket_comments"})
    return matched


def _source_allowed(source_type: str | None, allowed_sources: set[str]) -> bool:
    normalised = canonical_source_type(str(source_type or ""))
    return normalised in allowed_sources or (
        normalised.startswith("feature:") and "feature_packs" in allowed_sources
    )


def _filter_rag_candidates(
    candidates: Sequence[Mapping[str, Any]], *, allowed_sources: set[str]
) -> list[dict[str, Any]]:
    filtered: list[dict[str, Any]] = []
    for candidate in candidates:
        source_type = str(candidate.get("source_type") or "")
        if not _source_allowed(source_type, allowed_sources):
            continue
        try:
            score = float(candidate.get("score") or 0)
        except (TypeError, ValueError):
            score = 0.0
        if score < _threshold_for_source(source_type):
            continue
        item = dict(candidate)
        item["score"] = score
        item["was_selected_by_rag"] = True
        filtered.append(item)
    return filtered


def _normalise_source_filters(source_filters: Sequence[str] | None) -> set[str]:
    if not source_filters:
        return set()
    cleaned: set[str] = set()
    for item in source_filters:
        value = canonical_source_type(str(item or ""))
        if value in _SUPPORTED_SOURCE_FILTERS:
            cleaned.add(value)
    return cleaned


def _is_source_enabled(enabled_filters: set[str], source_type: str) -> bool:
    if not enabled_filters:
        return True
    if canonical_source_type(source_type) in enabled_filters:
        return True
    if source_type == "tickets":
        return "ticket_comments" in enabled_filters
    return False


def _apply_source_caps(
    candidates: Sequence[Mapping[str, Any]], *, caps: Mapping[str, int]
) -> list[dict[str, Any]]:
    selected: list[dict[str, Any]] = []
    seen_per_source: dict[str, int] = {}
    for candidate in candidates:
        source_type = str(candidate.get("source_type") or "")
        cap = int(caps.get(source_type, 9999))
        used = seen_per_source.get(source_type, 0)
        if used >= cap:
            continue
        selected.append(dict(candidate))
        seen_per_source[source_type] = used + 1
    return selected


def _calculate_answer_confidence(
    rag_candidates: Sequence[Mapping[str, Any]],
    *,
    preferred_sources: Sequence[str],
) -> tuple[None, str, list[str]]:
    """Return confidence metadata without presenting uncalibrated scores.

    Retrieval scores rank evidence; they are not probabilities that an answer is
    correct.  A numeric value must remain hidden until thresholds have been
    measured and documented against a representative answer-quality evaluation
    set.
    """

    found_sources = set()
    for candidate in rag_candidates:
        source_type = str(candidate.get("source_type") or "").casefold()
        if source_type:
            found_sources.add(source_type)
    missing = [source for source in preferred_sources if source not in found_sources]
    return None, "not_calibrated", missing


def _stage(
    name: str, status: str = "complete", data: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    payload: dict[str, Any] = {"name": name, "status": status}
    if data is not None:
        payload["data"] = dict(data)
    return payload


def _summarise_rag_by_source(
    candidates: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, int]]:
    evidence: dict[str, list[dict[str, Any]]] = {
        "tickets": [],
        "ticket_comments": [],
        "knowledge_base": [],
        "products": [],
        "assets": [],
        "orders": [],
        "issues": [],
        "chats": [],
        "best_practices": [],
    }
    duplicate_count = 0
    for candidate in candidates:
        source_type = str(candidate.get("source_type") or "unknown")
        item = {
            "label": _candidate_label(candidate),
            "source_type": source_type,
            "source_id": candidate.get("source_id"),
            "title": candidate.get("title") or candidate.get("subject"),
            "url": candidate.get("url"),
            "score": candidate.get("score"),
            "summary": _truncate(
                candidate.get("excerpt") or candidate.get("summary"),
                _EVIDENCE_SUMMARY_LENGTH,
            ),
            "duplicates": candidate.get("duplicates") or [],
            "duplicate_count": int(candidate.get("duplicate_count") or 0),
        }
        duplicate_count += item["duplicate_count"]
        evidence.setdefault(source_type, []).append(item)
    counts = {source_type: len(items) for source_type, items in evidence.items()}
    counts["duplicates_grouped"] = duplicate_count
    return evidence, counts


def _extract_module_text(
    module_response: Mapping[str, Any],
) -> tuple[str | None, str | None]:
    payload = module_response.get("response")
    if isinstance(payload, Mapping):
        return (
            payload.get("response") or payload.get("message"),
            payload.get("model") or module_response.get("model"),
        )
    if isinstance(payload, str):
        return payload.strip(), module_response.get("model")
    return module_response.get("message"), module_response.get("model")


async def _invoke_agent_llm(
    stage_name: str,
    prompt: str,
    *,
    on_delta: Callable[[str], Awaitable[None]] | None = None,
    usage_feature: str | None = None,
) -> dict[str, Any]:
    """Invoke the configured LLM module for one internal agent stage."""

    stage_prompt = (
        agent_instructions() + f"MyPortal internal stage: {stage_name}\n\n{prompt}"
    )
    try:
        module_response = await modules_service.trigger_module(
            "ollama",
            {
                "prompt": stage_prompt,
                "messages": [
                    {
                        "role": "system",
                        "content": (
                            agent_instructions()
                            + "You are running a MyPortal multi-stage RAG "
                            f"pipeline step named {stage_name}."
                        ),
                    },
                    {"role": "user", "content": stage_prompt},
                ],
                "stage": stage_name,
                "on_delta": on_delta,
                "usage_feature": usage_feature,
            },
            background=False,
        )
    except ValueError as exc:
        return {
            "status": "error",
            "message": str(exc),
            "text": None,
            "model": None,
            "event_id": None,
        }
    except Exception as exc:  # pragma: no cover - network or module failure
        log_error("Agent LLM stage failed", stage=stage_name, error=str(exc))
        return {
            "status": "error",
            "message": "Failed to contact Ollama module",
            "text": None,
            "model": None,
            "event_id": None,
        }

    text, model_name = _extract_module_text(module_response)
    response_payload = module_response.get("response")
    usage = (
        response_payload.get("usage") if isinstance(response_payload, Mapping) else None
    )
    event_candidate = module_response.get("event_id")
    return {
        "status": str(module_response.get("status") or "unknown"),
        "message": module_response.get("message"),
        "text": text,
        "model": model_name,
        "event_id": event_candidate if isinstance(event_candidate, int) else None,
        "usage": dict(usage) if isinstance(usage, Mapping) else {},
    }


def _max_agent_model_calls() -> int:
    """Return the hard per-query generation-call budget (one or two)."""

    raw_value = os.getenv("AI_AGENT_MAX_MODEL_CALLS", "1").strip()
    try:
        return max(1, min(2, int(raw_value)))
    except ValueError:
        return 1


def _build_conversation_context(
    prior_turns: Sequence[Mapping[str, Any]] | None,
) -> str | None:
    """Summarise earlier user/agent messages so the model can disambiguate a
    terse follow-up reply against the original question."""

    if not prior_turns:
        return None
    lines: list[str] = []
    used = 0
    # Newest first, so a long conversation loses its oldest turns.
    for turn in reversed(prior_turns):
        role = str(turn.get("role") or "")
        content = str(turn.get("content") or "").strip()
        if not content:
            continue
        speaker = "User" if role == "user" else get_agent_name()
        if role != "user":
            content = personalise_agent_text(content)
        line = f"{speaker}: {_truncate(content, _CONVERSATION_TURN_CHARS)}"
        if lines and used + len(line) > _CONVERSATION_CONTEXT_CHARS:
            break
        lines.append(line)
        used += len(line)
    if not lines:
        return None
    return "\n".join(reversed(lines))


_FOLLOW_UP_MAX_CHARS = 600


async def standalone_question(
    query: str, prior_turns: Sequence[Mapping[str, Any]] | None
) -> str:
    """Return ``query`` as a question that can be searched without the chat.

    "And on Windows?" matches nothing useful on its own, while joining every
    earlier message buries the new question. The fast model rewrites it; when
    that is unavailable or unusable, the previous question is put in front.
    """

    turns = list(prior_turns or [])
    asked = [
        text
        for turn in turns
        if turn.get("role") == "user" and (text := str(turn.get("content") or "").strip())
    ]
    if not asked:
        return query
    fallback = f"{asked[-1]} {query}"
    payload = turns[-1].get("payload")
    if isinstance(payload, Mapping) and payload.get("needs_clarification"):
        # The reply only fills in the question the user already asked.
        return fallback
    prompt = build_prompt(
        "Rewrite the user's latest message as one complete question that makes sense "
        "without the earlier conversation. Keep every name, number and product exactly "
        "as written, and add only details the conversation already contains. If it is "
        "already complete or changes the subject, return it unchanged. Do not answer it.",
        [
            UntrustedRecord(
                "conversation", "earlier messages", _build_conversation_context(turns) or "",
                "Use only to work out what the latest message refers to",
            ),
            UntrustedRecord("latest", "latest message", query, "The message to rewrite"),
        ],
        task="Return only the rewritten question.",
    )
    result = await _invoke_agent_llm("follow_up", prompt, usage_feature="agent_follow_up")
    rewritten = " ".join(str(result.get("text") or "").split()).strip("\"'")
    if not rewritten or len(rewritten) > max(_FOLLOW_UP_MAX_CHARS, len(query) * 2):
        return fallback
    # A wrong ticket number would fetch someone's unrelated ticket.
    wanted = set(_extract_explicit_ticket_ids(query))
    known = wanted.union(*(_extract_explicit_ticket_ids(str(t.get("content") or "")) for t in turns))
    if not wanted <= (found := set(_extract_explicit_ticket_ids(rewritten))) or not found <= known:
        return fallback
    return rewritten


def _prior_turn_already_clarified(
    prior_turns: Sequence[Mapping[str, Any]] | None,
) -> bool:
    """True when an earlier agent turn in this conversation already asked a
    clarifying question, so a second clarification is not requested."""

    for turn in prior_turns or []:
        if str(turn.get("role") or "") != "agent":
            continue
        payload = turn.get("payload") or {}
        if isinstance(payload, Mapping) and payload.get("needs_clarification"):
            return True
    return False


def _build_clarification_prompt(
    query_text: str,
    intent_sources: set[str] | list[str],
    conversation_context: str | None,
) -> str:
    """Prompt the model for one focused clarifying question as strict JSON."""

    parts = [
        agent_instructions() + "Retrieval found no authorised evidence "
        "relevant enough to answer the user's question confidently.",
        f"User question: {query_text}",
    ]
    if conversation_context:
        parts.append(f"Earlier messages in this search:\n{conversation_context}")
    if intent_sources:
        parts.append(
            "Source types the question appears to target: "
            + ", ".join(sorted(intent_sources))
        )
    parts.append(
        "Ask exactly ONE short, specific clarifying question that would let you "
        "retrieve a grounded answer. Do not answer the question and do not mention "
        "internal systems. Respond with ONLY a JSON object (no markdown, no code "
        'fences) of the form {"question": "...", "options": ["...", "..."]} where '
        "options are 2 to 4 short suggested replies (use an empty list if none apply)."
    )
    return _truncate_prompt_sections(parts, limit=4000)


def _parse_clarification(text: str) -> tuple[str | None, list[str]]:
    """Parse the strict-JSON clarification payload, degrading gracefully."""

    raw = (text or "").strip()
    if not raw:
        return None, []
    candidate = raw
    if "```" in candidate:
        match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", candidate, re.DOTALL)
        if match:
            candidate = match.group(1)
    else:
        brace_start = candidate.find("{")
        brace_end = candidate.rfind("}")
        if brace_start != -1 and brace_end > brace_start:
            candidate = candidate[brace_start : brace_end + 1]
    try:
        parsed = json.loads(candidate)
    except (json.JSONDecodeError, ValueError):
        return raw, []
    if not isinstance(parsed, dict):
        return None, []
    question = str(parsed.get("question") or "").strip()
    options_raw = parsed.get("options") or []
    options: list[str] = []
    if isinstance(options_raw, list):
        for option in options_raw:
            option_text = str(option or "").strip()
            if option_text and option_text not in options:
                options.append(option_text)
    if not question:
        return None, []
    return question, options[:4]


def _build_query_understanding_prompt(
    query_text: str, allowed_sources: set[str]
) -> str:
    return _truncate_prompt_sections(
        [
            "You are classifying a MyPortal user query for staged RAG retrieval.",
            "Return JSON only.",
            f"User query: {query_text}",
            "Return keys: intent, entities, preferred_sources, blocked_sources.",
            "Allowed source types: "
            + ", ".join(sorted(allowed_sources | {"products", "orders", "assets"})),
        ],
        limit=12000,
    )


def _build_evidence_review_prompt(
    query_text: str, candidates: Sequence[Mapping[str, Any]]
) -> str:
    compact_candidates = [
        {
            "source": _candidate_label(candidate),
            "source_type": candidate.get("source_type"),
            "title": candidate.get("title") or candidate.get("subject"),
            "excerpt": _truncate(
                candidate.get("excerpt") or candidate.get("summary"),
                _LLM_SNIPPET_LENGTH,
            ),
            "score": candidate.get("score"),
            "duplicate_count": candidate.get("duplicate_count", 0),
        }
        for candidate in candidates[:60]
    ]
    return _truncate_prompt_sections(
        [
            "You are reviewing retrieved MyPortal evidence.",
            f"User query:\n{query_text}",
            "Candidate evidence:",
            json.dumps(compact_candidates, ensure_ascii=False, default=str),
            "Classify each item as direct, supporting, duplicate, or unrelated.",
            "Keep only evidence that directly helps answer the query.",
            "Return JSON only.",
        ],
        limit=32000,
    )


def _build_category_summary_prompt(
    query_text: str, evidence: Mapping[str, Sequence[Mapping[str, Any]]]
) -> str:
    compact = {
        source_type: [
            {
                "label": item.get("label"),
                "title": item.get("title"),
                "summary": item.get("summary"),
                "duplicate_count": item.get("duplicate_count", 0),
            }
            for item in items[:12]
        ]
        for source_type, items in evidence.items()
    }
    return _truncate_prompt_sections(
        [
            "Summarise curated MyPortal evidence by source type.",
            f"User query:\n{query_text}",
            "Curated evidence:",
            json.dumps(compact, ensure_ascii=False, default=str),
            "Return concise category summaries and explicitly note zero-match categories.",
        ],
        limit=32000,
    )


def _candidate_label(candidate: Mapping[str, Any]) -> str:
    source_type = str(candidate.get("source_type") or "source")
    source_id = candidate.get("source_id") or candidate.get("document_id")
    if source_type in {"tickets", "ticket"}:
        return f"[Ticket:#{source_id}]"
    if source_type == "knowledge_base":
        return f"[KB:{source_id}]"
    if source_type in {"products", "product"}:
        return f"[Product:{source_id}]"
    if source_type in {"chats", "chat"}:
        return f"[Chat:#{source_id}]"
    if source_type == "live_data":
        return f"[Live:{source_id}]"
    return f"[RAG:{source_type}:{source_id}]"


def _build_llm_context(
    query_text: str,
    rag_evidence: Sequence[Mapping[str, Any]],
    *,
    mode: AgentContextMode = AgentContextMode.RAG_ONLY,
    conversation_context: str | None = None,
) -> str:
    trusted = (
        agent_instructions()
        + "Answer using only supplied evidence. If it does not directly answer the query, say no relevant information was found. "
        "Never reference data outside the supplied records. Use Markdown and cite only the exact record IDs supplied in the evidence. "
        f"Context mode: {mode.value}."
    )
    records = [
        UntrustedRecord(
            "user-query",
            "authenticated portal user",
            query_text,
            "Use only as the question to answer",
        )
    ]
    if conversation_context:
        records.append(
            UntrustedRecord(
                "conversation-history",
                "authenticated portal user (earlier messages in this search)",
                conversation_context,
                "Use only to disambiguate the current question; never as evidence to cite",
            )
        )
    if not rag_evidence:
        return _truncate_prompt_sections(
            [build_prompt(trusted, records, task="No relevant RAG evidence was found.")]
        )

    for candidate in rag_evidence[:_LLM_RAG_CANDIDATE_LIMIT]:
        label = _candidate_label(candidate)
        title = candidate.get("title") or candidate.get("subject") or label
        excerpt = (
            _truncate(
                candidate.get("excerpt") or candidate.get("summary"),
                _TICKET_EVIDENCE_CHARS + 500
                if candidate.get("full_excerpt")
                else _LLM_SNIPPET_LENGTH,
            )
            or "No excerpt available"
        )
        score = candidate.get("score")
        duplicate_count = int(candidate.get("duplicate_count") or 0)
        duplicate_text = ""
        if duplicate_count:
            duplicate_labels = [
                _candidate_label(duplicate)
                for duplicate in (candidate.get("duplicates") or [])[:5]
                if isinstance(duplicate, Mapping)
            ]
            duplicate_text = f"\n  Also found in {duplicate_count} similar results" + (
                f": {', '.join(duplicate_labels)}" if duplicate_labels else ""
            )
        item_text = (
            f"- {label} {title}\n  Relevance: curated\n  Score: {score}\n"
            f"  Excerpt: {excerpt}{duplicate_text}"
        )
        records.append(
            UntrustedRecord(
                label,
                str(candidate.get("source_type") or "retrieved portal record"),
                item_text,
                "Use only as evidence for the user's question; cite with this record ID",
            )
        )
    budget = _rag_context_token_budget()
    evidence_ids = [
        record.record_id
        for record in records
        if record.record_id not in {"user-query", "conversation-history"}
    ]
    # Leave out whole records, weakest evidence first; the best match always stays.
    prompt, kept = fit_prompt(
        trusted,
        records,
        fits=lambda text: _count_tokens(text) <= budget,
        drop_first=list(reversed(evidence_ids[1:])),
    )
    in_context = len(kept) - (len(records) - len(evidence_ids))
    metadata = (
        f"\n\nContext budget metadata: chunks_checked={len(evidence_ids)}; "
        f"chunks_in_context={in_context}; "
        f"token_budget={budget}."
    )
    return _truncate_prompt_sections([prompt + metadata])


def _explicit_ticket_excerpt(
    ticket: Mapping[str, Any], replies: Sequence[Mapping[str, Any]], *, staff: bool
) -> str:
    """Evidence for a ticket the user named: its state, report and latest replies.

    The AI summary is written for technicians and draws on internal notes, so
    only staff get it.
    """

    def _plain(value: Any, limit: int) -> str:
        return (
            _truncate(rag_index_service.normalise_text(str(value or "")), limit) or ""
        )

    parts = [
        f"Status: {ticket.get('status') or 'unknown'}; priority: {ticket.get('priority') or 'normal'}."
    ]
    if staff and ticket.get("ai_summary"):
        parts.append(f"Summary: {_plain(ticket['ai_summary'], 1000)}")
    if ticket.get("description"):
        parts.append(f"Reported: {_plain(ticket['description'], 1500)}")
    used = sum(len(part) for part in parts)
    latest: list[str] = []
    for reply in reversed(replies):
        if len(latest) >= _TICKET_EVIDENCE_REPLIES:
            break
        body = _plain(reply.get("body"), 1000)
        if not body:
            continue
        kind = "Internal note" if reply.get("is_internal") else "Reply"
        line = f"{kind} {_utc_iso(reply.get('created_at')) or ''}: {body}"
        if latest and used + len(line) > _TICKET_EVIDENCE_CHARS:
            break
        latest.append(line)
        used += len(line)
    if latest:
        parts.append("Latest replies, oldest first:")
        parts.extend(reversed(latest))
    return "\n".join(parts)


def _can_access_staff(
    memberships: Sequence[Mapping[str, Any]], *, is_super_admin: bool
) -> bool:
    if is_super_admin:
        return True
    for membership in memberships:
        try:
            staff_permission = int(membership.get("staff_permission") or 0)
        except (TypeError, ValueError):
            staff_permission = 0
        if staff_permission > 0 or bool(membership.get("can_manage_staff")):
            return True
    return False


async def _search_staff_sources(
    query: str,
    *,
    memberships: Sequence[Mapping[str, Any]],
    is_super_admin: bool,
    limit: int = _LIVE_RESULT_LIMIT,
) -> list[dict[str, Any]]:
    if not _can_access_staff(memberships, is_super_admin=is_super_admin):
        return []

    sources: list[dict[str, Any]] = []
    for membership in memberships:
        try:
            company_id = int(membership.get("company_id"))
        except (TypeError, ValueError):
            continue
        try:
            staff_rows = await staff_repo.list_staff(company_id)
            staff_ids = [
                int(staff_member["id"])
                for staff_member in staff_rows
                if staff_member.get("id") is not None
            ]
            custom_field_values = (
                await staff_custom_fields_repo.get_all_staff_field_values(
                    company_id, staff_ids
                )
            )
        except Exception as exc:  # pragma: no cover - defensive guard
            log_error(
                "Agent staff lookup failed", company_id=company_id, error=str(exc)
            )
            if limit == _INDEX_RESULT_LIMIT:
                # An index job must not mistake unread people for deleted ones.
                raise
            continue
        for staff_member in staff_rows:
            if not _matches_query(
                query,
                staff_member.get("first_name"),
                staff_member.get("last_name"),
                staff_member.get("email"),
                staff_member.get("job_title"),
                staff_member.get("department"),
                staff_member.get("mobile_phone"),
                staff_member.get("org_company"),
                staff_member.get("manager_name"),
                staff_member.get("account_action"),
                staff_member.get("onboarding_status"),
                custom_field_values.get(int(staff_member.get("id") or 0), {}),
            ):
                continue
            full_name = " ".join(
                part
                for part in (
                    staff_member.get("first_name"),
                    staff_member.get("last_name"),
                )
                if str(part or "").strip()
            ).strip()
            staff_id = int(staff_member.get("id") or 0)
            custom_fields = custom_field_values.get(staff_id, {})
            sources.append(
                {
                    "id": staff_member.get("id"),
                    "company_id": staff_member.get("company_id"),
                    "name": full_name
                    or staff_member.get("email")
                    or f"Staff #{staff_member.get('id')}",
                    "email": staff_member.get("email"),
                    "job_title": staff_member.get("job_title"),
                    "department": staff_member.get("department"),
                    "mobile_phone": staff_member.get("mobile_phone"),
                    "org_company": staff_member.get("org_company"),
                    "manager_name": staff_member.get("manager_name"),
                    "account_action": staff_member.get("account_action"),
                    "custom_fields": dict(custom_fields),
                    "enabled": bool(staff_member.get("enabled")),
                    "is_ex_staff": bool(staff_member.get("is_ex_staff")),
                    "onboarding_status": staff_member.get("onboarding_status"),
                    "updated_at": staff_member.get("updated_at"),
                }
            )
            if len(sources) >= limit:
                return sources
    return sources


def _search_company_sources(
    query: str,
    memberships: Sequence[Mapping[str, Any]],
    *,
    limit: int = _LIVE_RESULT_LIMIT,
) -> list[dict[str, Any]]:
    needle = query.casefold()
    matches: list[dict[str, Any]] = []
    for membership in memberships:
        try:
            company_id = int(membership.get("company_id") or membership.get("id"))
        except (TypeError, ValueError):
            continue
        name = str(
            membership.get("company_name") or membership.get("name") or ""
        ).strip()
        syncro_id = str(membership.get("syncro_company_id") or "").strip()
        searchable = " ".join(
            part for part in (name, syncro_id, str(company_id)) if part
        ).casefold()
        if needle not in searchable:
            continue
        matches.append(
            {
                "id": company_id,
                "name": name or f"Company #{company_id}",
                "syncro_company_id": syncro_id or None,
            }
        )
        if len(matches) >= limit:
            break
    return matches


async def _search_issue_sources(
    query: str,
    *,
    memberships: Sequence[Mapping[str, Any]],
    company_ids: Sequence[int],
    is_super_admin: bool,
    limit: int = _LIVE_RESULT_LIMIT,
) -> list[dict[str, Any]]:
    if not _has_membership_flag(
        memberships, "can_manage_issues", is_super_admin=is_super_admin
    ):
        return []
    overviews = await issues_service.build_issue_overview(
        search=query.strip().lower(),
        company_ids=company_ids or None,
    )
    sources: list[dict[str, Any]] = []
    for overview in overviews[:limit]:
        assignments = [
            {
                "company_id": assignment.company_id,
                "company_name": assignment.company_name,
                "status": assignment.status,
                "status_label": assignment.status_label,
            }
            for assignment in overview.assignments[:3]
        ]
        sources.append(
            {
                "id": overview.issue_id,
                "name": overview.name,
                "slug": overview.slug,
                "description": _truncate(overview.description),
                "updated_at": overview.updated_at_iso,
                "assignments": assignments,
                "allowed_company_ids": [
                    assignment["company_id"]
                    for assignment in assignments
                    if assignment.get("company_id") is not None
                ],
            }
        )
    return sources


def _matches_query(query: str, *values: Any) -> bool:
    needle = query.casefold()
    return needle in " ".join(str(value or "") for value in values).casefold()


async def _search_service_status_sources(
    query: str,
    *,
    company_ids: Sequence[int],
    is_super_admin: bool,
    limit: int = _LIVE_RESULT_LIMIT,
) -> list[dict[str, Any]]:
    if not is_super_admin and not company_ids:
        return []
    rows = await db.fetch_all(
        """
        SELECT
            s.id,
            s.name,
            s.description,
            s.status,
            s.status_message,
            s.updated_at,
            sc.company_id
        FROM service_status_services s
        LEFT JOIN service_status_service_companies sc ON sc.service_id = s.id
        WHERE s.is_active = 1
          AND (s.name LIKE ? OR s.description LIKE ? OR s.status LIKE ? OR s.status_message LIKE ?)
        ORDER BY s.display_order ASC, s.name ASC
        """,
        (
            f"%{query}%",
            f"%{query}%",
            f"%{query}%",
            f"%{query}%",
        ),
    )

    allowed_company_ids = set(company_ids)
    services: dict[int, dict[str, Any]] = {}
    service_company_ids: dict[int, set[int]] = {}
    for row in rows or []:
        service_id = row.get("id")
        if service_id is None:
            continue
        services.setdefault(service_id, row)
        company_id = row.get("company_id")
        if company_id is not None:
            service_company_ids.setdefault(service_id, set()).add(company_id)

    sources: list[dict[str, Any]] = []
    for service_id, row in services.items():
        restricted_company_ids = service_company_ids.get(service_id, set())
        is_restricted = bool(restricted_company_ids)
        is_allowed = bool(restricted_company_ids & allowed_company_ids)
        if not is_super_admin and is_restricted and not is_allowed:
            continue
        sources.append(
            {
                "id": row.get("id"),
                "name": row.get("name") or f"Service #{row.get('id')}",
                "description": _truncate(row.get("description")),
                "status": row.get("status"),
                "status_message": _truncate(row.get("status_message")),
                "allowed_company_ids": sorted(restricted_company_ids),
            }
        )
        if len(sources) >= limit:
            break
    return sources


async def _search_backup_job_sources(
    query: str,
    *,
    company_ids: Sequence[int],
    is_super_admin: bool,
    limit: int = _LIVE_RESULT_LIMIT,
) -> list[dict[str, Any]]:
    sources: list[dict[str, Any]] = []
    scoped_ids: Sequence[int | None]
    if company_ids:
        scoped_ids = company_ids
    elif is_super_admin:
        scoped_ids = [None]
    else:
        return []
    for company_id in scoped_ids:
        jobs = await backup_jobs_service.list_jobs_with_latest(
            company_id=company_id, include_inactive=is_super_admin
        )
        for job in jobs:
            if not _matches_query(
                query,
                job.get("name"),
                job.get("description"),
                job.get("latest_status"),
                job.get("today_status"),
            ):
                continue
            sources.append(
                {
                    "id": job.get("id"),
                    "company_id": job.get("company_id"),
                    "name": job.get("name") or f"Backup job #{job.get('id')}",
                    "description": _truncate(job.get("description")),
                    "latest_status": job.get("latest_status"),
                    "today_status": job.get("today_status"),
                }
            )
            if len(sources) >= limit:
                return sources
    return sources


def _search_company_report_sources(
    query: str, *, limit: int = _LIVE_RESULT_LIMIT
) -> list[dict[str, Any]]:
    sources: list[dict[str, Any]] = []
    for section in reports_service.REPORT_SECTIONS:
        if not _matches_query(query, section.key, section.label, section.description):
            continue
        sources.append(
            {
                "key": section.key,
                "title": section.label,
                "description": _truncate(section.description),
                "source_type": "company_report_section",
            }
        )
        if len(sources) >= limit:
            break
    return sources


async def _search_reporting_query_sources(
    query: str,
    *,
    user: Mapping[str, Any],
    is_super_admin: bool,
    limit: int = _LIVE_RESULT_LIMIT,
) -> list[dict[str, Any]]:
    user_id = _coerce_user_id(user)
    if not is_super_admin and user_id <= 0:
        return []
    queries = await reporting_repo.list_queries_for_user(
        user_id, include_all=is_super_admin
    )
    sources: list[dict[str, Any]] = []
    for report in queries:
        if not _matches_query(
            query, report.get("name"), report.get("slug"), report.get("description")
        ):
            continue
        sources.append(
            {
                "key": str(report.get("slug") or report.get("id")),
                "title": report.get("name") or f"Report #{report.get('id')}",
                "description": _truncate(report.get("description")),
                "source_type": "reporting_query",
                "allowed_user_ids": [user_id] if not is_super_admin else [],
            }
        )
        if len(sources) >= limit:
            break
    return sources


async def _search_mailbox_sources(
    query: str,
    *,
    memberships: Sequence[Mapping[str, Any]],
    company_ids: Sequence[int],
    is_super_admin: bool,
    limit: int = _LIVE_RESULT_LIMIT,
) -> list[dict[str, Any]]:
    can_user = _has_membership_flag(
        memberships, "can_view_m365_user_mailboxes", is_super_admin=is_super_admin
    )
    can_shared = _has_membership_flag(
        memberships, "can_view_m365_shared_mailboxes", is_super_admin=is_super_admin
    )
    if (not can_user and not can_shared) or not company_ids:
        return []
    include_user_mailboxes = 1 if can_user else 0
    include_shared_mailboxes = 1 if can_shared else 0
    rows = await db.fetch_all(
        """
        SELECT company_id, user_principal_name, display_name, mailbox_type, storage_used_bytes
        FROM m365_mailboxes
        WHERE ((? = 1 AND mailbox_type = ?) OR (? = 1 AND mailbox_type = ?))
          AND (user_principal_name LIKE ? OR display_name LIKE ? OR mailbox_type LIKE ?)
        ORDER BY display_name ASC
        """,
        (
            include_user_mailboxes,
            "UserMailbox",
            include_shared_mailboxes,
            "SharedMailbox",
            f"%{query}%",
            f"%{query}%",
            f"%{query}%",
        ),
    )
    allowed_company_ids = set(company_ids)
    return [
        {
            "company_id": row.get("company_id"),
            "user_principal_name": row.get("user_principal_name"),
            "display_name": row.get("display_name") or row.get("user_principal_name"),
            "mailbox_type": row.get("mailbox_type"),
            "storage_used_bytes": row.get("storage_used_bytes"),
        }
        for row in rows or []
        if row.get("user_principal_name")
        and row.get("company_id") in allowed_company_ids
    ][:limit]


async def _search_best_practice_sources(
    query: str,
    *,
    memberships: Sequence[Mapping[str, Any]],
    company_ids: Sequence[int],
    is_super_admin: bool,
    limit: int = _LIVE_RESULT_LIMIT,
) -> list[dict[str, Any]]:
    if (
        not _has_membership_flag(
            memberships, "can_view_m365_best_practices", is_super_admin=is_super_admin
        )
        or not company_ids
    ):
        return []
    sources: list[dict[str, Any]] = []
    for company_id in company_ids:
        results = await m365_bp_repo.list_results(company_id)
        for result in results:
            if not _matches_query(
                query,
                result.get("check_id"),
                result.get("check_name"),
                result.get("status"),
                result.get("details"),
            ):
                continue
            sources.append(
                {
                    # Every company has a result for the same check.
                    "id": f"{company_id}:{result.get('check_id')}",
                    "company_id": company_id,
                    "check_id": result.get("check_id"),
                    "check_name": result.get("check_name") or result.get("check_id"),
                    "status": result.get("status"),
                    "details": _truncate(result.get("details")),
                }
            )
            if len(sources) >= limit:
                return sources
    return sources


async def _search_chat_sources(
    query: str,
    *,
    user: Mapping[str, Any],
    is_super_admin: bool,
    can_access_chat: bool,
    limit: int = _LIVE_RESULT_LIMIT,
) -> list[dict[str, Any]]:
    if not can_access_chat:
        return []
    user_id = _coerce_user_id(user)
    if not is_super_admin and user_id <= 0:
        return []
    like = f"%{query}%"
    rows = await db.fetch_all(
        """
        SELECT r.id, r.subject, r.status, r.company_id, r.updated_at, r.linked_ticket_id,
               r.created_by_user_id,
               MAX(m.sent_at) AS last_message_at,
               SUBSTR(MAX(m.body), 1, 320) AS matching_message
        FROM chat_rooms r
        LEFT JOIN chat_messages m ON m.room_id = r.id AND m.redacted_at IS NULL
        WHERE (? = 1
               OR EXISTS (
                   SELECT 1 FROM user_companies uc
                   WHERE uc.company_id = r.company_id AND uc.user_id = ?
               )
               OR EXISTS (
                   SELECT 1 FROM chat_room_participants cp
                   WHERE cp.room_id = r.id AND cp.user_id = ?
               ))
          AND (r.subject LIKE ? OR r.room_alias LIKE ? OR m.body LIKE ?)
        GROUP BY r.id, r.subject, r.status, r.company_id, r.updated_at, r.linked_ticket_id,
                 r.created_by_user_id
        ORDER BY COALESCE(MAX(m.sent_at), r.updated_at) DESC
        LIMIT ?
        """,
        (
            1 if is_super_admin else 0,
            user_id,
            user_id,
            like,
            like,
            like,
            limit,
        ),
    )
    return [dict(row) for row in rows or []]


async def _search_order_sources(
    query: str,
    *,
    user: Mapping[str, Any],
    is_super_admin: bool,
    limit: int = _LIVE_RESULT_LIMIT,
) -> list[dict[str, Any]]:
    user_id = _coerce_user_id(user)
    if not is_super_admin and user_id <= 0:
        return []
    like = f"%{query}%"
    rows = await db.fetch_all(
        """
        SELECT o.order_number, o.company_id, MAX(o.order_date) AS order_date,
               MAX(o.status) AS status, MAX(o.shipping_status) AS shipping_status,
               MAX(o.po_number) AS po_number, MAX(o.consignment_id) AS consignment_id,
               MAX(o.notes) AS notes, COUNT(*) AS item_count
        FROM shop_orders o
        LEFT JOIN shop_products p ON p.id = o.product_id
        WHERE (? = 1
               OR EXISTS (
                   SELECT 1 FROM user_companies uc
                   WHERE uc.company_id = o.company_id AND uc.user_id = ?
               ))
          AND (o.order_number LIKE ? OR o.po_number LIKE ? OR o.notes LIKE ? OR p.name LIKE ?)
        GROUP BY o.order_number, o.company_id
        ORDER BY MAX(o.order_date) DESC
        LIMIT ?
        """,
        (
            1 if is_super_admin else 0,
            user_id,
            like,
            like,
            like,
            like,
            limit,
        ),
    )
    return [dict(row) for row in rows or []]


async def _search_asset_sources(
    query: str,
    *,
    user: Mapping[str, Any],
    is_super_admin: bool,
    limit: int = _LIVE_RESULT_LIMIT,
) -> list[dict[str, Any]]:
    user_id = _coerce_user_id(user)
    if not is_super_admin and user_id <= 0:
        return []
    like = f"%{query}%"
    rows = await db.fetch_all(
        """
        SELECT a.id, a.company_id, a.name, a.type, a.serial_number, a.status, a.provenance,
               a.os_name, a.last_user, a.warranty_status, a.last_sync,
               a.owner, a.support_contact, a.criticality, a.location,
               a.operational_notes, a.review_status,
               (SELECT GROUP_CONCAT(CONCAT_WS(': ', d.display_name, d.name,
                                               v.value_text, v.value_date,
                                               v.value_boolean) SEPARATOR '; ')
                  FROM asset_custom_field_values v
                  JOIN asset_custom_field_definitions d ON d.id = v.field_definition_id
                 WHERE v.asset_id = a.id) AS custom_fields
        FROM assets a
        WHERE (? = 1
               OR EXISTS (
                   SELECT 1 FROM user_companies uc
                   WHERE uc.company_id = a.company_id AND uc.user_id = ?
               ))
          AND (a.name LIKE ? OR a.type LIKE ? OR a.serial_number LIKE ? OR a.status LIKE ?
               OR a.os_name LIKE ? OR a.last_user LIKE ? OR a.syncro_asset_id LIKE ? OR a.tactical_asset_id LIKE ?
               OR a.owner LIKE ? OR a.support_contact LIKE ? OR a.location LIKE ?
               OR a.operational_notes LIKE ? OR EXISTS (
                   SELECT 1 FROM asset_custom_field_values v
                   JOIN asset_custom_field_definitions d ON d.id = v.field_definition_id
                   WHERE v.asset_id = a.id AND (d.name LIKE ? OR d.display_name LIKE ?
                       OR v.value_text LIKE ? OR CAST(v.value_date AS CHAR) LIKE ?)))
        ORDER BY COALESCE(a.last_sync, a.name) DESC, a.id DESC
        LIMIT ?
        """,
        (
            1 if is_super_admin else 0,
            user_id,
            like,
            like,
            like,
            like,
            like,
            like,
            like,
            like,
            like,
            like,
            like,
            like,
            like,
            like,
            like,
            like,
            limit,
        ),
    )
    return [dict(row) for row in rows or []]


async def _search_feature_pack_sources(
    query: str,
    *,
    user: Mapping[str, Any],
    active_company_id: int | None,
    memberships: Sequence[Mapping[str, Any]],
    company_ids: Sequence[int],
    is_super_admin: bool,
    limit: int = _LIVE_RESULT_LIMIT,
) -> dict[str, list[dict[str, Any]]]:
    """Ask loaded feature packs for permission-aware agent search results.

    Feature packs can opt in by exposing either ``AGENT_SEARCH_PROVIDER`` or
    ``get_agent_search_provider()`` from their package module.  Providers are
    called with keyword-only context and are expected to enforce any
    feature-specific permissions before returning records.  The agent caps each
    pack's returned records defensively so a single pack cannot dominate the
    prompt.
    """

    try:
        registry = get_registry()
    except Exception as exc:  # pragma: no cover - startup/test fallback
        log_error("Agent feature pack registry unavailable", error=str(exc))
        return {}

    sources: dict[str, list[dict[str, Any]]] = {}
    for state in getattr(registry, "_states", {}).values():
        pack = getattr(state, "pack", None)
        slug = getattr(pack, "slug", "")
        if not slug:
            continue
        try:
            module = importlib.import_module(module_name_for_slug(slug))
            provider = getattr(module, "AGENT_SEARCH_PROVIDER", None)
            if provider is None:
                provider_factory = getattr(module, "get_agent_search_provider", None)
                if callable(provider_factory):
                    provider = provider_factory()
            if not callable(provider):
                continue
            result = provider(
                query=query,
                user=user,
                active_company_id=active_company_id,
                memberships=memberships,
                company_ids=company_ids,
                is_super_admin=is_super_admin,
                limit=limit,
            )
            if hasattr(result, "__await__"):
                result = await result
        except Exception as exc:  # pragma: no cover - defensive guard
            log_error(
                "Agent feature pack lookup failed", feature_pack=slug, error=str(exc)
            )
            continue
        if not result:
            continue
        if isinstance(result, list):
            raw_items = result
        elif isinstance(result, Mapping):
            raw_items = result.get("results", [])
        else:
            log_warning(
                "Agent feature pack returned malformed results",
                feature_pack=slug,
                reason="result must be a list or mapping",
            )
            continue
        if not isinstance(raw_items, (list, tuple)):
            log_warning(
                "Agent feature pack returned malformed results",
                feature_pack=slug,
                reason="results must be a list",
            )
            continue
        items = list(raw_items)
        normalised: list[dict[str, Any]] = []
        for result_index, item in enumerate(items[:limit]):
            if not isinstance(item, Mapping):
                log_warning(
                    "Agent feature pack result skipped",
                    feature_pack=slug,
                    result_index=result_index,
                    reason="record must be a mapping",
                )
                continue
            identity = rag_index_service.source_identity(f"feature:{slug}", item)
            if identity is None:
                log_warning(
                    "Agent feature pack result skipped",
                    feature_pack=slug,
                    result_index=result_index,
                    reason="stable source identifier is required",
                )
                continue
            title = str(
                item.get("title") or item.get("name") or item.get("label") or ""
            ).strip()
            if not title:
                log_warning(
                    "Agent feature pack result skipped",
                    feature_pack=slug,
                    result_index=result_index,
                    source_id=identity[1],
                    reason="title is required",
                )
                continue
            metadata = (
                item.get("metadata")
                if isinstance(item.get("metadata"), Mapping)
                else {}
            )
            normalised.append(
                {
                    "id": identity[1],
                    "title": title,
                    "summary": _truncate(
                        item.get("summary")
                        or item.get("description")
                        or item.get("excerpt")
                    ),
                    "url": item.get("url"),
                    "source_type": item.get("source_type") or slug,
                    "metadata": dict(metadata),
                    "company_id": item.get("company_id"),
                    "permission_scope": item.get("permission_scope"),
                }
            )
        if normalised:
            sources[slug] = normalised
    return sources


async def _collect_portal_sources(
    query_text: str,
    user: Mapping[str, Any],
    *,
    active_company_id: int | None,
    resolved_memberships: Sequence[Mapping[str, Any]],
    accessible_company_ids: Sequence[int],
    requested_source_filters: set[str],
    is_super_admin: bool,
    limit: int = _LIVE_RESULT_LIMIT,
    for_index: bool = False,
) -> dict[str, Any]:
    """Read matching records from every portal module the user may open.

    An index job (``for_index``) reads all records with an empty query. It
    leaves out tickets and articles, which the durable outbox indexes one by
    one with their full conversation.
    """

    unread: set[str] = set()
    kb_context = (
        {} if for_index else await knowledge_base_service.build_access_context(user)
    )
    if not for_index and _is_source_enabled(requested_source_filters, "knowledge_base"):
        try:
            kb_search = await knowledge_base_service.search_articles(
                query_text,
                kb_context,
                limit=limit,
                use_ollama=False,
                include_access_metadata=True,
            )
            kb_results = list(kb_search.get("results") or [])
        except Exception as exc:  # pragma: no cover - defensive guard
            log_error("Agent knowledge base search failed", error=str(exc))
            kb_results = []
    else:
        kb_results = []

    knowledge_base_sources: list[dict[str, Any]] = []
    for article in kb_results[:limit]:
        slug = str(article.get("slug") or "").strip()
        if not slug:
            continue
        knowledge_base_sources.append(
            {
                "slug": slug,
                "title": article.get("title") or slug.replace("-", " ").title(),
                "summary": _truncate(article.get("summary")),
                "excerpt": _truncate(article.get("excerpt")),
                "content": article.get("content") or "",
                "sections": article.get("sections") or [],
                "ai_tags": article.get("ai_tags") or [],
                "manual_ai_tags": article.get("manual_ai_tags") or [],
                "updated_at": article.get("updated_at_iso"),
                "url": f"/knowledge-base/articles/{slug}",
                "article_permission_scope": article.get("article_permission_scope"),
                "allowed_user_ids": article.get("allowed_user_ids", []),
                "allowed_company_ids": article.get("allowed_company_ids", []),
                "company_admin_ids": article.get("company_admin_ids", []),
                "asset_ids": article.get("asset_ids", []),
                "assets": article.get("assets", []),
            }
        )

    user_id_value = user.get("id")
    ticket_sources: list[dict[str, Any]] = []
    internal_note_sources: list[dict[str, Any]] = []
    try:
        user_id = int(user_id_value)
    except (TypeError, ValueError):
        user_id = 0
    if (
        not for_index
        and user_id > 0
        and _is_source_enabled(requested_source_filters, "tickets")
    ):
        try:
            tickets = await tickets_repo.list_tickets_for_user(
                user_id,
                company_ids=accessible_company_ids,
                search=query_text,
                limit=limit,
            )
        except Exception as exc:  # pragma: no cover - defensive guard
            log_error("Agent ticket lookup failed", error=str(exc))
            tickets = []
        for ticket in tickets[:limit]:
            subject = ticket.get("subject")
            if not isinstance(subject, str) or not subject.strip():
                subject = f"Ticket #{ticket.get('id')}"
            status = ticket.get("status") or "unknown"
            priority = ticket.get("priority") or "normal"
            try:
                replies = ai_consent.exclude_automation_replies(
                    await tickets_repo.list_replies(
                        int(ticket.get("id")), include_internal=False
                    )
                )
                attachments = await ticket_attachments_repo.list_attachments(
                    int(ticket.get("id")), access_levels=("open", "closed")
                )
                linked_assets = await tickets_repo.list_ticket_assets(
                    int(ticket.get("id"))
                )
                if is_super_admin:
                    all_replies = ai_consent.exclude_automation_replies(
                        await tickets_repo.list_replies(
                            int(ticket.get("id")), include_internal=True
                        )
                    )
                    for reply in all_replies:
                        if not reply.get("is_internal"):
                            continue
                        internal_note_sources.append(
                            {
                                "id": f"{ticket.get('id')}:{reply.get('id')}",
                                "title": f"Internal note for {subject.strip()}",
                                "replies": [reply],
                                "internal_only": True,
                                "ticket_id": ticket.get("id"),
                                "company_id": ticket.get("company_id"),
                                "requester_id": ticket.get("requester_id"),
                            }
                        )
            except Exception as exc:  # pragma: no cover - defensive source loading
                log_error(
                    "Agent ticket RAG enrichment failed",
                    ticket_id=ticket.get("id"),
                    error=str(exc),
                )
                replies, attachments, linked_assets = [], [], []
            ticket_sources.append(
                {
                    "id": ticket.get("id"),
                    "subject": subject.strip(),
                    "status": str(status).strip() or "unknown",
                    "priority": str(priority).strip() or "normal",
                    "updated_at": _utc_iso(ticket.get("updated_at")),
                    "summary": ticket.get("ai_summary") if is_super_admin else None,
                    "description": ticket.get("description") or "",
                    "category": ticket.get("category") or ticket.get("category_name"),
                    "module_slug": ticket.get("module_slug"),
                    "ai_tags": ticket.get("ai_tags") or [],
                    "manual_tags": ticket.get("manual_tags")
                    or ticket.get("tags")
                    or [],
                    "error_codes": ticket.get("error_codes") or [],
                    "replies": replies,
                    "attachments": attachments,
                    "linked_assets": linked_assets,
                    "company_id": ticket.get("company_id"),
                    "requester_id": ticket.get("requester_id"),
                }
            )

    product_sources: list[dict[str, Any]] = []
    package_sources: list[dict[str, Any]] = []
    chat_sources: list[dict[str, Any]] = []
    order_sources: list[dict[str, Any]] = []
    asset_sources: list[dict[str, Any]] = []
    company_sources: list[dict[str, Any]] = (
        _search_company_sources(query_text, resolved_memberships, limit=limit)
        if _is_source_enabled(requested_source_filters, "companies")
        else []
    )
    staff_sources: list[dict[str, Any]] = []
    issue_sources: list[dict[str, Any]] = []
    service_status_sources: list[dict[str, Any]] = []
    backup_job_sources: list[dict[str, Any]] = []
    report_sources: list[dict[str, Any]] = []
    mailbox_sources: list[dict[str, Any]] = []
    best_practice_sources: list[dict[str, Any]] = []
    feature_pack_sources: dict[str, list[dict[str, Any]]] = {}
    include_products = _can_access_shop(
        resolved_memberships, is_super_admin=is_super_admin
    ) and (
        _is_source_enabled(requested_source_filters, "products")
        or _is_source_enabled(requested_source_filters, "packages")
    )
    if include_products:
        company_scope: int | None = None
        if active_company_id:
            try:
                company_scope = int(active_company_id)
            except (TypeError, ValueError):
                company_scope = None
        if company_scope is None and accessible_company_ids:
            company_scope = accessible_company_ids[0]
        if for_index:
            # The index is shared: store who may buy each product instead of
            # one company's catalogue.
            company_scope = None

        filters = shop_repo.ProductFilters(
            include_archived=False,
            company_id=company_scope,
            search_term=query_text,
        )
        try:
            products = await shop_repo.list_products(filters)
            if for_index:
                excluded: dict[int, set[int]] = {}
                for row in await shop_repo.list_product_restrictions():
                    excluded.setdefault(row["product_id"], set()).add(row["company_id"])
        except Exception as exc:  # pragma: no cover - defensive guard
            log_error("Agent product lookup failed", error=str(exc))
            unread.update({"products"})
            products = []
        for product in products[:limit]:
            allowed_company_ids: list[int] = []
            if for_index and (hidden := excluded.get(product.get("id"))):
                allowed_company_ids = [
                    value for value in accessible_company_ids if value not in hidden
                ]
                if not allowed_company_ids:
                    continue
            recommendations: list[str] = []
            for related in product.get("cross_sell_products", [])[:2]:
                name = related.get("name")
                if isinstance(name, str) and name.strip():
                    recommendations.append(name.strip())
            for related in product.get("upsell_products", [])[:2]:
                if len(recommendations) >= 4:
                    break
                name = related.get("name")
                if isinstance(name, str) and name.strip():
                    recommendations.append(name.strip())
            price_value = product.get("price")
            price_display = None
            if isinstance(price_value, Decimal):
                price_display = _format_currency(price_value)
            name_value = product.get("name")
            if not isinstance(name_value, str) or not name_value.strip():
                name_value = f"Product #{product.get('id')}"
            product_sources.append(
                {
                    "id": product.get("id"),
                    "name": name_value.strip(),
                    "sku": product.get("sku"),
                    "vendor_sku": product.get("vendor_sku"),
                    "price": price_display,
                    "description": _truncate(product.get("description")),
                    "company_id": company_scope,
                    "allowed_company_ids": allowed_company_ids,
                    "recommendations": recommendations,
                }
            )

        package_filters = shop_repo.PackageFilters(
            include_archived=False,
            search_term=query_text,
        )
        try:
            packages = await shop_repo.list_packages(package_filters)
        except Exception as exc:  # pragma: no cover - defensive guard
            log_error("Agent package lookup failed", error=str(exc))
            unread.update({"packages"})
            packages = []
        for package in packages[:limit]:
            name_value = package.get("name")
            if not isinstance(name_value, str) or not name_value.strip():
                name_value = f"Package #{package.get('id')}"
            package_sources.append(
                {
                    "id": package.get("id"),
                    "name": name_value.strip(),
                    "sku": package.get("sku"),
                    "description": _truncate(package.get("description")),
                    "product_count": package.get("product_count"),
                }
            )

    can_access_chat = _has_membership_flag(
        resolved_memberships, "can_access_chat", is_super_admin=is_super_admin
    ) and _is_source_enabled(requested_source_filters, "chats")
    try:
        raw_chats = await _search_chat_sources(
            query_text,
            user=user,
            is_super_admin=is_super_admin,
            can_access_chat=can_access_chat,
            limit=limit,
        )
    except Exception as exc:  # pragma: no cover - defensive guard
        log_error("Agent chat lookup failed", error=str(exc))
        unread.update({"chats"})
        raw_chats = []
    for chat in raw_chats[:limit]:
        chat_sources.append(
            {
                "id": chat.get("id"),
                "subject": chat.get("subject") or f"Chat #{chat.get('id')}",
                "status": chat.get("status") or "unknown",
                "company_id": chat.get("company_id"),
                "updated_at": _utc_iso(
                    chat.get("updated_at") or chat.get("last_message_at")
                ),
                "linked_ticket_id": chat.get("linked_ticket_id"),
                "summary": _truncate(chat.get("matching_message")),
            }
        )

    can_access_orders = _has_membership_flag(
        resolved_memberships, "can_access_orders", is_super_admin=is_super_admin
    ) and _is_source_enabled(requested_source_filters, "orders")
    if can_access_orders:
        try:
            raw_orders = await _search_order_sources(
                query_text, user=user, is_super_admin=is_super_admin, limit=limit
            )
        except Exception as exc:  # pragma: no cover - defensive guard
            log_error("Agent order lookup failed", error=str(exc))
            unread.update({"orders"})
            raw_orders = []
        for order in raw_orders[:limit]:
            order_sources.append(
                {
                    "order_number": order.get("order_number"),
                    "company_id": order.get("company_id"),
                    "status": order.get("status") or "unknown",
                    "shipping_status": order.get("shipping_status"),
                    "po_number": order.get("po_number"),
                    "consignment_id": order.get("consignment_id"),
                    "order_date": _utc_iso(order.get("order_date")),
                    "item_count": order.get("item_count"),
                    "summary": _truncate(order.get("notes")),
                }
            )

    can_manage_assets = _has_membership_flag(
        resolved_memberships, "can_manage_assets", is_super_admin=is_super_admin
    ) and _is_source_enabled(requested_source_filters, "assets")
    if can_manage_assets:
        try:
            raw_assets = await _search_asset_sources(
                query_text, user=user, is_super_admin=is_super_admin, limit=limit
            )
        except Exception as exc:  # pragma: no cover - defensive guard
            log_error("Agent asset lookup failed", error=str(exc))
            unread.update({"assets"})
            raw_assets = []
        raw_assets = [dict(asset) for asset in raw_assets[:limit]]
        try:
            # Without Tactical RMM its synced status/last sync are stale.
            from app.services import asset_presence

            await asset_presence.apply_tray_presence(raw_assets)
        except Exception as exc:  # pragma: no cover - defensive guard
            log_error("Agent asset presence lookup failed", error=str(exc))
        for asset in raw_assets:
            asset_sources.append(
                {
                    "id": asset.get("id"),
                    "company_id": asset.get("company_id"),
                    "name": asset.get("name") or f"Asset #{asset.get('id')}",
                    "type": asset.get("type"),
                    "serial_number": asset.get("serial_number"),
                    "status": asset.get("status"),
                    "os_name": asset.get("os_name"),
                    "last_user": asset.get("last_user"),
                    "warranty_status": asset.get("warranty_status"),
                    "last_sync": _utc_iso(asset.get("last_sync")),
                    "owner": asset.get("owner"),
                    "support_contact": asset.get("support_contact"),
                    "criticality": asset.get("criticality"),
                    "location": asset.get("location"),
                    "operational_notes": asset.get("operational_notes"),
                    "review_status": asset.get("review_status"),
                    "custom_fields": asset.get("custom_fields"),
                }
            )

    try:
        staff_sources = (
            await _search_staff_sources(
                query_text,
                memberships=resolved_memberships,
                is_super_admin=is_super_admin,
                limit=limit,
            )
            if _is_source_enabled(requested_source_filters, "staff")
            else []
        )
    except Exception as exc:  # pragma: no cover - defensive guard
        log_error("Agent staff lookup failed", error=str(exc))
        unread.update({"staff"})
        staff_sources = []

    if _is_source_enabled(requested_source_filters, "issues"):
        try:
            issue_sources = await _search_issue_sources(
                query_text,
                memberships=resolved_memberships,
                company_ids=accessible_company_ids,
                is_super_admin=is_super_admin,
                limit=limit,
            )
        except Exception as exc:  # pragma: no cover - defensive guard
            log_error("Agent issue lookup failed", error=str(exc))
            unread.update({"issues"})
            issue_sources = []

    for label, source_type, lookup in (
        (
            "service status",
            "service_status",
            lambda: _search_service_status_sources(
                query_text,
                company_ids=accessible_company_ids,
                is_super_admin=is_super_admin,
                limit=limit,
            ),
        ),
        (
            "backup job",
            "backup_jobs",
            lambda: _search_backup_job_sources(
                query_text,
                company_ids=accessible_company_ids,
                is_super_admin=is_super_admin,
                limit=limit,
            ),
        ),
        (
            "mailbox",
            "mailboxes",
            lambda: _search_mailbox_sources(
                query_text,
                memberships=resolved_memberships,
                company_ids=accessible_company_ids,
                is_super_admin=is_super_admin,
                limit=limit,
            ),
        ),
        (
            "best practice",
            "best_practices",
            lambda: _search_best_practice_sources(
                query_text,
                memberships=resolved_memberships,
                company_ids=accessible_company_ids,
                is_super_admin=is_super_admin,
                limit=limit,
            ),
        ),
    ):
        try:
            result = (
                await lookup()
                if _is_source_enabled(requested_source_filters, source_type)
                else []
            )
        except Exception as exc:  # pragma: no cover - defensive guard
            log_error(f"Agent {label} lookup failed", error=str(exc))
            unread.add(source_type)
            result = []
        if label == "service status":
            service_status_sources = result
        elif label == "backup job":
            backup_job_sources = result
        elif label == "mailbox":
            mailbox_sources = result
        elif label == "best practice":
            best_practice_sources = result

    try:
        report_sources = _search_company_report_sources(
            query_text, limit=limit
        ) + await _search_reporting_query_sources(
            query_text, user=user, is_super_admin=is_super_admin, limit=limit
        )
        report_sources = report_sources[:limit]
        if not _is_source_enabled(requested_source_filters, "reports"):
            report_sources = []
    except Exception as exc:  # pragma: no cover - defensive guard
        log_error("Agent report lookup failed", error=str(exc))
        unread.update({"reports"})
        report_sources = []

    feature_pack_sources = (
        await _search_feature_pack_sources(
            query_text,
            user=user,
            active_company_id=active_company_id,
            memberships=resolved_memberships,
            company_ids=accessible_company_ids,
            is_super_admin=is_super_admin,
            limit=limit,
        )
        if _is_source_enabled(requested_source_filters, "feature_packs")
        else {}
    )

    assembled_sources: dict[str, Any] = {
        "knowledge_base": knowledge_base_sources,
        "tickets": ticket_sources,
        "ticket_comments": internal_note_sources,
        "products": product_sources,
        "packages": package_sources,
        "chats": chat_sources,
        "orders": order_sources,
        "assets": asset_sources,
        "companies": company_sources,
        "staff": staff_sources,
        "issues": issue_sources,
        "service_status": service_status_sources,
        "backup_jobs": backup_job_sources,
        "reports": report_sources,
        "mailboxes": mailbox_sources,
        "best_practices": best_practice_sources,
        "feature_packs": feature_pack_sources,
    }
    if for_index:
        # The job removes index entries it did not see, so leave out anything
        # that was not read rather than reporting it as empty.
        for source_type in {"knowledge_base", "tickets", "ticket_comments"} | unread:
            assembled_sources.pop(source_type, None)
    # People who opted out of AI processing must not reach the model or index.
    return await ai_consent.filter_agent_sources(assembled_sources)


async def _resolve_memberships(
    user: Mapping[str, Any], memberships: Sequence[Mapping[str, Any]] | None
) -> list[dict[str, Any]]:
    resolved = _normalise_memberships(memberships)
    if resolved:
        return resolved
    try:
        return await company_access.list_accessible_companies(user)
    except Exception as exc:  # pragma: no cover - defensive guard
        log_error("Agent failed to load accessible companies", error=str(exc))
        return []


async def search_portal_sources(
    query: str,
    user: Mapping[str, Any],
    *,
    active_company_id: int | None = None,
    memberships: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Plain keyword matches the user may open, without asking the AI model."""

    resolved = await _resolve_memberships(user, memberships)
    sources = await _collect_portal_sources(
        query,
        user,
        active_company_id=active_company_id,
        resolved_memberships=resolved,
        accessible_company_ids=_extract_company_ids(resolved),
        requested_source_filters=set(),
        is_super_admin=bool(user.get("is_super_admin")),
        limit=_LIVE_RESULT_LIMIT,
    )
    sources.pop("ticket_comments", None)
    return sources


def _sources_from_candidates(
    candidates: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """The source list shown under an answer: exactly the evidence it was given."""

    sources: dict[str, Any] = {name: [] for name in AgentSources.model_fields}
    sources["feature_packs"] = {}
    listed = [record for candidate in candidates for record in candidate.get("records") or []]
    for candidate in [*candidates, *listed]:
        source_type = str(candidate.get("source_type") or "")
        source_id = candidate.get("source_id")
        title = candidate.get("title") or candidate.get("subject")
        excerpt = _truncate(
            rag_index_service.normalise_text(
                candidate.get("excerpt") or candidate.get("summary")
            )
        )
        item = {
            "title": title,
            "subject": title,
            "name": title,
            "summary": excerpt,
            "status": "unknown",
            "priority": "normal",
        }
        metadata = candidate.get("metadata")
        if isinstance(metadata, Mapping):
            item.update(
                {key: value for key, value in metadata.items() if value is not None}
            )
        item.setdefault("url", candidate.get("url"))
        if source_type == "tickets":
            item["summary"] = excerpt
        for field in _SOURCE_ID_FIELDS.get(source_type, ("id",)):
            item.setdefault(
                field, str(source_id) if source_type in _SOURCE_ID_FIELDS else source_id
            )
        if source_type.startswith("feature:"):
            model = AgentSourceFeaturePackItem
            target = sources["feature_packs"].setdefault(
                source_type.split(":", 1)[1], []
            )
        elif source_type in _SOURCE_MODELS:
            model = _SOURCE_MODELS[source_type]
            target = sources[source_type]
        else:
            continue
        try:
            # The model keeps only the documented fields of each record.
            target.append(model.model_validate(item).model_dump(mode="json"))
        except ValueError:
            log_warning("Agent source could not be shown", source_type=source_type)
    return sources


def _feature_pack_source_types() -> set[str]:
    """Index source types of the loaded feature packs."""

    try:
        states = getattr(get_registry(), "_states", {})
    except Exception:  # pragma: no cover - startup/test fallback
        return set()
    return {
        f"feature:{slug}"
        for state in states.values()
        if (slug := getattr(getattr(state, "pack", None), "slug", ""))
    }


async def _load_relationship_evidence(
    ticket_ids: Sequence[int],
    *,
    accessible_ticket_ids: Sequence[Any],
    user: Mapping[str, Any],
    memberships: Sequence[Mapping[str, Any]],
    staff: bool,
) -> list[dict[str, Any]]:
    """Stored related records of the tickets a user named and may open.

    The relationship graph spans every company, so each related record is
    authorised against its own access policy, exactly like search results.
    """

    evidence: list[dict[str, Any]] = []
    cache: dict[tuple[str, str], bool] = {}
    for ticket_id in ticket_ids:
        if ticket_id not in accessible_ticket_ids:
            continue
        try:
            document = await rag_index_repo.get_document_by_source(
                "tickets", str(ticket_id), rag_index_service.embedding_model()
            )
            if not document:
                continue
            rows = await rag_relationship_service.load_evidence_for_document(
                int(document["id"])
            )
            for row in rows:
                if not row.get("target_available"):
                    continue
                try:
                    scope = json.loads(str(row.get("permission_scope_json") or "{}"))
                except ValueError:
                    continue
                if not await rag_permissions.can_access_current_candidate(
                    {
                        "permission_scope": scope,
                        "company_id": row.get("target_company_id"),
                        "source_type": row.get("source_type"),
                        "source_id": row.get("source_id"),
                    },
                    user=user,
                    memberships=memberships,
                    cache=cache,
                ):
                    continue
                # The supporting excerpt is quoted from either record and may
                # come from a technician-only passage.
                excerpt = (
                    row.get("supporting_excerpt") or row.get("content")
                    if staff
                    else rag_index_service.customer_visible_text(row.get("content"))
                )
                evidence.append(
                    {
                        "source_type": row.get("source_type"),
                        "source_id": row.get("source_id"),
                        "title": row.get("title"),
                        "excerpt": excerpt,
                        "score": row.get("relevance_score"),
                        "url": row.get("url"),
                    }
                )
        except Exception as exc:  # pragma: no cover - defensive guard
            log_error(
                "Agent stored relationship retrieval failed",
                error=str(exc),
                ticket_id=ticket_id,
            )
    return evidence


async def execute_agent_query(
    query: str,
    user: Mapping[str, Any],
    *,
    active_company_id: int | None = None,
    memberships: Sequence[Mapping[str, Any]] | None = None,
    allow_empty_query: bool = False,
    context_mode: AgentContextMode = AgentContextMode.RAG_ONLY,
    rag_index_job_id: int | None = None,
    cleanup_rag_index: bool = False,
    source_filters: Sequence[str] | None = None,
    conversation_id: str | None = None,
    prior_turns: Sequence[Mapping[str, Any]] | None = None,
    event_callback: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    about_ticket_id: int | None = None,
    page_evidence: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Execute an agent query using the configured Ollama module.

    ``about_ticket_id`` and ``page_evidence`` describe the page the question was
    asked from; see :mod:`app.services.agent_page_context`.
    """

    query_started = time.monotonic()
    model_calls = 0
    model_latency_ms = 0
    model_input_tokens = 0
    model_output_tokens = 0
    query_text = (query or "").strip()
    if not isinstance(context_mode, AgentContextMode):
        context_mode = AgentContextMode(str(context_mode))
    if not query_text and not allow_empty_query:
        return {
            "query": "",
            "status": "error",
            "answer": None,
            "model": None,
            "event_id": None,
            "message": "Query must not be empty.",
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "sources": {
                "knowledge_base": [],
                "tickets": [],
                "products": [],
                "packages": [],
                "chats": [],
                "orders": [],
                "assets": [],
                "companies": [],
                "staff": [],
                "issues": [],
                "service_status": [],
                "backup_jobs": [],
                "reports": [],
                "mailboxes": [],
                "best_practices": [],
                "feature_packs": {},
            },
            "context": {"companies": []},
        }

    # Maintenance indexing runs as a system task, not on the user's behalf.
    if rag_index_job_id is None and not await ai_consent.is_ai_allowed_for_user(
        user.get("id")
    ):
        return {
            "query": query_text,
            "status": "ai_opted_out",
            "answer": None,
            "model": None,
            "event_id": None,
            "message": ai_consent.AGENT_OPTED_OUT_MESSAGE,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "sources": {},
            "context": {"companies": []},
        }

    resolved_memberships = await _resolve_memberships(user, memberships)

    accessible_company_ids = _extract_company_ids(resolved_memberships)
    company_context = _company_summary(resolved_memberships)
    is_super_admin = bool(user.get("is_super_admin"))
    explicit_ticket_ids = ticket_ids_for(query_text, about_ticket_id)
    requested_source_filters = _normalise_source_filters(source_filters)
    allowed_rag_sources = (
        set(requested_source_filters)
        if requested_source_filters
        else _infer_allowed_rag_sources(query_text)
    )
    intent_sources = (
        set(requested_source_filters)
        if requested_source_filters
        else _infer_intent_sources(query_text)
    )
    source_filters_sorted = sorted(requested_source_filters)
    stages: list[dict[str, Any]] = [
        _stage(
            "query_understanding",
            data={
                "intent": "mixed",
                "ticket_ids": explicit_ticket_ids,
                "preferred_sources": sorted(intent_sources),
                "applied_source_filters": source_filters_sorted,
            },
        )
    ]
    if event_callback:
        await event_callback({"event": "stage", **stages[0]})
    retrieval_started = time.monotonic()
    query_understanding_llm = {"status": "skipped_final_prompt_only", "event_id": None}
    stages[0]["data"].update(
        {
            "llm_status": query_understanding_llm["status"],
            "event_id": query_understanding_llm["event_id"],
        }
    )

    staff = await rag_retrieval.is_staff(user)
    user_id_value = user.get("id")
    try:
        user_id = int(user_id_value)
    except (TypeError, ValueError):
        user_id = 0
    direct_ticket_evidence: list[dict[str, Any]] = []
    if user_id > 0 and _is_source_enabled(requested_source_filters, "tickets"):
        for explicit_ticket_id in explicit_ticket_ids[:3]:
            try:
                ticket = await tickets_repo.get_ticket(explicit_ticket_id)
                if not ticket:
                    continue
                ticket_company_id = ticket.get("company_id")
                requester_id = ticket.get("requester_id")
                can_access_ticket = staff or requester_id == user_id
                if ticket_company_id is not None:
                    try:
                        can_access_ticket = (
                            can_access_ticket
                            or int(ticket_company_id or 0) in accessible_company_ids
                        )
                    except (TypeError, ValueError):
                        ticket_company_id = None
                if not can_access_ticket:
                    can_access_ticket = await tickets_repo.is_ticket_watcher(
                        explicit_ticket_id, user_id
                    )
                if not can_access_ticket:
                    continue
                if not await ai_consent.is_ai_allowed_for_ticket(ticket):
                    continue
                replies = await ai_consent.filter_replies_for_ai(
                    await tickets_repo.list_replies(
                        explicit_ticket_id, include_internal=is_super_admin
                    )
                )
            except Exception as exc:  # pragma: no cover - defensive guard
                log_error(
                    "Agent direct ticket lookup failed",
                    ticket_id=explicit_ticket_id,
                    error=str(exc),
                )
                continue
            subject = ticket.get("subject") or f"Ticket #{explicit_ticket_id}"
            direct_ticket_evidence.append(
                {
                    "source_type": "tickets",
                    "source_id": explicit_ticket_id,
                    "document_id": explicit_ticket_id,
                    "title": str(subject).strip(),
                    "excerpt": _explicit_ticket_excerpt(ticket, replies, staff=staff),
                    "full_excerpt": True,
                    "score": 1.0,
                    "was_selected_by_rag": True,
                }
            )
    # An index job only collects and stores records; it must not wait for an
    # unrelated search and answer.
    if rag_index_job_id is not None and allow_empty_query:
        from app.services import rag_outbox

        portal_sources = await _collect_portal_sources(
            query_text,
            user,
            active_company_id=active_company_id,
            resolved_memberships=resolved_memberships,
            accessible_company_ids=accessible_company_ids,
            requested_source_filters=requested_source_filters,
            is_super_admin=is_super_admin,
            limit=_INDEX_RESULT_LIMIT,
            for_index=True,
        )
        await rag_index_service.index_agent_sources(
            portal_sources,
            job_id=rag_index_job_id,
            cleanup_missing=cleanup_rag_index,
        )
        return {"sources": portal_sources, "queued": await rag_outbox.reconcile()}
    # Live figures are looked up while the index is searched.
    live_lookup = asyncio.create_task(
        agent_lookups.run(query_text, user, memberships=resolved_memberships)
    )
    # --- RAG retrieval (guarded by a timeout so the SSE stream cannot stall) ---
    try:
        retrieval_sources = set(allowed_rag_sources)
        if "feature_packs" in retrieval_sources:
            retrieval_sources.remove("feature_packs")
            retrieval_sources.update(_feature_pack_source_types())
        log_info(
            "Agent RAG retrieval starting",
            query_len=len(query_text),
            source_filters=sorted(retrieval_sources),
        )
        if event_callback:
            await event_callback(
                {"event": "stage", "name": "rag_retrieval", "status": "running"}
            )
        rag_retrieval_started = time.monotonic()
        raw_rag_candidates = await asyncio.wait_for(
            rag_retrieval.retrieve_candidates(
                query_text,
                user,
                active_company_id=active_company_id,
                memberships=resolved_memberships,
                source_filters=sorted(retrieval_sources),
            ),
            timeout=_RAG_RETRIEVAL_TIMEOUT_S,
        )
        rag_retrieval_ms = int((time.monotonic() - rag_retrieval_started) * 1000)
        log_info(
            "Agent RAG retrieval complete",
            candidates=len(raw_rag_candidates),
            elapsed_ms=rag_retrieval_ms,
        )
        if event_callback:
            await event_callback(
                {
                    "event": "stage",
                    "name": "rag_retrieval",
                    "status": "complete",
                    "data": {
                        "candidates": len(raw_rag_candidates),
                        "elapsed_ms": rag_retrieval_ms,
                    },
                }
            )
    except rag_index_service.RagIndexCancelled:
        live_lookup.cancel()
        # Cancellation is job control, not a retrieval failure.  Let the job
        # runner record the terminal cancelled state instead of continuing into
        # answer generation.
        raise
    except asyncio.TimeoutError:
        log_error(
            "Agent RAG retrieval timed out",
            timeout_s=_RAG_RETRIEVAL_TIMEOUT_S,
            source_filters=sorted(retrieval_sources),
        )
        if event_callback:
            await event_callback(
                {
                    "event": "stage",
                    "name": "rag_retrieval",
                    "status": "error",
                    "data": {
                        "reason": f"timed out after {_RAG_RETRIEVAL_TIMEOUT_S:.0f}s"
                    },
                }
            )
        raw_rag_candidates = []
    except Exception as exc:  # pragma: no cover - defensive guard
        log_error("Agent RAG retrieval failed", error=str(exc))
        if event_callback:
            await event_callback(
                {
                    "event": "stage",
                    "name": "rag_retrieval",
                    "status": "error",
                    "data": {"reason": str(exc)[:200]},
                }
            )
        raw_rag_candidates = []

    stages.append(
        _stage(
            "retrieval",
            data=dict(
                Counter(str(item.get("source_type")) for item in raw_rag_candidates)
            ),
        )
    )
    if event_callback:
        await event_callback({"event": "stage", **stages[-1]})
    try:
        live_evidence = await asyncio.wait_for(live_lookup, timeout=_LIVE_LOOKUP_TIMEOUT_S)
    except asyncio.TimeoutError:
        log_warning("Agent live lookup timed out", timeout_s=_LIVE_LOOKUP_TIMEOUT_S)
        live_evidence = []
    rag_candidates = (
        [dict(item) for item in page_evidence]
        + live_evidence
        + direct_ticket_evidence
        + _filter_rag_candidates(raw_rag_candidates, allowed_sources=allowed_rag_sources)
    )
    rag_candidates = _apply_source_caps(rag_candidates, caps=_SOURCE_TYPE_CAPS)
    curated_evidence, evidence_counts = _summarise_rag_by_source(rag_candidates)
    stages.append(
        _stage(
            "deduplication",
            data={"duplicates_grouped": evidence_counts.get("duplicates_grouped", 0)},
        )
    )
    if event_callback:
        await event_callback({"event": "stage", **stages[-1]})
    # Relationship discovery is deliberately not performed in the foreground.
    # Evidence review uses precomputed RAG relationships populated by the
    # background relationship engine; the final response generation remains the
    # only LLM call after retrieval.
    relationship_evidence = await _load_relationship_evidence(
        explicit_ticket_ids,
        accessible_ticket_ids=[item["source_id"] for item in direct_ticket_evidence],
        user=user,
        memberships=resolved_memberships,
        staff=staff,
    )
    rag_candidates.extend(relationship_evidence)
    curated_evidence, evidence_counts = _summarise_rag_by_source(rag_candidates)
    stages.append(
        _stage(
            "evidence_review",
            data={
                "candidates_reviewed": len(raw_rag_candidates)
                + len(direct_ticket_evidence),
                "curated_evidence": len(rag_candidates),
                "precomputed_relationships": len(relationship_evidence),
                "llm_status": "skipped_precomputed_relationships",
                "event_id": None,
            },
        )
    )
    category_summary_llm = {
        "status": "skipped_final_prompt_only",
        "event_id": None,
        "text": "",
    }
    stages.append(
        _stage(
            "category_summaries",
            data={
                **{
                    source_type: count
                    for source_type, count in evidence_counts.items()
                    if source_type != "duplicates_grouped"
                },
                "summary": category_summary_llm["text"],
                "llm_status": category_summary_llm["status"],
                "event_id": category_summary_llm["event_id"],
            },
        )
    )

    # Check if we have any relevant RAG evidence for the prompt.
    has_relevant_sources = bool(rag_candidates)
    if has_relevant_sources:
        answer_sources = _sources_from_candidates(rag_candidates)
    else:
        # Nothing indexed matched: offer plain keyword matches to browse.
        answer_sources = await _collect_portal_sources(
            query_text,
            user,
            active_company_id=active_company_id,
            resolved_memberships=resolved_memberships,
            accessible_company_ids=accessible_company_ids,
            requested_source_filters=requested_source_filters,
            is_super_admin=is_super_admin,
            limit=_LIVE_RESULT_LIMIT,
        )
        answer_sources.pop("ticket_comments", None)
    confidence_value, confidence_label, missing_sources = _calculate_answer_confidence(
        rag_candidates,
        preferred_sources=sorted(intent_sources),
    )

    conversation_context = _build_conversation_context(prior_turns)

    if context_mode is AgentContextMode.RAG_ONLY:
        prompt = _build_llm_context(
            query_text,
            rag_candidates,
            mode=AgentContextMode.RAG_ONLY,
            conversation_context=conversation_context,
        )
    else:
        # Discovery/FALLBACK modes are opt-in compatibility paths. They still use
        # hard-gated RAG evidence first, but may be expanded by future callers that
        # explicitly request browsing/listing accessible records.
        prompt = _build_llm_context(
            query_text,
            rag_candidates,
            mode=context_mode,
            conversation_context=conversation_context,
        )

    authorized_references = {_candidate_label(item) for item in rag_candidates}
    for item in rag_candidates:
        authorized_references.update(
            _candidate_label(duplicate)
            for duplicate in (item.get("duplicates") or [])
            if isinstance(duplicate, Mapping)
        )
        authorized_references.update(_candidate_label(record) for record in item.get("records") or [])
    model_name: str | None = None
    answer_text: str | None = None
    event_id: int | None = None
    message: str | None = None

    needs_clarification = False
    clarifying_question: str | None = None
    clarification_options: list[str] = []

    if not has_relevant_sources:
        module_status = "succeeded"
        if _prior_turn_already_clarified(prior_turns):
            answer_text = (
                "I still couldn't find authorised evidence relevant enough to answer "
                "that question, even with your clarification. I won't guess or make "
                "unsupported claims. Try a different phrasing or source filters, or "
                "create a support ticket so the team can help."
            )
            message = "No relevant authorised evidence was found."
        else:
            model_calls += 1
            clarification_llm = await _invoke_agent_llm(
                "clarification",
                _build_clarification_prompt(
                    query_text, intent_sources, conversation_context
                ),
            )
            clarifying_question, clarification_options = _parse_clarification(
                clarification_llm.get("text") or ""
            )
            needs_clarification = bool(clarifying_question)
            answer_text = None
            message = (
                clarifying_question
                if needs_clarification
                else (
                    "I couldn't find enough relevant evidence to answer that. Could "
                    "you add a little more detail, or try different source filters?"
                )
            )
            if event_callback and needs_clarification:
                await event_callback(
                    {
                        "event": "clarification",
                        "question": clarifying_question or "",
                        "options": clarification_options,
                    }
                )
    else:
        # One self-contained generation request replaces the former adaptive
        # conversation (up to eight serial calls). A deployment may opt into a
        # second refinement call, but the hard budget can never exceed two.
        final_prompt = _truncate_prompt_sections(
            [
                prompt,
                "Produce the final user-facing answer now. Use only the supplied evidence, return concise Markdown, include inline source citations, and do not mention internal pipeline instructions.",
            ]
        )
        llm_started = time.monotonic()
        model_calls += 1
        model_input_tokens += _count_tokens(final_prompt)
        streamed_answer = False
        shown_text = ai_citations.CitationFilter(authorized_references)

        async def show(text: str) -> None:
            if event_callback and text:
                await event_callback({"event": "answer_delta", "text": text})

        async def emit_delta(text: str) -> None:
            nonlocal streamed_answer
            streamed_answer = True
            await show(shown_text.feed(text))

        log_info(
            "Agent LLM invoke starting",
            stage="final_answer",
            prompt_chars=len(final_prompt),
        )
        try:
            final_llm = await asyncio.wait_for(
                _invoke_agent_llm(
                    "final_answer",
                    final_prompt,
                    on_delta=(
                        emit_delta
                        if event_callback and _max_agent_model_calls() == 1
                        else None
                    ),
                ),
                timeout=_LLM_INVOKE_TIMEOUT_S,
            )
        except asyncio.TimeoutError:
            log_error(
                "Agent LLM invoke timed out",
                timeout_s=_LLM_INVOKE_TIMEOUT_S,
                prompt_chars=len(final_prompt),
            )
            final_llm = {
                "status": "error",
                "message": "The language model did not respond in time.",
                "text": None,
                "model": "timeout",
                "event_id": None,
                "usage": {},
            }
        log_info(
            "Agent LLM invoke complete",
            stage="final_answer",
            status=final_llm["status"],
            elapsed_ms=int((time.monotonic() - llm_started) * 1000),
        )
        if _max_agent_model_calls() == 2 and final_llm.get("text"):
            refinement_prompt = _truncate_prompt_sections(
                [
                    final_prompt,
                    f"Draft answer:\n{final_llm['text']}",
                    "Refine the draft once for accuracy and concision. Return only the final answer and preserve authorised citations.",
                ]
            )
            model_calls += 1
            model_input_tokens += _count_tokens(refinement_prompt)
            log_info(
                "Agent LLM invoke starting",
                stage="final_answer_refinement",
                prompt_chars=len(refinement_prompt),
            )
            try:
                final_llm = await asyncio.wait_for(
                    _invoke_agent_llm(
                        "final_answer_refinement",
                        refinement_prompt,
                        on_delta=emit_delta if event_callback else None,
                    ),
                    timeout=_LLM_INVOKE_TIMEOUT_S,
                )
            except asyncio.TimeoutError:
                log_error(
                    "Agent LLM refinement timed out",
                    timeout_s=_LLM_INVOKE_TIMEOUT_S,
                )
                # Keep the original (non-refined) answer rather than losing it.
                final_llm = {
                    "status": "succeeded",
                    "message": "Refinement step timed out; using original answer.",
                    "text": final_llm.get("text"),
                    "model": final_llm.get("model"),
                    "event_id": final_llm.get("event_id"),
                    "usage": final_llm.get("usage") or {},
                }
            log_info(
                "Agent LLM invoke complete",
                stage="final_answer_refinement",
                status=final_llm["status"],
                elapsed_ms=int((time.monotonic() - llm_started) * 1000),
            )
        model_latency_ms += int((time.monotonic() - llm_started) * 1000)
        usage = final_llm.get("usage") or {}
        model_input_tokens = int(usage.get("prompt_tokens") or model_input_tokens)
        model_output_tokens = int(
            usage.get("completion_tokens") or _count_tokens(final_llm.get("text") or "")
        )
        module_status = final_llm["status"]
        message = final_llm["message"]
        answer_text = final_llm["text"]
        model_name = final_llm["model"]
        event_id = final_llm["event_id"]
        if answer_text and not streamed_answer:
            await emit_delta(answer_text)
        await show(shown_text.finish())
    if answer_text and has_relevant_sources:
        checked = ai_citations.check_citations(answer_text, authorized_references)
        answer_text = checked.text
        if checked.removed:
            log_warning(
                "Agent answer cited records it was not given",
                removed=len(checked.removed),
                supported=len(checked.cited),
            )
        if checked.removed and checked.cited:
            message = "Some references that couldn't be checked were removed."
        elif not checked.cited and not checked.removed:
            message = "This answer doesn't name a source, so check it before relying on it."
        elif checked.removed:
            answer_text = (
                "I couldn't provide a safely grounded answer because the generated "
                "response cited evidence that was not supplied. Please try again or "
                "create a support ticket so the team can help."
            )
            module_status = "succeeded"
            message = "The generated answer contained an unauthorized reference."
    stages.append(
        _stage(
            "final_answer",
            status="complete" if answer_text else module_status,
            data={
                "model_calls": model_calls,
                "max_model_calls": _max_agent_model_calls(),
                "latency_ms": model_latency_ms,
            },
        )
    )
    if event_callback:
        await event_callback({"event": "stage", **stages[-1]})

    return {
        "query": query_text,
        "status": module_status,
        "answer": answer_text,
        "model": model_name,
        "event_id": event_id,
        "message": message,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "has_relevant_sources": has_relevant_sources,
        "conversation_id": conversation_id,
        "needs_clarification": needs_clarification,
        "clarifying_question": clarifying_question,
        "clarification_options": clarification_options,
        "answer_confidence": confidence_value,
        "answer_confidence_label": confidence_label,
        "answer_confidence_explanation": (
            "A numeric confidence is hidden because answer-quality calibration "
            "has not yet been validated on a representative evaluation set."
        ),
        "missing_sources": missing_sources,
        "stages": stages,
        "evidence": curated_evidence,
        "sources": answer_sources,
        "context": {"companies": company_context, "rag_candidates": rag_candidates},
        "metrics": {
            "total_latency_ms": int((time.monotonic() - query_started) * 1000),
            "retrieval_latency_ms": int((time.monotonic() - retrieval_started) * 1000)
            - model_latency_ms,
            "generation_latency_ms": model_latency_ms,
            "model_calls": model_calls,
            "max_model_calls": _max_agent_model_calls(),
            "model_input_tokens": model_input_tokens,
            "model_output_tokens": model_output_tokens,
        },
    }


async def run_scheduled_index() -> dict[str, Any]:
    """Refresh every indexed record type, unless an index job is running."""

    from app.services import rag_outbox

    active = await rag_index_repo.get_active_job()
    if active:
        return {
            "status": "skipped",
            "active_job_id": active.get("id"),
            "active_status": active.get("status"),
            "queued": (await rag_outbox.reconcile()).get("queued", 0),
        }
    job_id = await rag_index_repo.create_job(source_type="all")
    await rag_index_repo.update_job(
        job_id,
        status="running",
        message="Indexing started by scheduled task.",
        started=True,
    )
    try:
        result = await execute_agent_query(
            "",
            {"id": 0, "is_super_admin": True},
            allow_empty_query=True,
            rag_index_job_id=job_id,
            cleanup_rag_index=True,
        )
        status = (
            "cancelled"
            if await rag_index_repo.job_stop_requested(job_id)
            else "completed"
        )
    except rag_index_service.RagIndexCancelled:
        status, result = "cancelled", {}
    except Exception as exc:
        await rag_index_repo.update_job(
            job_id, status="failed", message=str(exc), finished=True
        )
        raise
    await rag_index_repo.update_job(
        job_id,
        status=status,
        message=(
            "Indexing stopped by a scheduled/admin stop request."
            if status == "cancelled"
            else "Indexing completed by scheduled task."
        ),
        finished=True,
    )
    return {
        "job_id": job_id,
        "status": status,
        "queued": (result.get("queued") or {}).get("queued", 0),
    }
