from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

import httpx

from app.services.monitored_http import monitored_client

from app.core.config import get_settings
from app.core.logging import log_info, log_warning
from app.repositories import company_memberships as membership_repo
from app.repositories import rag_index as rag_repo
from app.repositories import rag_vector_index
from app.services import ai_learning, company_access
from app.services.ai_prompt_security import UntrustedRecord, build_prompt
from app.services.rag_index import (
    cosine_similarity,
    embed_text,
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
_QUERY_EXPANSIONS = {
    "cmos": (
        "cmos battery",
        "rtc battery",
        "cr2032",
        "bios battery",
        "motherboard battery",
    ),
    "trello": ("task", "board", "card"),
    "ebay": ("listing", "seller", "purchase"),
    "smartcard": ("smart card", "smartcard-inline"),
}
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
        "products": [],
    }
    lowered = query.casefold()
    for phrase in (
        "cmos battery",
        "thinkcentre",
        "thinkpad",
        "trello",
        "ebay",
        "smartcard",
        "smartcard-inline",
    ):
        if phrase in lowered:
            entities["products"].append(phrase)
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
    if {"chat", "message", "trello", "card", "board"} & token_set or entities.get(
        "names"
    ):
        intents.append("Chat")
    if _PRODUCT_TERMS & token_set or entities.get("products"):
        intents.append("Product Lookup")
    if {"asset", "hostname", "serial"} & token_set or entities.get("hostnames"):
        intents.append("Asset")
    if {"kb", "article", "guide", "howto", "knowledge"} & token_set:
        intents.append("Knowledge Base")
    if {"best", "practice", "secure", "policy"} & token_set:
        intents.append("Best Practice")
    return intents or ["Mixed"]


def _profile_query(query: str) -> QueryProfile:
    settings = get_settings()
    entities = _extract_entities(query) if bool(settings.rag_entity_extraction) else {}
    tokens = _tokens(query)
    expansions: list[str] = []
    if not bool(settings.rag_query_expansion):
        expansions = []
    else:
        for token in tokens:
            expansions.extend(_QUERY_EXPANSIONS.get(token, ()))
        for phrase in entities.get("products", []):
            for token in phrase.split():
                expansions.extend(_QUERY_EXPANSIONS.get(token.casefold(), ()))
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
    rows: Sequence[Mapping[str, Any]],
    query_terms: Sequence[str],
    metadatas: Mapping[int, Mapping[str, Any]],
) -> dict[int, float]:
    if not rows or not query_terms:
        return {}
    docs: dict[int, list[str]] = {}
    for row in rows:
        key = int(row.get("chunk_id") or 0)
        docs[key] = _tokens(_haystack(row, metadatas.get(key, {})))
    avgdl = sum(len(v) for v in docs.values()) / max(1, len(docs))
    df = Counter(
        term for term in set(query_terms) for doc in docs.values() if term in doc
    )
    scores: dict[int, float] = {}
    k1, b = 1.5, 0.75
    for key, doc_terms in docs.items():
        if not doc_terms:
            continue
        counts = Counter(doc_terms)
        raw = 0.0
        for term in query_terms:
            freq = counts.get(term, 0)
            if not freq:
                continue
            idf = math.log(1 + (len(docs) - df[term] + 0.5) / (df[term] + 0.5))
            raw += (
                idf
                * (freq * (k1 + 1))
                / (freq + k1 * (1 - b + b * len(doc_terms) / max(avgdl, 1)))
            )
        scores[key] = raw
    peak = max(scores.values(), default=0.0)
    return {key: (value / peak if peak else 0.0) for key, value in scores.items()}


def _metadata_boost(
    profile: QueryProfile, row: Mapping[str, Any], metadata: Mapping[str, Any]
) -> float:
    haystack = _haystack(row, metadata).casefold()
    boost = 0.0
    for values in profile.entities.values():
        for value in values:
            if str(value).casefold() in haystack:
                boost += 0.08
    exact_hits = sum(1 for token in set(profile.tokens) if token in haystack)
    if exact_hits:
        boost += min(0.15, exact_hits * 0.03)
    return min(1.0, boost)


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


async def _rerank(query: str, candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    settings = get_settings()
    if not settings.rag_rerank_enabled or not candidates:
        return candidates
    bounded = candidates[: int(settings.rag_rerank_top_n)]
    records = [
        {"id": index, "title": item.get("title"), "text": item.get("excerpt")}
        for index, item in enumerate(bounded)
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
    settings_headers = {}
    if settings.rag_embedding_api_key:
        settings_headers["Authorization"] = f"Bearer {settings.rag_embedding_api_key}"
    try:
        async with monitored_client(httpx.AsyncClient, timeout=30.0) as client:
            response = await client.post(
                settings.rag_embedding_base_url.rstrip("/") + "/v1/chat/completions",
                headers=settings_headers,
                json={
                    "model": settings.rag_rerank_model,
                    "temperature": 0,
                    "messages": [{"role": "user", "content": prompt}],
                },
            )
            response.raise_for_status()
            content = str(response.json()["choices"][0]["message"]["content"] or "")
            order = json.loads(
                re.sub(r"^```(?:json)?\s*|\s*```$", "", content.strip(), flags=re.IGNORECASE)
            )
            if not isinstance(order, list):
                raise ValueError("Reranker did not return a JSON array")
        valid = [
            int(value)
            for value in order
            if isinstance(value, int) and 0 <= value < len(bounded)
        ]
        valid = list(dict.fromkeys(valid))
        ranked = [bounded[index] for index in valid]
        ranked.extend(item for index, item in enumerate(bounded) if index not in valid)
        return ranked + candidates[len(bounded) :]
    except (
        httpx.HTTPError,
        KeyError,
        IndexError,
        TypeError,
        ValueError,
        json.JSONDecodeError,
    ):
        log_info("RAG reranker unavailable; retaining hybrid ranking")
        return candidates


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
        return await membership_repo.user_has_permission(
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
    profile = _profile_query(query_text)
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
    query_embedding = await embed_text(profile.expanded)
    rows = await _load_authorised_rows(
        requested_source_types,
        profile=profile,
        query_embedding=query_embedding,
        user=user,
        memberships=resolved_memberships,
    )
    metadata_by_chunk = {
        int(r.get("chunk_id") or 0): (_loads(r.get("metadata_json"), {}) or {})
        for r in rows
    }
    bm25 = _bm25_scores(
        rows,
        profile.tokens
        + [
            t
            for values in profile.entities.values()
            for v in values
            for t in _tokens(v)
        ],
        metadata_by_chunk,
    )
    # Technician 👍/👎 on linked items, applied to similar queries/tickets.
    link_lessons = await ai_learning.lessons_or_empty()
    learned_at = datetime.now(timezone.utc)
    candidates_by_doc: dict[int, dict[str, Any]] = {}
    discarded = 0
    per_source_counts: defaultdict[str, int] = defaultdict(int)
    for row in rows:
        chunk_id = int(row.get("chunk_id") or 0)
        metadata = metadata_by_chunk.get(chunk_id, {})
        embedding = _loads(row.get("embedding_json"), [])
        if not isinstance(embedding, list):
            continue
        semantic = max(
            0.0, cosine_similarity(query_embedding, [float(v) for v in embedding])
        )
        lexical = bm25.get(chunk_id, 0.0)
        meta = _metadata_boost(profile, row, metadata)
        source_type = str(row.get("source_type") or "")
        final = (
            (float(settings.rag_vector_weight) * semantic)
            + (float(settings.rag_bm25_weight) * lexical)
            + (float(settings.rag_metadata_weight) * meta)
        ) * float(_SOURCE_WEIGHTS.get(source_type, 0.75))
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
            "chunk_id": chunk_id,
            "source_type": source_type,
            "source_id": row.get("source_id"),
            "company_id": row.get("company_id"),
            "title": row.get("title"),
            "url": row.get("url"),
            "excerpt": row.get("chunk_text"),
            "score": round(final, 4),
            "semantic_score": round(semantic, 4),
            "bm25_score": round(lexical, 4),
            "metadata_score": round(meta, 4),
            "learning_adjustment": learning_adjustment,
            "permission_scope": _loads(row.get("permission_scope_json"), {}),
            "metadata": metadata if isinstance(metadata, dict) else {},
            "entities": profile.entities,
            "intents": profile.intents,
            "_embedding": [float(v) for v in embedding],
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
        query=query_text,
        entities=profile.entities,
        expanded_query=profile.expanded,
        intents=profile.intents,
        candidates_sent=len(diverse),
        discarded=discarded,
    )
    return diverse
