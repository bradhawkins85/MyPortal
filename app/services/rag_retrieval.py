from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
import time
from array import array
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Collection, Mapping, Sequence

import httpx

from app.services.monitored_http import monitored_client

from app.core.config import get_settings
from app.core.logging import log_info, log_warning
from app.repositories import company_memberships as membership_repo
from app.repositories import matrix_ai_tag_synonyms as synonyms_repo
from app.repositories import rag_index as rag_repo
from app.repositories import rag_vector_index
from app.services import ai_learning, company_access, llm_usage
from app.services.ai_prompt_security import UntrustedRecord, build_prompt
from app.services.rag_index import (
    cosine_similarity,
    embed_query,
    embedding_model,
    is_staff_only_passage,
    tokenise,
)
from app.services.rag_permissions import can_access_current_candidate
from app.services.agent_sources import SOURCE_TYPE_CAPS, SOURCE_WEIGHTS

_EMAIL_RE = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.IGNORECASE)
_ID_RE = re.compile(r"(?:#\d{3,}|\b\d{4,}\b|\b[A-Z]{2,}\d{2,}\b)", re.IGNORECASE)
_HOST_RE = re.compile(r"\b(?:[a-z0-9-]+\.)+[a-z]{2,}\b", re.IGNORECASE)
_NAME_RE = re.compile(r"\b[A-Z][a-z]+(?:\s+[A-Z][a-z]+)+\b")
_SOURCE_THRESHOLDS = {
    "knowledge_base": 0.30,
    "chats": 0.28,
    "tickets": 0.28,
    "products": 0.25,
    "best_practices": 0.25,
    "assets": 0.28,
}
_SOURCE_WEIGHTS = SOURCE_WEIGHTS
_SOURCE_LIMITS = SOURCE_TYPE_CAPS
_DUPLICATE_SIMILARITY_THRESHOLD = 0.94
_PRODUCT_TERMS = {
    "product",
    "sku",
    "price",
    "buy",
    "purchase",
    "compatible",
    "vendor",
    "model",
}


@dataclass(slots=True)
class QueryProfile:
    original: str
    cleaned: str
    expanded: str
    tokens: list[str]
    entities: dict[str, list[str]]
    intents: list[str]


def _loads(value: Any, fallback: Any) -> Any:
    if not value:
        return fallback
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(str(value))
    except json.JSONDecodeError:
        return fallback


def _tokens(text: str) -> list[str]:
    return tokenise(text)


def _extract_entities(query: str) -> dict[str, list[str]]:
    entities = {
        "emails": _EMAIL_RE.findall(query),
        "ids": _ID_RE.findall(query),
        "hostnames": [h for h in _HOST_RE.findall(query) if "@" not in h],
        "names": _NAME_RE.findall(query),
    }
    return {
        key: sorted(set(values), key=str.casefold)
        for key, values in entities.items()
        if values
    }


def _classify_intents(
    tokens: Sequence[str], entities: Mapping[str, Sequence[str]]
) -> list[str]:
    token_set = set(tokens)
    intents: list[str] = []
    if entities.get("ids") or {"ticket", "support", "issue"} & token_set:
        intents.append("Support Ticket")
    if {"chat", "message"} & token_set or entities.get("names"):
        intents.append("Chat")
    if _PRODUCT_TERMS & token_set:
        intents.append("Product Lookup")
    if {"asset", "hostname", "serial"} & token_set or entities.get("hostnames"):
        intents.append("Asset")
    if {"kb", "article", "guide", "howto", "knowledge"} & token_set:
        intents.append("Knowledge Base")
    if {"best", "practice", "secure", "policy"} & token_set:
        intents.append("Best Practice")
    return intents or ["Mixed"]


def _expansions(tokens: Sequence[str], synonyms: Sequence[Sequence[str]]) -> list[str]:
    """Return the other terms of each synonym group the question mentions."""

    question = f" {' '.join(tokens)} "
    found: list[str] = []
    for group in synonyms:
        terms = [" ".join(_tokens(str(term))) for term in group]
        if any(term and f" {term} " in question for term in terms):
            found.extend(term for term in terms if term and f" {term} " not in question)
    return found


async def _load_synonyms() -> list[list[str]]:
    """Synonym groups an admin maintains for the AI chat assistant."""

    if not bool(get_settings().rag_query_expansion):
        return []
    try:
        return [group["terms"] for group in await synonyms_repo.list_groups()]
    except Exception as exc:  # noqa: BLE001 - synonyms only widen a search
        log_warning("Could not load search synonyms", error=type(exc).__name__)
        return []


def _profile_query(
    query: str, synonyms: Sequence[Sequence[str]] = ()
) -> QueryProfile:
    settings = get_settings()
    entities = _extract_entities(query) if bool(settings.rag_entity_extraction) else {}
    tokens = _tokens(query)
    expansions = _expansions(tokens, synonyms) if settings.rag_query_expansion else []
    cleaned = " ".join(dict.fromkeys(tokens))
    expanded = " ".join(
        part for part in (cleaned, " ".join(dict.fromkeys(expansions))) if part
    ).strip()
    return QueryProfile(
        query,
        cleaned or query,
        expanded or query,
        tokens,
        entities,
        _classify_intents(tokens, entities),
    )


def _embedding_query(profile: QueryProfile) -> str:
    """The text to embed for a search.

    Embedding models are trained on natural questions, so they get the question
    as asked. The built-in word matching works better with the expanded terms.
    """

    if get_settings().rag_embedding_provider.strip().lower() == "lexical":
        return profile.expanded
    return profile.original


@dataclass(slots=True)
class _Passage:
    """One indexed passage, parsed once and reused by later searches."""

    fingerprint: int
    embedding: array | None
    # Tokens padded so that counting " term " never misses neighbouring repeats.
    terms: str
    length: int
    haystack: str
    metadata: dict[str, Any]


# Cleaning and splitting text dominates search time without a vector index.
_PASSAGE_CACHE_SIZE = 20_000
_PASSAGE_CACHE_SECONDS = 3600.0
_passages: dict[int, _Passage] = {}
_passages_loaded = {"since": 0.0}


def clear_passage_cache() -> None:
    _passages.clear()


def _json_text(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, default=str)


def _passage(row: Mapping[str, Any]) -> _Passage:
    chunk_id = int(row.get("chunk_id") or 0)
    fingerprint = hash(
        (
            *(str(row.get(k) or "") for k in ("title", "source_id", "chunk_text", "source_type")),
            _json_text(row.get("metadata_json")),
            _json_text(row.get("embedding_json")),
        )
    )
    cached = _passages.get(chunk_id)
    if cached is not None and cached.fingerprint == fingerprint:
        return cached
    metadata = _loads(row.get("metadata_json"), {}) or {}
    haystack = _haystack(row, metadata)
    tokens = _tokens(haystack)
    embedding = _loads(row.get("embedding_json"), [])
    passage = _Passage(
        fingerprint,
        array("f", embedding) if isinstance(embedding, list) else None,
        f" {'  '.join(tokens)} ",
        len(tokens),
        haystack.casefold(),
        metadata if isinstance(metadata, dict) else {},
    )
    # When full, keep what is there: evicting in scan order would empty it each time.
    if chunk_id in _passages or len(_passages) < _PASSAGE_CACHE_SIZE:
        _passages[chunk_id] = passage
    return passage


def _load_passages(rows: Sequence[Mapping[str, Any]]) -> dict[int, _Passage]:
    now = time.monotonic()
    if now - _passages_loaded["since"] > _PASSAGE_CACHE_SECONDS:
        _passages.clear()
        _passages_loaded["since"] = now
    return {int(row.get("chunk_id") or 0): _passage(row) for row in rows}


def _haystack(row: Mapping[str, Any], metadata: Mapping[str, Any]) -> str:
    metadata_text = (
        json.dumps(metadata, ensure_ascii=False, default=str) if metadata else ""
    )
    return (
        " ".join(
            str(row.get(k) or "")
            for k in ("title", "source_id", "chunk_text", "source_type")
        )
        + " "
        + metadata_text
    )


def _bm25_scores(
    passages: Mapping[int, _Passage], query_terms: Sequence[str]
) -> dict[int, float]:
    if not passages or not query_terms:
        return {}
    avgdl = sum(p.length for p in passages.values()) / len(passages)
    counts = {
        term: {key: found for key, p in passages.items() if (found := p.terms.count(f" {term} "))}
        for term in set(query_terms)
    }
    scores = dict.fromkeys((key for key, p in passages.items() if p.length), 0.0)
    k1, b = 1.5, 0.75
    for term in query_terms:
        found = counts[term]
        idf = math.log(1 + (len(passages) - len(found) + 0.5) / (len(found) + 0.5))
        for key, freq in found.items():
            length = passages[key].length
            scores[key] += (
                idf
                * (freq * (k1 + 1))
                / (freq + k1 * (1 - b + b * length / max(avgdl, 1)))
            )
    peak = max(scores.values(), default=0.0)
    return {key: (value / peak if peak else 0.0) for key, value in scores.items()}


def _metadata_boost(profile: QueryProfile, passage: _Passage) -> float:
    boost = 0.0
    for values in profile.entities.values():
        for value in values:
            if str(value).casefold() in passage.haystack:
                boost += 0.08
    exact_hits = sum(1 for token in set(profile.tokens) if token in passage.haystack)
    if exact_hits:
        boost += min(0.15, exact_hits * 0.03)
    return min(1.0, boost)


@dataclass(slots=True)
class _Score:
    row: Mapping[str, Any]
    passage: _Passage
    semantic: float
    lexical: float
    metadata: float
    total: float


def _score_rows(
    profile: QueryProfile,
    query_embedding: Sequence[float],
    rows: Sequence[Mapping[str, Any]],
) -> list[_Score]:
    """Score each passage by meaning, words and exact names. CPU-bound."""

    settings = get_settings()
    passages = _load_passages(rows)
    lexical_scores = _bm25_scores(
        passages,
        profile.tokens
        + [t for values in profile.entities.values() for v in values for t in _tokens(v)],
    )
    scores: list[_Score] = []
    for row in rows:
        chunk_id = int(row.get("chunk_id") or 0)
        passage = passages[chunk_id]
        if passage.embedding is None:
            continue
        semantic = max(0.0, cosine_similarity(query_embedding, passage.embedding))
        lexical = lexical_scores.get(chunk_id, 0.0)
        meta = _metadata_boost(profile, passage)
        total = (
            (float(settings.rag_vector_weight) * semantic)
            + (float(settings.rag_bm25_weight) * lexical)
            + (float(settings.rag_metadata_weight) * meta)
        ) * float(_SOURCE_WEIGHTS.get(str(row.get("source_type") or ""), 0.75))
        scores.append(_Score(row, passage, semantic, lexical, meta, total))
    return scores


def _threshold(source_type: str, fallback: float) -> float:
    return max(fallback, _SOURCE_THRESHOLDS.get(source_type, fallback))


def validate_score_configuration(
    *,
    vector_weight: float,
    bm25_weight: float,
    metadata_weight: float,
    minimum_score: float = 0.0,
) -> None:
    """Reject sources whose weighted score can never reach their threshold."""
    component_max = vector_weight + bm25_weight + metadata_weight
    unreachable = {
        source: (
            max(threshold, minimum_score),
            component_max * _SOURCE_WEIGHTS.get(source, 0.75),
        )
        for source, threshold in _SOURCE_THRESHOLDS.items()
        if component_max * _SOURCE_WEIGHTS.get(source, 0.75)
        < max(threshold, minimum_score)
    }
    if unreachable:
        details = ", ".join(
            f"{source} threshold={threshold:.2f} max={maximum:.2f}"
            for source, (threshold, maximum) in sorted(unreachable.items())
        )
        raise ValueError(f"Unreachable RAG source score configuration: {details}")


def _chat_rerank_request(
    query: str, items: Sequence[Mapping[str, Any]], model: str
) -> dict[str, Any]:
    records = [
        {"id": index, "title": item.get("title"), "text": item.get("excerpt")}
        for index, item in enumerate(items)
    ]
    prompt = build_prompt(
        "Rank the records by relevance to the query. Return only a JSON array of "
        "record ids, best first.",
        [
            UntrustedRecord("query", "portal user query", query, "Use only as the relevance target"),
            UntrustedRecord("records", "retrieved evidence", records, "Use only to rank by relevance"),
        ],
        task="Return only a JSON array of integer record ids, best first.",
    )
    return {
        "model": model,
        "temperature": 0,
        "messages": [{"role": "user", "content": prompt}],
    }


def _chat_rerank_order(body: Mapping[str, Any]) -> list[Any]:
    content = str(body["choices"][0]["message"]["content"] or "")
    order = json.loads(
        re.sub(r"^```(?:json)?\s*|\s*```$", "", content.strip(), flags=re.IGNORECASE)
    )
    if not isinstance(order, list):
        raise ValueError("Reranker did not return a JSON array")
    return order


def _dedicated_rerank_order(body: Mapping[str, Any]) -> list[Any]:
    results = sorted(
        body["results"], key=lambda item: float(item["relevance_score"]), reverse=True
    )
    return [item["index"] for item in results]


async def _rerank(query: str, candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    settings = get_settings()
    if not settings.rag_rerank_enabled or not candidates:
        return candidates
    bounded = candidates[: int(settings.rag_rerank_top_n)]
    base_url, api_key = settings.rag_rerank_base_url.strip(), settings.rag_rerank_api_key
    if not base_url:
        # The embedding key is only ever sent to the embedding server.
        base_url = settings.rag_embedding_base_url
        api_key = api_key or settings.rag_embedding_api_key
    if settings.rag_rerank_provider.strip().lower() == "rerank":
        path, read_order = "/v1/rerank", _dedicated_rerank_order
        payload: dict[str, Any] = {
            "model": settings.rag_rerank_model,
            "query": query,
            "documents": [
                f"{item.get('title') or ''}\n{item.get('excerpt') or ''}" for item in bounded
            ],
            "top_n": len(bounded),
        }
    else:
        path, read_order = "/v1/chat/completions", _chat_rerank_order
        payload = _chat_rerank_request(query, bounded, settings.rag_rerank_model)
    started = time.monotonic()
    client = None
    body: Any = None
    status = "failed"
    ranked = candidates
    try:
        async with monitored_client(httpx.AsyncClient, timeout=30.0) as client:
            response = await client.post(
                base_url.rstrip("/") + path,
                headers={"Authorization": f"Bearer {api_key}"} if api_key else {},
                json=payload,
            )
            response.raise_for_status()
            body = response.json()
        order = list(
            dict.fromkeys(
                value
                for value in read_order(body)
                if isinstance(value, int) and 0 <= value < len(bounded)
            )
        )
        order += [index for index in range(len(bounded)) if index not in order]
        ranked = [bounded[index] for index in order] + candidates[len(bounded) :]
        status = "succeeded"
    except (httpx.HTTPError, AttributeError, LookupError, TypeError, ValueError) as exc:
        log_info(
            "RAG reranker unavailable; retaining hybrid ranking", error=type(exc).__name__
        )
    # An unreachable server used nothing; an answer without counts is estimated.
    reported = llm_usage.extract_token_usage(body) if isinstance(body, Mapping) else None
    await llm_usage.record_usage(
        feature="rag_rerank",
        provider=settings.rag_rerank_provider.strip().lower(),
        model=settings.rag_rerank_model,
        status=status,
        usage=reported or (None if status == "succeeded" else (0, 0)),
        prompt=json.dumps(payload, ensure_ascii=False, default=str),
        duration_ms=int((time.monotonic() - started) * 1000),
        webhook_event_id=getattr(client, "webhook_event_id", None),
    )
    return ranked


def _normalised_hash_text(candidate: Mapping[str, Any]) -> str:
    return " ".join(
        _tokens(
            " ".join(
                str(candidate.get(key) or "")
                for key in ("title", "excerpt", "source_id", "url")
            )
        )
    )


def _duplicate_keys(candidate: Mapping[str, Any]) -> set[str]:
    metadata = (
        candidate.get("metadata")
        if isinstance(candidate.get("metadata"), Mapping)
        else {}
    )
    keys: set[str] = set()
    exact_text = str(candidate.get("excerpt") or "").strip()
    normalised = _normalised_hash_text(candidate)
    if exact_text:
        digest = hashlib.sha256(exact_text.encode("utf-8")).hexdigest()
        keys.add(f"exact:{digest}")
    if normalised:
        digest = hashlib.sha256(normalised.encode("utf-8")).hexdigest()
        keys.add(f"normalised:{digest}")
    url = str(candidate.get("url") or metadata.get("url") or "").strip().casefold()
    if url:
        keys.add(f"url:{url}")
    linked_ticket_id = (
        metadata.get("linked_ticket_id")
        or metadata.get("ticket_id")
        or candidate.get("linked_ticket_id")
    )
    if linked_ticket_id:
        keys.add(f"ticket:{linked_ticket_id}")
    slug = (
        str(metadata.get("slug") or metadata.get("canonical_slug") or "")
        .strip()
        .casefold()
    )
    if slug:
        keys.add(f"slug:{slug}")
    return keys


def _candidate_embedding(candidate: Mapping[str, Any]) -> list[float]:
    embedding = candidate.get("_embedding")
    if not isinstance(embedding, list):
        return []
    try:
        return [float(v) for v in embedding]
    except (TypeError, ValueError):
        return []


def _group_duplicate_candidates(
    candidates: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Return primary evidence with duplicate references grouped under it."""

    grouped: list[dict[str, Any]] = []
    keys_by_primary: list[set[str]] = []
    for candidate in candidates:
        item = dict(candidate)
        item_keys = _duplicate_keys(item)
        item_embedding = _candidate_embedding(item)
        duplicate_index: int | None = None
        for idx, primary in enumerate(grouped):
            if item_keys and item_keys & keys_by_primary[idx]:
                duplicate_index = idx
                break
            primary_embedding = _candidate_embedding(primary)
            if item_embedding and primary_embedding:
                if (
                    cosine_similarity(item_embedding, primary_embedding)
                    > _DUPLICATE_SIMILARITY_THRESHOLD
                ):
                    duplicate_index = idx
                    break
        if duplicate_index is None:
            item["duplicates"] = []
            item["duplicate_count"] = 0
            grouped.append(item)
            keys_by_primary.append(set(item_keys))
            continue
        duplicate_ref = {
            "document_id": item.get("document_id"),
            "chunk_id": item.get("chunk_id"),
            "source_type": item.get("source_type"),
            "source_id": item.get("source_id"),
            "title": item.get("title"),
            "url": item.get("url"),
            "score": item.get("score"),
        }
        grouped[duplicate_index].setdefault("duplicates", []).append(duplicate_ref)
        grouped[duplicate_index]["duplicate_count"] = len(
            grouped[duplicate_index].get("duplicates") or []
        )
        keys_by_primary[duplicate_index].update(item_keys)
    for item in grouped:
        item.pop("_embedding", None)
    return grouped


async def is_staff(user: Mapping[str, Any]) -> bool:
    """Whether technician-only passages may be shown; unknown means no."""

    if user.get("is_super_admin"):
        return True
    try:
        return await membership_repo.user_has_permission_in_any_company(
            int(user.get("id") or 0), "helpdesk.technician"
        )
    except Exception as exc:  # noqa: BLE001 - fail closed
        log_warning("Could not check technician access for search", error=type(exc).__name__)
        return False


async def _authorise_rows(
    rows: Sequence[Mapping[str, Any]],
    *,
    user: Mapping[str, Any],
    memberships: Sequence[Mapping[str, Any]],
    cache: dict[tuple[str, str], bool],
    staff: bool,
) -> list[Mapping[str, Any]]:
    authorised: list[Mapping[str, Any]] = []
    for row in rows:
        if not staff and is_staff_only_passage(row.get("chunk_text")):
            continue
        candidate = {
            "permission_scope": _loads(row.get("permission_scope_json"), {}),
            "company_id": row.get("company_id"),
            "source_type": row.get("source_type"),
            "source_id": row.get("source_id"),
        }
        if await can_access_current_candidate(
            candidate, user=user, memberships=memberships, cache=cache,
        ):
            authorised.append(row)
    return authorised


async def _prefiltered_source_rows(
    source_type: str,
    *,
    profile: QueryProfile,
    query_embedding: Sequence[float],
    user: Mapping[str, Any],
    memberships: Sequence[Mapping[str, Any]],
    cache: dict[tuple[str, str], bool],
    staff: bool,
) -> list[Mapping[str, Any]]:
    """Fetch the nearest and best full-text chunks for one source type.

    Authorisation runs on every fetched row, exactly as on the full scan. When
    most of the nearest chunks belong to other tenants, the vector page is
    widened until enough authorised rows exist or the active chunk limit is
    reached, so a narrowly scoped user still gets a full candidate pool.
    """
    settings = get_settings()
    top_k = int(settings.rag_prefilter_top_k)
    scan_limit = max(top_k, int(settings.rag_active_chunk_limit))
    wanted = max(25, top_k // 4)
    model = embedding_model()
    seen: set[int] = set()
    authorised: list[Mapping[str, Any]] = []
    lexical_ids = await rag_vector_index.lexical_chunk_ids(
        source_type, profile.expanded, limit=top_k
    )
    offset, page = 0, top_k
    while True:
        vector_ids = await rag_vector_index.nearest_chunk_ids(
            source_type, query_embedding, limit=page, offset=offset
        )
        ids = [i for i in vector_ids + lexical_ids if i not in seen]
        lexical_ids = []
        seen.update(ids)
        if ids:
            rows = await rag_repo.list_active_chunks_by_ids(
                embedding_model=model, chunk_ids=ids
            )
            authorised.extend(
                await _authorise_rows(
                    rows, user=user, memberships=memberships, cache=cache, staff=staff
                )
            )
        offset += page
        if len(authorised) >= wanted or len(vector_ids) < page or offset >= scan_limit:
            return authorised
        page = min(page * 2, scan_limit - offset)


async def _load_authorised_rows(
    source_types: Sequence[str],
    *,
    profile: QueryProfile,
    query_embedding: Sequence[float],
    user: Mapping[str, Any],
    memberships: Sequence[Mapping[str, Any]],
) -> list[Mapping[str, Any]]:
    """Return the authorised chunk rows that hybrid scoring will consider.

    This must precede metadata parsing, lexical matching, scoring and
    reranking: inaccessible text must not affect either evidence or another
    result's rank. With a ready vector index only the top-K nearest and
    full-text matches per source are loaded; otherwise every active chunk up to
    ``RAG_ACTIVE_CHUNK_LIMIT`` is scored, as before.
    """
    staff = await is_staff(user)
    if await rag_vector_index.prefilter_ready():
        cache: dict[tuple[str, str], bool] = {}
        try:
            rows: list[Mapping[str, Any]] = []
            for source_type in source_types:
                rows.extend(
                    await _prefiltered_source_rows(
                        source_type,
                        profile=profile,
                        query_embedding=query_embedding,
                        user=user,
                        memberships=memberships,
                        cache=cache,
                        staff=staff,
                    )
                )
            return rows
        except Exception as exc:  # noqa: BLE001 - fall back to the full scan
            log_warning("RAG vector pre-filter failed; scoring all chunks", error=str(exc))
    scanned: list[Mapping[str, Any]] = []
    active_chunk_limit = int(get_settings().rag_active_chunk_limit)
    for source_type in source_types:
        scanned.extend(
            await rag_repo.list_active_chunks(
                embedding_model=embedding_model(),
                source_types=[source_type],
                limit=active_chunk_limit,
            )
        )
    return await _authorise_rows(
        scanned, user=user, memberships=memberships, cache={}, staff=staff
    )


async def rank_by_meaning(
    query: str, source_type: str, allowed_ids: Collection[str], *, min_similarity: float
) -> list[str]:
    """Rank records the caller already authorised by how close they are in meaning.

    Returns the ids of matching records, best first. The built-in word matching
    adds nothing to a caller's own keyword search, so it returns no records.
    """

    settings = get_settings()
    if settings.rag_embedding_provider.strip().lower() == "lexical" or not allowed_ids:
        return []
    profile = _profile_query(query, await _load_synonyms())
    query_embedding = await embed_query(_embedding_query(profile))
    rows = [
        row
        for row in await rag_repo.list_active_chunks(
            embedding_model=embedding_model(),
            source_types=[source_type],
            limit=int(settings.rag_active_chunk_limit),
        )
        if str(row.get("source_id")) in allowed_ids
    ]
    lessons = await ai_learning.lessons_or_empty()
    now = datetime.now(timezone.utc)
    best: dict[str, float] = {}
    for score in await asyncio.to_thread(_score_rows, profile, query_embedding, rows):
        source_id = str(score.row.get("source_id"))
        adjustment = ai_learning.link_adjustment(
            lessons.get((source_type, source_id), ()), query_embedding, now=now
        )
        if score.semantic + adjustment < min_similarity:
            continue
        best[source_id] = max(best.get(source_id, 0.0), score.total + adjustment)
    return sorted(best, key=lambda source_id: best[source_id], reverse=True)


async def retrieve_candidates(
    query: str,
    user: Mapping[str, Any],
    *,
    active_company_id: int | None = None,
    memberships: Sequence[Mapping[str, Any]] | None = None,
    source_filters: Sequence[str] | None = None,
    limit: int | None = None,
    min_score: float | None = None,
    rerank: bool = True,
) -> list[dict[str, Any]]:
    query_text = (query or "").strip()
    if not query_text:
        return []
    settings = get_settings()
    profile = _profile_query(query_text, await _load_synonyms())
    requested_source_types = list(source_filters or SOURCE_TYPE_CAPS.keys())
    cap_total = sum(
        SOURCE_TYPE_CAPS.get(source_type, 3) for source_type in requested_source_types
    )
    configured_limit = int(limit if limit is not None else settings.rag_candidate_limit)
    resolved_limit = (
        configured_limit if limit is not None else max(configured_limit, cap_total)
    )
    resolved_min_score = float(
        min_score if min_score is not None else settings.rag_min_score
    )
    resolved_memberships = list(
        memberships or []
    ) or await company_access.list_accessible_companies(user)
    validate_score_configuration(
        vector_weight=float(settings.rag_vector_weight),
        bm25_weight=float(settings.rag_bm25_weight),
        metadata_weight=float(settings.rag_metadata_weight),
        minimum_score=resolved_min_score,
    )
    query_embedding = await embed_query(_embedding_query(profile))
    rows = await _load_authorised_rows(
        requested_source_types,
        profile=profile,
        query_embedding=query_embedding,
        user=user,
        memberships=resolved_memberships,
    )
    # Off the event loop: a large index takes long enough to delay other requests.
    scores = await asyncio.to_thread(_score_rows, profile, query_embedding, rows)
    # Technician 👍/👎 on linked items, applied to similar queries/tickets.
    link_lessons = await ai_learning.lessons_or_empty()
    learned_at = datetime.now(timezone.utc)
    candidates_by_doc: dict[int, dict[str, Any]] = {}
    discarded = 0
    per_source_counts: defaultdict[str, int] = defaultdict(int)
    for score in scores:
        row, final = score.row, score.total
        source_type = str(row.get("source_type") or "")
        learning_adjustment = 0.0
        lessons = link_lessons.get((source_type, str(row.get("source_id")))) if link_lessons else None
        if lessons:
            learning_adjustment = ai_learning.link_adjustment(lessons, query_embedding, now=learned_at)
            final += learning_adjustment
        if final < _threshold(source_type, resolved_min_score):
            discarded += 1
            continue
        # Prefer evidence from the active company. The penalty is applied after
        # the threshold check so accessible cross-company evidence is demoted,
        # never discarded, and before the score is stored so it affects ranking.
        if active_company_id and row.get("company_id") not in (None, active_company_id):
            final *= 0.95
        candidate = {
            "document_id": row.get("document_id"),
            "chunk_id": int(row.get("chunk_id") or 0),
            "source_type": source_type,
            "source_id": row.get("source_id"),
            "company_id": row.get("company_id"),
            "title": row.get("title"),
            "url": row.get("url"),
            "excerpt": row.get("chunk_text"),
            "score": round(final, 4),
            "semantic_score": round(score.semantic, 4),
            "bm25_score": round(score.lexical, 4),
            "metadata_score": round(score.metadata, 4),
            "learning_adjustment": learning_adjustment,
            "permission_scope": _loads(row.get("permission_scope_json"), {}),
            "metadata": score.passage.metadata,
            "entities": profile.entities,
            "intents": profile.intents,
            "_embedding": list(score.passage.embedding or ()),
        }
        doc_id = int(row.get("document_id") or 0)
        if (
            doc_id not in candidates_by_doc
            or final > candidates_by_doc[doc_id]["score"]
        ):
            candidates_by_doc[doc_id] = candidate
    candidates = sorted(
        candidates_by_doc.values(), key=lambda item: item["score"], reverse=True
    )
    diverse: list[dict[str, Any]] = []
    for candidate in candidates:
        st = candidate.get("source_type") or ""
        if per_source_counts[st] >= _SOURCE_LIMITS.get(st, 3):
            continue
        per_source_counts[st] += 1
        diverse.append(candidate)
        if len(diverse) >= max(1, resolved_limit):
            break
    diverse = _group_duplicate_candidates(diverse)
    if rerank:
        diverse = await _rerank(query_text, diverse)
    log_info(
        "RAG hybrid retrieval completed",
        intents=profile.intents,
        candidates_sent=len(diverse),
        discarded=discarded,
    )
    return diverse
