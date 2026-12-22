from __future__ import annotations

import asyncio
import json
import math
import time
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Mapping, Sequence

from loguru import logger

from app.core.config import get_settings
from app.repositories import rag_relationships as rel_repo
from app.services import ai_learning
from app.services import modules as modules_service
from app.services.ai_prompt_security import UntrustedRecord, build_prompt
from app.services.component_availability import rag_available


try:
    from enum import StrEnum
except ImportError:  # Python 3.10 (Ubuntu 22.04); pyproject supports >=3.10

    class StrEnum(str, Enum):
        """Backport of :class:`enum.StrEnum` (Python 3.11+)."""

        def __str__(self) -> str:
            return str(self.value)


class RelationshipType(StrEnum):
    DIRECT_MATCH = "DIRECT_MATCH"
    RELATED = "RELATED"
    SUPPORTING = "SUPPORTING"
    DUPLICATE = "DUPLICATE"
    NOT_RELEVANT = "NOT_RELEVANT"
    FOLLOW_UP = "FOLLOW_UP"
    KNOWN_ISSUE = "KNOWN_ISSUE"
    PARENT_CHILD = "PARENT_CHILD"


class MatchStatus(StrEnum):
    PENDING = "PENDING"
    PROCESSING = "PROCESSING"
    MATCH = "MATCH"
    NO_MATCH = "NO_MATCH"
    FAILED = "FAILED"
    STALE = "STALE"


_POSITIVE_TYPES = {
    RelationshipType.DIRECT_MATCH,
    RelationshipType.RELATED,
    RelationshipType.SUPPORTING,
    RelationshipType.DUPLICATE,
    RelationshipType.FOLLOW_UP,
    RelationshipType.KNOWN_ISSUE,
    RelationshipType.PARENT_CHILD,
}
_MATCH_ORDER = {
    RelationshipType.DIRECT_MATCH.value: 0,
    RelationshipType.DUPLICATE.value: 1,
    RelationshipType.FOLLOW_UP.value: 2,
    RelationshipType.KNOWN_ISSUE.value: 3,
    RelationshipType.PARENT_CHILD.value: 4,
    RelationshipType.RELATED.value: 5,
    RelationshipType.SUPPORTING.value: 6,
}


_EVALUATOR_BACKOFF_SECONDS = 60.0
# A disabled module is a configuration choice rather than a transient failure,
# so re-check it rarely and only log when the state changes.
_EVALUATOR_DISABLED_RECHECK_SECONDS = 300.0
_evaluator_retry_after = 0.0
_last_unavailable_log_at = 0.0
_evaluator_disabled = False
_DEFAULT_PROMPT_TOKEN_BUDGET = 2500
_TRUNCATION_NOTICE = (
    "\n[Document content truncated to fit the relationship context window.]"
)
_CHARS_PER_TOKEN = 3
# Bound the completion so a runaway generation (a JSON grammar looping on
# whitespace, or a reasoning model thinking at length) cannot fill the model's
# context window and fail with "Context size has been exceeded".
_DEFAULT_MAX_OUTPUT_TOKENS = 1024
_CONTEXT_EXCEEDED_MARKERS = (
    "context size has been exceeded",
    "exceed_context_size",
    "exceeds the available context size",
    "context length",
    "context window",
)


class RelationshipEvaluatorUnavailable(RuntimeError):
    """Raised when the configured relationship LLM cannot currently run."""


class RelationshipContextExceeded(RuntimeError):
    """Raised when one pair overflows the evaluator's context window."""


def _relationship_context_exceeded(response: Any) -> bool:
    """Return whether a failed module response reports a context overflow."""

    if not isinstance(response, Mapping):
        return False
    if str(response.get("status") or "").lower() not in {"error", "failed"}:
        return False
    try:
        text = json.dumps(response, default=str).lower()
    except (TypeError, ValueError):
        text = str(response).lower()
    return any(marker in text for marker in _CONTEXT_EXCEEDED_MARKERS)


def _relationship_evaluator_unavailable_reason(response: Any) -> str | None:
    if not isinstance(response, Mapping):
        return None
    status = str(response.get("status") or "").lower()
    if status not in {"error", "failed", "skipped"}:
        return None
    return str(
        response.get("last_error")
        or response.get("error")
        or response.get("reason")
        or "module did not complete"
    )


def _set_evaluator_backoff(reason: str) -> None:
    global _evaluator_retry_after, _last_unavailable_log_at
    now = time.monotonic()
    _evaluator_retry_after = max(
        _evaluator_retry_after, now + _EVALUATOR_BACKOFF_SECONDS
    )
    if now - _last_unavailable_log_at >= _EVALUATOR_BACKOFF_SECONDS:
        logger.warning(
            "RAG relationship evaluator unavailable; pausing relationship jobs briefly: {}",
            reason,
        )
        _last_unavailable_log_at = now


def _set_evaluator_disabled() -> None:
    global _evaluator_retry_after, _evaluator_disabled
    _evaluator_retry_after = max(
        _evaluator_retry_after,
        time.monotonic() + _EVALUATOR_DISABLED_RECHECK_SECONDS,
    )
    if not _evaluator_disabled:
        logger.info(
            "RAG relationship jobs idle: Ollama module disabled or not configured"
        )
        _evaluator_disabled = True


def _clear_evaluator_disabled() -> None:
    global _evaluator_disabled
    if _evaluator_disabled:
        logger.info("RAG relationship jobs resuming: Ollama module enabled")
        _evaluator_disabled = False


def _evaluator_in_backoff() -> bool:
    return time.monotonic() < _evaluator_retry_after


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


async def on_document_indexed(document_id: int, *, content_changed: bool) -> int:
    settings = get_settings()
    if not settings.enable_background_relationships or not rag_available():
        return 0
    if not content_changed:
        return 0
    await rel_repo.mark_relationships_stale(document_id)
    return await enqueue_relationships_for_document(document_id)


async def enqueue_relationships_for_document(document_id: int) -> int:
    settings = get_settings()
    if await rel_repo.matching_paused():
        return 0
    source = await rel_repo.get_document(document_id)
    if not source:
        return 0
    targets = await rel_repo.list_compatible_targets(
        document_id,
        include_tickets=bool(settings.enable_ticket_relationships),
        limit=int(settings.rag_relationship_candidate_limit),
        ticket_limit=int(settings.rag_relationship_ticket_candidate_limit),
    )
    queued = 0
    for target in targets:
        if _skip_pair(source, target, bool(settings.enable_ticket_relationships)):
            continue
        if await rel_repo.relationship_current(document_id, int(target["id"])):
            continue
        if await rel_repo.enqueue(
            document_id,
            int(target["id"]),
            priority=_relationship_queue_priority(source, target),
        ):
            queued += 1
    await rel_repo.record_candidate_funnel(
        document_id,
        eligible_documents=int(targets[0].get("eligible_documents", len(targets)))
        if targets
        else 0,
        prefiltered_pairs=len(targets),
        queued_evaluations=queued,
    )
    logger.info(
        "RAG relationship candidate funnel document={} eligible={} prefiltered={} queued={}",
        document_id,
        int(targets[0].get("eligible_documents", len(targets))) if targets else 0,
        len(targets),
        queued,
    )
    return queued


def _skip_pair(
    source: Mapping[str, Any], target: Mapping[str, Any], include_tickets: bool
) -> bool:
    if int(source["id"]) == int(target["id"]):
        return True
    if not rel_repo.company_scope_compatible(source, target):
        return True
    source_type = str(source.get("source_type") or "")
    target_type = str(target.get("source_type") or "")
    if source_type == "tickets" and target_type == "tickets" and not include_tickets:
        return True
    return False


def _relationship_queue_priority(
    source: Mapping[str, Any], target: Mapping[str, Any]
) -> int:
    """Return queue priority for a relationship candidate pair."""

    source_type = str(source.get("source_type") or "")
    target_type = str(target.get("source_type") or "")
    if source_type == "tickets" or target_type == "tickets":
        return 1100
    return 1000


def _evaluation_document_order(
    source: Mapping[str, Any], target: Mapping[str, Any]
) -> tuple[Mapping[str, Any], Mapping[str, Any]]:
    """Return the source/target order to present to the relationship evaluator.

    Tickets should be the anchor document whenever a ticket is compared with
    another document type so relationship prompts consistently present the
    support request as Document A. Ticket-to-ticket and non-ticket pairs retain
    their queued order.
    """

    source_type = str(source.get("source_type") or "")
    target_type = str(target.get("source_type") or "")
    if source_type != "tickets" and target_type == "tickets":
        return target, source
    return source, target


def _truncate_tokens(text: str, token_limit: int) -> str:
    """Return text bounded by the evaluator's approximate input-token budget."""

    if _estimate_tokens(text) <= token_limit:
        return text
    notice_tokens = _estimate_tokens(_TRUNCATION_NOTICE)
    content_bytes = max(0, token_limit - notice_tokens) * _CHARS_PER_TOKEN
    prefix = text.encode("utf-8")[:content_bytes].decode("utf-8", errors="ignore")
    return prefix.rstrip() + _TRUNCATION_NOTICE


def _estimate_tokens(text: str) -> int:
    """Conservatively estimate tokens without loading tokenizer data at runtime."""

    encoded_length = len(text.encode("utf-8"))
    return (encoded_length + _CHARS_PER_TOKEN - 1) // _CHARS_PER_TOKEN


_PROMPT_TRUSTED_INSTRUCTIONS = (
    "You evaluate MyPortal RAG document relationships. Return JSON only.\n"
    "Use one relationship value:\n"
    "DIRECT_MATCH=Document B fixes or answers Document A; DUPLICATE=same issue/request; "
    "KNOWN_ISSUE=same recurring fault; FOLLOW_UP=continues Document A; "
    "PARENT_CHILD=one contains the other; SUPPORTING=useful context or affected item; "
    "RELATED=same topic, less useful; NOT_RELEVANT=shared words only or no help.\n"
    "Return JSON only:\n"
    '{"relationship":"DIRECT_MATCH","confidence":0.94,"score":0.93,"reason":"...","supporting_excerpt":"..."}'
)
_PROMPT_TASK = (
    "Determine whether Document B would help a technician working on Document A. "
    "Store negative results too."
)


def _prompt(
    source: Mapping[str, Any],
    target: Mapping[str, Any],
    *,
    token_budget: int = _DEFAULT_PROMPT_TOKEN_BUDGET,
) -> str:
    source, target = _evaluation_document_order(source, target)

    def _records(source_content: str, target_content: str) -> list[UntrustedRecord]:
        return [
            UntrustedRecord(
                f"rag-doc-A-{source.get('source_id')}",
                f"{source.get('source_type')} document (Document A)",
                {
                    "document": "A",
                    "type": source.get("source_type"),
                    "id": source.get("source_id"),
                    "title": source.get("title"),
                    "content": source_content,
                },
                "Use only as Document A evidence for the relationship judgement",
            ),
            UntrustedRecord(
                f"rag-doc-B-{target.get('source_id')}",
                f"{target.get('source_type')} document (Document B)",
                {
                    "document": "B",
                    "type": target.get("source_type"),
                    "id": target.get("source_id"),
                    "title": target.get("title"),
                    "content": target_content,
                },
                "Use only as Document B evidence for the relationship judgement",
            ),
        ]

    # Reserve headroom for the boundary overhead so the fully-populated prompt
    # stays within the configured context budget.
    skeleton = build_prompt(_PROMPT_TRUSTED_INSTRUCTIONS, _records("", ""), task=_PROMPT_TASK)
    available_tokens = max(0, token_budget - _estimate_tokens(skeleton) - 8)
    source_budget = available_tokens // 2
    target_budget = available_tokens - source_budget
    return build_prompt(
        _PROMPT_TRUSTED_INSTRUCTIONS,
        _records(
            _truncate_tokens(str(source.get("content") or ""), source_budget),
            _truncate_tokens(str(target.get("content") or ""), target_budget),
        ),
        task=_PROMPT_TASK,
    )


_BATCH_INSTRUCTIONS = _PROMPT_TRUSTED_INSTRUCTIONS.split("Return JSON only:\n")[0] + (
    "Judge every Document B separately against Document A; never use one Document B as evidence for another.\n"
    "Return JSON only, with one result for each Document B:\n"
    '{"results":[{"document":"B1","relationship":"DIRECT_MATCH","confidence":0.94,"score":0.93,'
    '"reason":"...","supporting_excerpt":"..."}]}'
)
_BATCH_TASK = (
    "Determine for each Document B whether it would help a technician working on Document A. "
    "Include negative results too."
)


def _batch_prompt(anchor: Mapping[str, Any], others: Sequence[Mapping[str, Any]], *, token_budget: int) -> str:
    """Prompt that compares several documents with one, each with a normal pair's space."""

    def _record(label: str, document: Mapping[str, Any]) -> UntrustedRecord:
        return UntrustedRecord(
            f"rag-doc-{label}-{document.get('source_id')}",
            f"{document.get('source_type')} document (Document {label})",
            {
                "document": label,
                "type": document.get("source_type"),
                "id": document.get("source_id"),
                "title": document.get("title"),
                "content": _truncate_tokens(str(document.get("content") or ""), max(200, token_budget // 2 - 200)),
            },
            f"Use only as Document {label} evidence for the relationship judgement",
        )

    records = [_record("A", anchor)]
    records += [_record(f"B{number}", other) for number, other in enumerate(others, start=1)]
    return build_prompt(_BATCH_INSTRUCTIONS, records, task=_BATCH_TASK)


def _batch_key(source: Mapping[str, Any], target: Mapping[str, Any]) -> tuple[Any, ...]:
    """Pairs that may share a request.

    The reasons are shown beside one pair, so a request never holds documents
    that belong to different companies or that different people may see.
    """

    anchor, other = _evaluation_document_order(source, target)
    return (int(anchor["id"]), other.get("company_id"), str(other.get("permission_scope_json") or ""))


def _parse_batch(raw: Any, count: int, *, min_score: float) -> dict[int, dict[str, Any]]:
    """Results by position; unusable ones are left out."""

    try:
        payload = raw if isinstance(raw, Mapping) else json.loads(_extract_json_object(str(raw or "")))
    except ValueError:
        return {}
    parsed: dict[int, dict[str, Any]] = {}
    for item in payload.get("results") or []:
        if not isinstance(item, Mapping) or not item.get("relationship"):
            continue
        label = str(item.get("document") or "").strip().upper()
        if label in {f"B{number}" for number in range(1, count + 1)}:
            parsed.setdefault(int(label[1:]) - 1, parse_relationship_response(item, min_score=min_score))
    return parsed


def _evaluation_payload(
    prompt: str,
    model_override: str,
    *,
    max_tokens: int = _DEFAULT_MAX_OUTPUT_TOKENS,
) -> dict[str, Any]:
    """Build a request without masking the module's configured default model."""

    payload: dict[str, Any] = {
        "prompt": prompt,
        "format": "json",
        "temperature": 0,
        "max_tokens": max_tokens,
    }
    if model := model_override.strip():
        payload["model"] = model
    return payload


def _extract_json_object(text: str) -> str:
    stripped = text.strip()
    if not stripped:
        raise ValueError("Relationship evaluator returned an empty response")
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if lines and lines[0].lstrip().startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        stripped = "\n".join(lines).strip()
    if stripped.startswith("{"):
        return stripped
    start = stripped.find("{")
    end = stripped.rfind("}")
    if start >= 0 and end > start:
        return stripped[start : end + 1]
    raise ValueError("Relationship evaluator did not return a JSON object")


def _relationship_response_payload(response: Any) -> Any:
    if not isinstance(response, Mapping):
        return response
    raw = response.get("payload")
    if raw is None:
        raw = response.get("response")
    if raw is None:
        raw = response.get("message")
    if isinstance(raw, Mapping):
        for key in ("response", "message", "text"):
            nested = raw.get(key)
            if nested is not None:
                return nested
    return raw


def _unit_interval(value: Any) -> float:
    """Clamp a model-supplied score to 0..1; non-numeric values count as 0."""

    try:
        number = float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0
    if math.isnan(number):
        return 0.0
    return max(0.0, min(1.0, number))


def parse_relationship_response(value: Any, *, min_score: float) -> dict[str, Any]:
    if isinstance(value, Mapping):
        payload = value
    else:
        text = str(value or "").strip()
        payload = json.loads(_extract_json_object(text))
    relationship = (
        str(
            payload.get("relationship")
            or payload.get("relationship_type")
            or "NOT_RELEVANT"
        )
        .strip()
        .upper()
    )
    try:
        relationship_type = RelationshipType(relationship)
    except ValueError:
        relationship_type = RelationshipType.NOT_RELEVANT
    model_relationship_type = relationship_type
    score = _unit_interval(payload.get("score") or payload.get("relevance_score"))
    confidence = _unit_interval(payload.get("confidence"))
    match_status = (
        MatchStatus.MATCH
        if relationship_type in _POSITIVE_TYPES and score >= min_score
        else MatchStatus.NO_MATCH
    )
    if match_status is MatchStatus.NO_MATCH:
        relationship_type = RelationshipType.NOT_RELEVANT
    return {
        "relationship_type": relationship_type.value,
        "model_relationship_type": model_relationship_type.value,
        "match_status": match_status.value,
        "relevance_score": score,
        "confidence": confidence,
        "reason": str(payload.get("reason") or "")[:2000],
        "supporting_excerpt": str(payload.get("supporting_excerpt") or "")[:2000],
    }


def apply_learning(parsed: Mapping[str, Any], adjustment: float, *, min_score: float) -> dict[str, Any]:
    """Apply technician feedback on similar tickets to one evaluation."""
    result = dict(parsed)
    if not adjustment:
        return result
    score = round(min(1.0, max(0.0, float(parsed.get("relevance_score") or 0) + adjustment)), 4)
    try:
        model_type = RelationshipType(str(parsed.get("model_relationship_type") or parsed.get("relationship_type")))
    except ValueError:
        model_type = RelationshipType.NOT_RELEVANT
    matched = model_type in _POSITIVE_TYPES and score >= min_score
    result["relevance_score"] = score
    result["match_status"] = (MatchStatus.MATCH if matched else MatchStatus.NO_MATCH).value
    result["relationship_type"] = (model_type if matched else RelationshipType.NOT_RELEVANT).value
    note = (
        f"Technician feedback on similar tickets adjusted the score by {adjustment:+.2f}. "
        f"The model judged it {model_type.value}. "
    )
    result["reason"] = (note + str(parsed.get("reason") or ""))[:2000]
    return result


def _embedding_model() -> str:
    from app.services import rag_index

    return rag_index.embedding_model()


async def _learned_evaluation(
    source: Mapping[str, Any], target: Mapping[str, Any], parsed: Mapping[str, Any], *, min_score: float
) -> dict[str, Any]:
    """Adjust a ticket-to-item evaluation by technician votes on similar tickets."""
    source_is_ticket = source.get("source_type") == "tickets"
    target_is_ticket = target.get("source_type") == "tickets"
    if source_is_ticket == target_is_ticket:
        return dict(parsed)
    ticket, item = (source, target) if source_is_ticket else (target, source)
    try:
        embedding = await rel_repo.document_mean_embedding(int(ticket["id"]), embedding_model=_embedding_model())
        adjustment = await ai_learning.adjustment_for(
            str(item.get("source_type")), str(item.get("source_id")), embedding
        )
    except Exception as exc:
        logger.warning("Could not apply AI link lessons to a relationship: {}", exc)
        return dict(parsed)
    return apply_learning(parsed, adjustment, min_score=min_score)


async def _batches(jobs: Sequence[Mapping[str, Any]], size: int) -> list[list[Mapping[str, Any]]]:
    """Jobs that can share a request, at most ``size`` together; the rest alone."""

    if size <= 1 or len(jobs) <= 1:
        return [[job] for job in jobs]
    alone: list[list[Mapping[str, Any]]] = []
    shared: dict[tuple[Any, ...], list[Mapping[str, Any]]] = {}
    for job in jobs:
        source = await rel_repo.get_document(int(job["source_document_id"]))
        target = await rel_repo.get_document(int(job["target_document_id"]))
        if not source or not target or await rel_repo.relationship_current(int(source["id"]), int(target["id"])):
            alone.append([job])
        else:
            shared.setdefault(_batch_key(source, target), []).append(job)
    return [group[start:start + size] for group in shared.values() for start in range(0, len(group), size)] + alone


async def evaluate_next_batch(*, limit: int | None = None) -> int:
    settings = get_settings()
    if not settings.enable_background_relationships or not rag_available():
        return 0
    if await rel_repo.matching_paused() or _evaluator_in_backoff():
        return 0
    evaluator_module = await modules_service.get_module("ollama", redact=False)
    if not evaluator_module or not evaluator_module.get("enabled"):
        _set_evaluator_disabled()
        return 0
    _clear_evaluator_disabled()
    evaluator_settings = evaluator_module.get("settings")
    configured_model = (
        str(evaluator_settings.get("model") or "").strip()
        if isinstance(evaluator_settings, Mapping)
        else ""
    )
    evaluation_model = settings.rag_relationship_model.strip() or configured_model
    jobs = await rel_repo.claim_jobs(limit or settings.rag_relationship_batch_size)
    processed = 0
    semaphore = asyncio.Semaphore(max(1, int(settings.rag_relationship_max_concurrent)))

    async def _one(job: Mapping[str, Any], answer: Mapping[str, Any] | None = None) -> None:
        nonlocal processed
        claim_token = str(job["claim_token"])
        if _evaluator_in_backoff():
            await rel_repo.reset_queue_item(
                int(job["id"]),
                claim_token,
                "Relationship evaluator unavailable: backoff active",
            )
            return
        started = time.perf_counter()
        heartbeat_stop = asyncio.Event()

        async def _heartbeat() -> None:
            interval = max(5.0, settings.rag_relationship_lease_seconds / 3)
            while not heartbeat_stop.is_set():
                try:
                    await asyncio.wait_for(heartbeat_stop.wait(), timeout=interval)
                except asyncio.TimeoutError:
                    if not await rel_repo.heartbeat_queue_item(
                        int(job["id"]), claim_token
                    ):
                        return

        heartbeat_task = asyncio.create_task(_heartbeat())
        try:
            source = await rel_repo.get_document_with_content(
                int(job["source_document_id"])
            )
            target = await rel_repo.get_document_with_content(
                int(job["target_document_id"])
            )
            if not source or not target:
                raise RuntimeError("Source or target document no longer exists")
            if await rel_repo.relationship_current(
                int(source["id"]), int(target["id"])
            ):
                await rel_repo.complete_queue_item(
                    int(job["id"]), "SKIPPED", claim_token
                )
                return
            token_budget = settings.rag_relationship_max_context_tokens
            response: Any = None
            # A pair that overflows the context is retried once with half
            # the document budget before the job is failed on its own;
            # it must not pause the evaluator for every other pair.
            for attempt in range(2 if answer is None else 0):
                evaluation_payload = _evaluation_payload(
                    _prompt(source, target, token_budget=token_budget),
                    settings.rag_relationship_model,
                    max_tokens=settings.rag_relationship_max_output_tokens,
                )
                response = await modules_service.trigger_module(
                    "ollama", evaluation_payload, background=False
                )
                if not _relationship_context_exceeded(response):
                    break
                if attempt == 0:
                    token_budget = max(500, token_budget // 2)
                    continue
                raise RelationshipContextExceeded(
                    "Relationship evaluator context size exceeded; lower "
                    "RAG_RELATIONSHIP_MAX_CONTEXT_TOKENS or "
                    "RAG_RELATIONSHIP_MAX_OUTPUT_TOKENS, or increase the "
                    "model server's per-slot context size"
                )
            if answer is None:
                unavailable_reason = _relationship_evaluator_unavailable_reason(
                    response
                )
                if unavailable_reason:
                    raise RelationshipEvaluatorUnavailable(unavailable_reason)
                raw = _relationship_response_payload(response)
                parsed = parse_relationship_response(
                    raw, min_score=settings.rag_relationship_min_score
                )
            else:
                parsed = dict(answer)
            parsed = await _learned_evaluation(
                source, target, parsed, min_score=settings.rag_relationship_min_score
            )
            if not await rel_repo.heartbeat_queue_item(int(job["id"]), claim_token):
                return
            await rel_repo.store_relationship(
                int(source["id"]),
                int(target["id"]),
                parsed,
                evaluated_model=evaluation_model,
                source_hash=str(source.get("content_hash") or ""),
                target_hash=str(target.get("content_hash") or ""),
                duration_ms=int((time.perf_counter() - started) * 1000),
            )
            if parsed["match_status"] == MatchStatus.MATCH.value:
                await rel_repo.record_candidate_match(
                    int(source["id"]), int(target["id"])
                )
            if await rel_repo.complete_queue_item(
                int(job["id"]), "COMPLETED", claim_token
            ):
                processed += 1
        except RelationshipEvaluatorUnavailable as exc:
            reason = str(exc) or "module did not complete"
            _set_evaluator_backoff(reason)
            await rel_repo.reset_queue_item(
                int(job["id"]),
                claim_token,
                f"Relationship evaluator unavailable: {reason}",
            )
        except Exception as exc:
            await rel_repo.fail_queue_item(
                int(job["id"]), claim_token, str(exc), max_retries=5
            )
            logger.warning("RAG relationship job failed: {}", exc)
        finally:
            heartbeat_stop.set()
            await heartbeat_task

    async def _keep_claims(claimed: Sequence[Mapping[str, Any]]) -> None:
        while True:
            await asyncio.sleep(max(5.0, settings.rag_relationship_lease_seconds / 3))
            for job in claimed:
                await rel_repo.heartbeat_queue_item(int(job["id"]), str(job["claim_token"]))

    async def _together(
        group: Sequence[tuple[Mapping[str, Any], Mapping[str, Any], Mapping[str, Any]]],
    ) -> dict[int, dict[str, Any]]:
        """Answers by job id from one request; missing ones are asked for singly."""

        ordered = [_evaluation_document_order(source, target) for _job, source, target in group]
        payload = _evaluation_payload(
            _batch_prompt(
                ordered[0][0], [other for _anchor, other in ordered],
                token_budget=settings.rag_relationship_max_context_tokens,
            ),
            settings.rag_relationship_model,
            max_tokens=settings.rag_relationship_max_output_tokens * len(group),
        )
        keeper = asyncio.create_task(_keep_claims([job for job, _source, _target in group]))
        try:
            response = await modules_service.trigger_module("ollama", payload, background=False)
        except Exception as exc:
            logger.warning("RAG relationship group request failed: {}", exc)
            return {}
        finally:
            keeper.cancel()
        reason = _relationship_evaluator_unavailable_reason(response)
        if reason:
            if not _relationship_context_exceeded(response):
                _set_evaluator_backoff(reason)
            return {}
        found = _parse_batch(
            _relationship_response_payload(response), len(group), min_score=settings.rag_relationship_min_score
        )
        return {int(group[position][0]["id"]): parsed for position, parsed in found.items()}

    async def _group(claimed: Sequence[Mapping[str, Any]]) -> None:
        async with semaphore:
            answers: dict[int, dict[str, Any]] = {}
            if len(claimed) > 1 and not _evaluator_in_backoff():
                loaded = [
                    (
                        job,
                        await rel_repo.get_document_with_content(int(job["source_document_id"])),
                        await rel_repo.get_document_with_content(int(job["target_document_id"])),
                    )
                    for job in claimed
                ]
                loaded = [entry for entry in loaded if entry[1] and entry[2]]
                if len(loaded) > 1:
                    answers = await _together(loaded)
            for job in claimed:
                await _one(job, answers.get(int(job["id"])))

    await asyncio.gather(*(_group(group) for group in await _batches(jobs, settings.rag_relationship_pairs_per_request)))
    return processed


async def relationship_worker(stop_event: asyncio.Event) -> None:
    settings = get_settings()
    while not stop_event.is_set():
        processed = await evaluate_next_batch()
        if not processed:
            await asyncio.sleep(
                max(0.1, settings.rag_relationship_idle_delay_ms / 1000)
            )


async def load_evidence_for_document(
    document_id: int, *, limit: int = 12
) -> list[dict[str, Any]]:
    rows = await rel_repo.list_relationship_evidence(document_id, limit=limit)
    return sorted(
        rows,
        key=lambda r: (
            _MATCH_ORDER.get(str(r.get("relationship_type")), 99),
            -float(r.get("relevance_score") or 0),
        ),
    )


_KB_REVIEW_EXAMPLE_TICKETS = 5


async def kb_articles_needing_update(
    *, threshold: int | None = None
) -> dict[int, dict[str, Any]]:
    """Flag KB articles that keep supporting tickets someone else had to fix.

    An article that the relationship graph repeatedly links to tickets as
    SUPPORTING, while each of those tickets has a DIRECT_MATCH with a different
    document, was relevant but did not resolve the issue. That usually means
    the article is incomplete or out of date. Returns a mapping of article id
    to ``{"ticket_count", "tickets"}`` for articles at or above the threshold.
    """
    if not rag_available():
        return {}
    minimum = int(threshold or get_settings().rag_kb_review_supporting_threshold)
    try:
        rows = await rel_repo.list_kb_supporting_on_tickets_fixed_elsewhere()
    except Exception as exc:  # pragma: no cover - defensive for partial installs
        logger.warning("KB review signal from relationship graph unavailable: {}", exc)
        return {}
    grouped: dict[int, dict[str, Any]] = {}
    for row in rows:
        try:
            article_id = int(row.get("article_id"))
        except (TypeError, ValueError):
            continue
        entry = grouped.setdefault(article_id, {"ticket_ids": set(), "tickets": []})
        ticket_id = str(row.get("ticket_id") or "")
        if not ticket_id or ticket_id in entry["ticket_ids"]:
            continue
        entry["ticket_ids"].add(ticket_id)
        if len(entry["tickets"]) < _KB_REVIEW_EXAMPLE_TICKETS:
            entry["tickets"].append(
                {"id": ticket_id, "title": str(row.get("ticket_title") or "")}
            )
    return {
        article_id: {"ticket_count": len(entry["ticket_ids"]), "tickets": entry["tickets"]}
        for article_id, entry in grouped.items()
        if len(entry["ticket_ids"]) >= minimum
    }
