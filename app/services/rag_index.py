from __future__ import annotations

import hashlib
import html
import json
import math
import re
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

import httpx

from app.services.monitored_http import monitored_client, provider_error_message

from app.core.config import get_settings
from app.core.logging import log_info, log_warning
from app.repositories import rag_index as rag_repo
from app.services import ai_consent
from app.services import llm_usage
from app.services import rag_relationships
from app.services import rag_embedding_identity
from app.services.knowledge_base_conditionals import shared_content, shared_sections
from app.services.rag_urls import canonical_source_url
from app.services.sanitization import sanitize_rich_text

# Shared token regex and stop-word set used by both embed_text and BM25 retrieval so
# that indexed vectors and query scoring operate on an identical vocabulary.
_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9_.:#/@+-]{1,}", re.IGNORECASE)
_STOP_WORDS = frozenset(
    {
        "about",
        "above",
        "after",
        "again",
        "against",
        "all",
        "also",
        "and",
        "any",
        "are",
        "because",
        "been",
        "before",
        "being",
        "below",
        "between",
        "both",
        "but",
        "can",
        "created",
        "did",
        "does",
        "doing",
        "don",
        "down",
        "during",
        "each",
        "few",
        "for",
        "from",
        "further",
        "had",
        "has",
        "have",
        "having",
        "here",
        "how",
        "into",
        "its",
        "just",
        "more",
        "not",
        "now",
        "off",
        "once",
        "only",
        "other",
        "our",
        "out",
        "over",
        "own",
        "same",
        "she",
        "should",
        "some",
        "such",
        "than",
        "that",
        "the",
        "their",
        "them",
        "then",
        "there",
        "these",
        "they",
        "think",
        "this",
        "those",
        "through",
        "too",
        "under",
        "until",
        "usual",
        "very",
        "was",
        "were",
        "what",
        "when",
        "where",
        "which",
        "while",
        "who",
        "why",
        "will",
        "with",
        "you",
        "your",
    }
)


def embedding_model() -> str:
    """Return the persisted compatibility fingerprint for the active vectors."""
    return rag_embedding_identity.embedding_model(get_settings())


def embedding_dimensions() -> int:
    return int(get_settings().rag_embedding_dimensions)


def _chunk_words() -> int:
    return int(get_settings().rag_chunk_words)


def _chunk_overlap_words() -> int:
    overlap = int(get_settings().rag_chunk_overlap_words)
    return min(overlap, max(0, _chunk_words() - 1))


class RagIndexCancelled(Exception):
    """Raised when an administrator requests a running RAG index job to stop."""


@dataclass(slots=True)
class RagDocument:
    source_type: str
    source_id: str
    title: str
    text: str
    url: str | None = None
    company_id: int | None = None
    permission_scope: dict[str, Any] | None = None
    metadata: dict[str, Any] | None = None
    sections: list[tuple[str, str]] | None = None


# Ordered from the most explicit/common identifier to source-specific fallbacks.
# Every ingestion and cleanup path must use this list through ``source_identity``.
_SOURCE_ID_FIELDS = (
    "id",
    "slug",
    "order_number",
    "key",
    "check_id",
    "user_principal_name",
    "uid",
)


def source_identity(
    source_type: str, item: Mapping[str, Any]
) -> tuple[str, str] | None:
    """Return the canonical, stable identity for a source record.

    Empty values and structured values are not identifiers.  In particular, do
    not stringify dictionaries or lists: their representation is neither a
    provider contract nor a stable key suitable for stale-row cleanup.
    """

    normalised_type = str(source_type).strip()
    if not normalised_type:
        return None
    for field in _SOURCE_ID_FIELDS:
        value = item.get(field)
        if value is None or isinstance(value, (bool, Mapping, list, tuple, set)):
            continue
        source_id = str(value).strip()
        if source_id:
            return normalised_type, source_id
    return None


def normalise_text(value: Any) -> str:
    # Keep angle-bracket email addresses from being mistaken for HTML tags on
    # repeated normalization, including addresses decoded from inbound mail.
    raw = re.sub(r"<([^\s@<>]+@[^\s@<>]+)>", r"\1", str(value or ""))
    sanitized = sanitize_rich_text(raw)
    text = sanitized.text_content
    # Mail imports may contain entities escaped more than once.
    for _ in range(2):
        text = html.unescape(text)
    text = re.sub(r"<([^\s@<>]+@[^\s@<>]+)>", r"\1", text)
    return re.sub(r"\s+", " ", text).strip()


def tokenise(text: str) -> list[str]:
    """Return normalised, stop-word-filtered tokens for both BM25 and embedding.

    Uses the shared ``_TOKEN_RE`` and ``_STOP_WORDS`` so that vectors and BM25
    scores are computed from the exact same vocabulary.
    """
    return [
        t.casefold().strip("#")
        for t in _TOKEN_RE.findall(normalise_text(text))
        if len(t.strip("#")) >= 2 and t.casefold() not in _STOP_WORDS
    ]


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


_TOKEN_ESTIMATE_RE = re.compile(r"[^\W\d_]+|\d+|\S", re.UNICODE)


def estimate_tokens(text: str) -> int:
    """Return a deliberately generous token estimate for embedding models.

    Subword tokenisers spend one token on a common word but several on random
    strings (tracking URLs, hashes), digits and punctuation. Overestimating keeps
    chunks inside the embedding server's batch, which rejects larger inputs.
    """
    total = 0
    for piece in _TOKEN_ESTIMATE_RE.findall(text):
        if not piece.isascii():
            total += len(piece)
        elif piece.isdigit():
            total += -(-len(piece) // 2)
        elif piece.isalpha():
            mixed_case = not (piece.islower() or piece.isupper() or piece.istitle())
            total += -(-len(piece) // (2 if mixed_case else 4))
        else:
            total += 1
    return total


def _split_in_half(text: str) -> tuple[str, str]:
    """Split text near its middle, preferring a space so words stay whole."""
    middle = len(text) // 2
    boundary = text.rfind(" ", 0, middle + 1)
    if boundary <= 0:
        boundary = text.find(" ", middle)
    if boundary <= 0:
        boundary = middle
    return text[:boundary].rstrip(), text[boundary:].lstrip()


def _split_to_token_budget(text: str, max_tokens: int) -> list[str]:
    if len(text) < 2 or estimate_tokens(text) <= max_tokens:
        return [text]
    left, right = _split_in_half(text)
    if not left or not right:
        return [text]
    return [
        *_split_to_token_budget(left, max_tokens),
        *_split_to_token_budget(right, max_tokens),
    ]


def _lexical_embedding(text: str) -> list[float]:
    """Hash-projection vector used only by the explicit lexical provider.

    Tokens are extracted using the same regex and stop-word list as BM25 retrieval
    so that both signals operate on an identical vocabulary.  Bigrams (adjacent
    token pairs joined by a null byte) are appended before hashing to give the
    vector phrase-level discrimination (e.g. "password\x00reset" is a distinct
    feature from "password" and "reset" appearing separately).
    """
    vector_size = embedding_dimensions()
    vector = [0.0] * vector_size
    tokens = tokenise(text)
    # range(len(tokens) - 1) is empty for 0 or 1 tokens, so no bigrams are added in
    # those edge cases and the loop below processes only the unigram tokens.
    bigrams = [f"{tokens[i]}\x00{tokens[i + 1]}" for i in range(len(tokens) - 1)]
    for token in tokens + bigrams:
        digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
        bucket = int.from_bytes(digest[:4], "big") % vector_size
        sign = 1.0 if digest[4] & 1 else -1.0
        vector[bucket] += sign
    magnitude = math.sqrt(sum(value * value for value in vector))
    if not magnitude:
        return vector
    return [value / magnitude for value in vector]


# Recent search questions, keyed by hash so no question text is kept in memory.
_QUERY_CACHE_SIZE = 512
_query_cache: OrderedDict[tuple[str, str], list[float]] = OrderedDict()


def clear_query_cache() -> None:
    _query_cache.clear()


async def embed_query(text: str) -> list[float]:
    """Embed a search question, reusing the vector of a recent identical one."""
    settings = get_settings()
    if settings.rag_embedding_provider.strip().lower() == "lexical":
        return _lexical_embedding(text)
    prompt = f"{settings.rag_embedding_query_prefix}{text}"
    key = (embedding_model(), content_hash(prompt))
    if key in _query_cache:
        _query_cache.move_to_end(key)
        return list(_query_cache[key])
    vector = (await _request_embeddings(prompt))[0]
    _query_cache[key] = vector
    while len(_query_cache) > _QUERY_CACHE_SIZE:
        _query_cache.popitem(last=False)
    return list(vector)


async def embed_text(text: str) -> list[float]:
    """Embed one indexed passage with the configured provider."""
    settings = get_settings()
    if settings.rag_embedding_provider.strip().lower() == "lexical":
        return _lexical_embedding(text)
    return (await _request_embeddings(f"{_document_prefix()}{text}"))[0]


def _document_prefix() -> str:
    return getattr(get_settings(), "rag_embedding_document_prefix", "")


def _usable_vector(vector: Any, expected: int) -> list[float]:
    """Validate, shorten and normalise one vector returned by a provider."""
    try:
        if not isinstance(vector, list) or not vector:
            raise ValueError("Expected a non-empty embedding vector")
        result = [float(value) for value in vector]
        if not all(math.isfinite(value) for value in result):
            raise ValueError("Expected finite embedding values")
    except (TypeError, ValueError) as exc:
        raise ValueError("Embedding provider returned an invalid response") from exc
    if len(result) < expected:
        raise ValueError(
            f"Embedding dimension mismatch: configured {expected}, provider returned {len(result)}"
        )
    # Request native vectors for llama.cpp compatibility; reduce locally for
    # Matryoshka models, then normalize the dimensions that will be stored.
    result = result[:expected]
    magnitude = math.hypot(*result)
    if not magnitude or not math.isfinite(magnitude):
        raise ValueError("Embedding provider returned an invalid response")
    return [value / magnitude for value in result]


async def _request_embeddings(text: str | list[str]) -> list[list[float]]:
    """Ask the embedding server for one vector per input, in input order."""
    settings = get_settings()
    provider = settings.rag_embedding_provider.strip().lower()
    base_url = settings.rag_embedding_base_url.rstrip("/")
    headers: dict[str, str] = {}
    if settings.rag_embedding_api_key:
        headers["Authorization"] = f"Bearer {settings.rag_embedding_api_key}"
    if provider == "ollama":
        url = f"{base_url}/api/embed"
        payload: dict[str, Any] = {
            "model": settings.rag_embedding_model,
            "input": text,
            "dimensions": int(settings.rag_embedding_dimensions),
        }
    else:
        url = f"{base_url}/v1/embeddings"
        payload = {
            "model": settings.rag_embedding_model,
            "input": text,
            "encoding_format": "float",
        }
    started = time.monotonic()
    client = None
    body = None
    try:
        async with monitored_client(
            httpx.AsyncClient,
            timeout=getattr(settings, "rag_embedding_timeout_seconds", 120.0),
        ) as client:
            response = await client.post(url, json=payload, headers=headers)
            response.raise_for_status()
            body = response.json()
        try:
            if provider == "ollama":
                vectors = list(body["embeddings"])
            else:
                # Servers may answer out of order; "index" says which input it is.
                items = list(body["data"])
                items.sort(key=lambda item: int(item.get("index") or 0))
                vectors = [item["embedding"] for item in items]
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise ValueError("Embedding provider returned an invalid response") from exc
        wanted = len(text) if isinstance(text, list) else 1
        if len(vectors) != wanted:
            raise ValueError("Embedding provider returned an invalid response")
        result = [
            _usable_vector(vector, int(settings.rag_embedding_dimensions))
            for vector in vectors
        ]
    except Exception as exc:
        reported = llm_usage.extract_token_usage(body) if isinstance(body, Mapping) else None
        await llm_usage.record_usage(
            feature="rag_embeddings",
            provider=provider,
            model=settings.rag_embedding_model,
            status="failed",
            usage=(reported[0], 0) if reported else (0, 0),
            duration_ms=int((time.monotonic() - started) * 1000),
            webhook_event_id=getattr(client, "webhook_event_id", None),
        )
        # Log the error class, status and the provider's error message (masked and
        # truncated), never provider bodies or inputs.
        is_status_error = isinstance(exc, httpx.HTTPStatusError)
        log_warning(
            "RAG embedding request failed",
            provider=provider,
            model=settings.rag_embedding_model,
            error_type=type(exc).__name__,
            response_status=exc.response.status_code if is_status_error else None,
            provider_error=_response_error(exc.response) if is_status_error else None,
        )
        raise
    reported = llm_usage.extract_token_usage(body)
    await llm_usage.record_usage(
        feature="rag_embeddings",
        provider=provider,
        model=settings.rag_embedding_model,
        status="succeeded",
        usage=(reported[0], 0) if reported else None,
        prompt=text if isinstance(text, str) else "\n".join(text),
        duration_ms=int((time.monotonic() - started) * 1000),
        webhook_event_id=getattr(client, "webhook_event_id", None),
    )
    return result


def _response_error(response: httpx.Response) -> str | None:
    try:
        return provider_error_message(response.content)
    except httpx.ResponseNotRead:
        return None


# Provider messages meaning "this input is too long", e.g. llama.cpp "input is too
# large to process. increase the physical batch size", OpenAI "maximum context
# length" and Ollama "input length exceeds the context length".
_INPUT_TOO_LARGE_RE = re.compile(
    r"too large|too long|batch size|context (?:length|size|window)|exceeds?|maximum",
    re.IGNORECASE,
)
_MAX_EMBED_SPLIT_DEPTH = 4
_MIN_EMBED_SPLIT_CHARS = 40


def _error_type(response: httpx.Response) -> str | None:
    try:
        error = json.loads(response.content).get("error")
    except (httpx.ResponseNotRead, TypeError, ValueError, AttributeError):
        return None
    return error.get("type") if isinstance(error, Mapping) else None


def _is_input_too_large(exc: httpx.HTTPStatusError) -> bool:
    status = exc.response.status_code
    if status == 413:
        return True
    if status not in {400, 422, 500}:
        return False
    if _error_type(exc.response) == "exceed_context_size_error":
        return True
    return bool(_INPUT_TOO_LARGE_RE.search(_response_error(exc.response) or ""))


_EMBED_BATCH_SIZE = 16


async def _embed_batches(
    chunks: Sequence[tuple[str, str]], known: dict[str, str]
) -> None:
    """Add the vectors of new passages to ``known``, several per request.

    A batch the provider rejects is left out: ``_embed_chunk`` then embeds its
    passages one at a time and splits the oversized one.
    """
    if getattr(get_settings(), "rag_embedding_provider", "lexical").strip().lower() == "lexical":
        return
    missing: dict[str, str] = {}
    for prefix, body in chunks:
        chunk = prefix + body
        if content_hash(chunk) not in known:
            missing[content_hash(chunk)] = chunk
    pending = list(missing.items())
    for start in range(0, len(pending), _EMBED_BATCH_SIZE):
        batch = pending[start : start + _EMBED_BATCH_SIZE]
        if len(batch) < 2:
            return
        try:
            vectors = await _request_embeddings(
                [f"{_document_prefix()}{chunk}" for _, chunk in batch]
            )
        except httpx.HTTPStatusError as exc:
            if _is_input_too_large(exc):
                continue
            return
        except (httpx.TimeoutException, ValueError):
            return
        for (chunk_hash, _), vector in zip(batch, vectors):
            known[chunk_hash] = json.dumps(vector)


async def _embed_chunk(
    prefix: str, body: str, known: dict[str, str], depth: int = 0
) -> list[tuple[str, str]]:
    """Embed ``prefix + body``; split the body and retry when it is too large.

    Token estimates cannot match every model's tokeniser, so an input the
    provider rejects for size is split in half (each half keeping the section
    label) instead of failing the whole record.
    """
    chunk = prefix + body
    chunk_hash = content_hash(chunk)
    if chunk_hash in known:
        return [(chunk, known[chunk_hash])]
    try:
        known[chunk_hash] = json.dumps(await embed_text(chunk))
        return [(chunk, known[chunk_hash])]
    except httpx.HTTPStatusError as exc:
        if (
            depth >= _MAX_EMBED_SPLIT_DEPTH
            or len(body) < _MIN_EMBED_SPLIT_CHARS * 2
            or not _is_input_too_large(exc)
        ):
            raise
        left, right = _split_in_half(body)
        if not left or not right:
            raise
        log_info(
            "RAG embedding input too large; retrying as two smaller chunks",
            response_status=exc.response.status_code,
            chunk_chars=len(chunk),
            estimated_tokens=estimate_tokens(chunk),
            split_depth=depth + 1,
        )
    return [
        *await _embed_chunk(prefix, left, known, depth + 1),
        *await _embed_chunk(prefix, right, known, depth + 1),
    ]


def cosine_similarity(left: Sequence[float], right: Sequence[float]) -> float:
    return float(sum(a * b for a, b in zip(left, right)))


def chunk_text(text: str) -> list[str]:
    words = normalise_text(text).split()
    if not words:
        return []
    chunks: list[str] = []
    chunk_words = _chunk_words()
    # Word limits alone do not bound URLs, encoded mail or unspaced content.
    max_chars = getattr(get_settings(), "rag_chunk_max_chars", 2000)
    # Characters do not bound tokens either: URLs and logs are token-dense.
    max_tokens = getattr(get_settings(), "rag_chunk_max_tokens", 400)
    step = max(1, chunk_words - _chunk_overlap_words())
    for start in range(0, len(words), step):
        segment = words[start : start + chunk_words]
        if not segment:
            break
        remaining = " ".join(segment)
        while len(remaining) > max_chars:
            boundary = remaining.rfind(" ", 0, max_chars + 1)
            if boundary <= 0:
                boundary = max_chars
            chunks.extend(_split_to_token_budget(remaining[:boundary], max_tokens))
            remaining = remaining[boundary:].lstrip()
        if remaining:
            chunks.extend(_split_to_token_budget(remaining, max_tokens))
        if start + chunk_words >= len(words):
            break
    return chunks


def _labelled_section(label: str, value: Any) -> tuple[str, str] | None:
    text = normalise_text(value)
    return (label, text) if text else None


# Passages customers must not see even though they may read the record itself.
_STAFF_ONLY_PASSAGE = re.compile(r"^\[Section: (?:Internal note|Resolution steps)\b")
# Written for technicians, partly from internal notes.
_STAFF_ONLY_TICKET_FIELDS = frozenset(
    {"ai_summary", "ai_resolution_state", "resolution_steps"}
)


def is_staff_only_passage(chunk_text: Any) -> bool:
    return bool(_STAFF_ONLY_PASSAGE.match(str(chunk_text or "")))


def customer_visible_text(content: Any) -> str:
    """Drop staff-only passages from the joined passages of one record."""

    passages = re.split(r"(?=\[Section: )", str(content or ""))
    return "".join(part for part in passages if not is_staff_only_passage(part)).strip()


def internal_note_documents(ticket_id: str, item: Mapping[str, Any]) -> list[RagDocument]:
    """One super-admin-only record per internal note on a ticket."""

    title = str(item.get("subject") or f"Ticket #{ticket_id}").strip()
    documents: list[RagDocument] = []
    for reply in item.get("replies") or []:
        if not isinstance(reply, Mapping) or not reply.get("is_internal") or not reply.get("id"):
            continue
        document = document_from_source(
            "ticket_comments",
            {
                "id": f"{ticket_id}:{reply['id']}",
                "title": f"Internal note for {title}",
                "replies": [reply],
                "internal_only": True,
                "ticket_id": item.get("id"),
                "company_id": item.get("company_id"),
                "requester_id": item.get("requester_id"),
            },
        )
        if document:
            documents.append(document)
    return documents


def _ticket_document(
    source_type: str, source_id: str, item: Mapping[str, Any]
) -> RagDocument | None:
    title = str(
        item.get("subject") or item.get("title") or f"Ticket #{source_id}"
    ).strip()
    sections: list[tuple[str, str]] = []
    for label, value in (
        ("Subject", title),
        ("Description", item.get("description")),
        ("Category", item.get("category") or item.get("category_name")),
        ("Module", item.get("module") or item.get("module_slug")),
        ("Status", item.get("status")),
        ("Priority", item.get("priority")),
        ("Resolution steps", item.get("resolution_steps")),
    ):
        section = _labelled_section(label, value)
        if section:
            sections.append(section)
    tags = [
        *(item.get("ai_tags") or []),
        *(item.get("manual_tags") or item.get("tags") or []),
    ]
    if tags:
        sections.append(("Tags", ", ".join(str(tag) for tag in tags)))
    error_codes = item.get("error_codes") or []
    if isinstance(error_codes, str):
        error_codes = [error_codes]
    if error_codes:
        sections.append(("Error codes", ", ".join(str(code) for code in error_codes)))
    for index, reply in enumerate(item.get("replies") or [], start=1):
        if not isinstance(reply, Mapping):
            continue
        # A ticket record is searchable by the ticket's whole company; internal
        # notes are indexed as their own restricted ``ticket_comments`` records.
        if source_type == "tickets" and reply.get("is_internal"):
            continue
        kind = "Internal note" if reply.get("is_internal") else "Reply"
        author = reply.get("author_display_name") or reply.get("author_email")
        label = f"{kind} {index}" + (f" by {author}" if author else "")
        section = _labelled_section(label, reply.get("body") or reply.get("content"))
        if section:
            sections.append(section)
    names = []
    for attachment in item.get("attachments") or []:
        if isinstance(attachment, Mapping):
            names.append(
                attachment.get("original_filename") or attachment.get("filename")
            )
        else:
            names.append(attachment)
    if names:
        sections.append(("Attachments", ", ".join(str(name) for name in names if name)))
    identifiers: list[str] = []
    for asset in item.get("linked_assets") or item.get("assets") or []:
        if not isinstance(asset, Mapping):
            identifiers.append(str(asset))
            continue
        for key in (
            "asset_id",
            "name",
            "serial_number",
            "tactical_asset_id",
            "tray_device_uid",
        ):
            if asset.get(key):
                identifiers.append(f"{key}={asset[key]}")
    if identifiers:
        sections.append(("Linked assets", ", ".join(identifiers)))
    return _finish_source_document(source_type, source_id, title, item, sections)


def _knowledge_base_document(
    source_type: str, source_id: str, item: Mapping[str, Any]
) -> RagDocument | None:
    title = str(item.get("title") or source_id).strip()
    sections: list[tuple[str, str]] = []
    for label, value in (
        ("Title", title),
        ("Summary", item.get("summary")),
        ("Article", None if item.get("sections") else shared_content(item)),
    ):
        section = _labelled_section(label, value)
        if section:
            sections.append(section)
    # One indexed copy serves every company, so restricted text stays out.
    for index, article_section in enumerate(shared_sections(item), start=1):
        heading = article_section.get("heading") or f"Section {index}"
        section = _labelled_section(str(heading), article_section.get("content"))
        if section:
            sections.append(section)
    tags = [*(item.get("ai_tags") or []), *(item.get("manual_ai_tags") or [])]
    if tags:
        sections.append(("Tags", ", ".join(str(tag) for tag in tags)))
    return _finish_source_document(source_type, source_id, title, item, sections)


def _finish_source_document(
    source_type: str,
    source_id: str,
    title: str,
    item: Mapping[str, Any],
    sections: list[tuple[str, str]],
) -> RagDocument | None:
    text = "\n\n".join(f"[{label}]\n{value}" for label, value in sections)
    if not text:
        return None
    company_id = item.get("company_id")
    try:
        company_id = int(company_id) if company_id is not None else None
    except (TypeError, ValueError):
        company_id = None
    permission_scope = _permission_scope_for_source(source_type, item)
    if permission_scope is None:
        return None
    identifiers = {
        key: item.get(key)
        for key in ("id", "slug", "ticket_number", "external_reference")
        if item.get(key) is not None
    }
    metadata = {
        key: value
        for key, value in item.items()
        if key
        not in {"permission_scope", "description", "content", "sections", "replies"}
        and key not in _STAFF_ONLY_TICKET_FIELDS
    }
    metadata["identifiers"] = identifiers
    metadata["section_labels"] = [label for label, _ in sections]
    return RagDocument(
        source_type,
        source_id,
        title[:500],
        text,
        item.get("url"),
        company_id,
        permission_scope,
        metadata,
        sections,
    )


def document_from_source(
    source_type: str, item: Mapping[str, Any]
) -> RagDocument | None:
    identity = source_identity(source_type, item)
    if identity is None:
        return None
    normalised_type, source_id = identity
    if normalised_type in {"tickets", "ticket_comments"}:
        return _ticket_document(normalised_type, source_id, item)
    if normalised_type == "knowledge_base":
        return _knowledge_base_document(normalised_type, source_id, item)
    title = str(
        item.get("title")
        or item.get("subject")
        or item.get("name")
        or item.get("order_number")
        or item.get("key")
        or item.get("check_name")
        or source_id
    ).strip()
    body_parts = [title]
    for key in (
        "summary",
        "excerpt",
        "content",
        "description",
        "status",
        "status_message",
        "priority",
        "serial_number",
        "os_name",
        "last_user",
        "details",
        "email",
        "job_title",
        "department",
        "mobile_phone",
        "org_company",
        "manager_name",
        "account_action",
        "po_number",
        "consignment_id",
        "sku",
        "vendor_sku",
        "owner",
        "support_contact",
        "criticality",
        "location",
        "operational_notes",
        "review_status",
    ):
        if item.get(key):
            body_parts.append(str(item[key]))
    for key in ("custom_fields", "assignments", "recommendations"):
        nested = item.get(key)
        if nested:
            body_parts.append(json.dumps(nested, ensure_ascii=False, default=str))
    text = normalise_text("\n".join(body_parts))
    if not text:
        return None
    company_id = item.get("company_id")
    try:
        company_id = int(company_id) if company_id is not None else None
    except (TypeError, ValueError):
        company_id = None
    permission_scope = _permission_scope_for_source(normalised_type, item)
    if permission_scope is None:
        return None
    metadata = {
        key: value for key, value in item.items() if key not in {"permission_scope"}
    }
    return RagDocument(
        source_type=normalised_type,
        source_id=source_id,
        title=title[:500],
        text=text,
        url=item.get("url"),
        company_id=company_id,
        permission_scope=permission_scope,
        metadata=metadata,
    )


def _ids(item: Mapping[str, Any], *keys: str) -> list[int]:
    values: list[Any] = []
    for key in keys:
        value = item.get(key)
        values.extend(value if isinstance(value, (list, tuple, set)) else [value])
    result: set[int] = set()
    for value in values:
        try:
            if value is not None:
                result.add(int(value))
        except (TypeError, ValueError):
            continue
    return sorted(result)


def _scope(
    visibility: str,
    *,
    companies: list[int] | None = None,
    users: list[int] | None = None,
    required_any: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "version": 1,
        "visibility": visibility,
        "company_ids": companies or [],
        "user_ids": users or [],
        "required_any": required_any or [],
    }


def _permission_scope_for_source(
    source_type: str, item: Mapping[str, Any]
) -> dict[str, Any] | None:
    """Build the complete access policy stored beside each shared document."""
    if source_type == "ticket_comments" and item.get("internal_only") is True:
        return _scope("super_admin")
    if source_type == "knowledge_base":
        visibility = str(item.get("article_permission_scope") or "")
        if visibility == "anonymous":
            return _scope("anonymous")
        if visibility == "super_admin":
            return _scope("super_admin")
        if visibility == "user":
            users = _ids(item, "allowed_user_ids")
            return _scope("user", users=users) if users else None
        if visibility == "company":
            return _scope("company", companies=_ids(item, "allowed_company_ids"))
        if visibility == "company_admin":
            return _scope("company_admin", companies=_ids(item, "company_admin_ids"))
        return None
    companies = _ids(item, "company_id", "allowed_company_ids")
    permission_flags = {
        "products": ["can_access_shop", "can_access_orders", "can_access_cart"],
        "packages": ["can_access_shop", "can_access_orders", "can_access_cart"],
        "chats": ["can_access_chat"],
        "orders": ["can_access_orders"],
        "assets": ["can_manage_assets"],
        "staff": ["can_manage_staff", "staff_permission"],
        "issues": ["can_manage_issues"],
        "mailboxes": ["can_view_m365_user_mailboxes", "can_view_m365_shared_mailboxes"],
        "best_practices": ["can_view_m365_best_practices"],
    }
    if source_type in permission_flags:
        if not companies and source_type in {"tickets", "ticket_comments", "chats"}:
            users = _ids(item, "requester_id", "user_id", "allowed_user_ids")
            return _scope("user", users=users) if users else None
        return _scope(
            "company", companies=companies, required_any=permission_flags[source_type]
        )
    if source_type in {"tickets", "ticket_comments", "companies", "backup_jobs"}:
        if companies:
            return _scope("company", companies=companies)
        users = _ids(item, "requester_id", "user_id", "allowed_user_ids")
        return _scope("user", users=users) if users else None
    if source_type == "service_status":
        return (
            _scope("company", companies=companies)
            if companies
            else _scope("authenticated")
        )
    if source_type == "reports":
        users = _ids(item, "allowed_user_ids", "user_id")
        return _scope("user", users=users) if users else _scope("super_admin")
    if source_type.startswith("feature:"):
        supplied = item.get("permission_scope")
        if isinstance(supplied, Mapping) and int(supplied.get("version") or 0) == 1:
            return dict(supplied)
        return None
    return None


async def index_document(
    document: RagDocument,
    *,
    source_updated_at: Any | None = None,
    match_relationships: bool = True,
) -> int:
    previous = await rag_repo.get_document_by_source(
        document.source_type, document.source_id, embedding_model()
    )
    new_hash = content_hash(document.text)
    content_changed = (
        not previous or str(previous.get("content_hash") or "") != new_hash
    )
    chunks_missing = bool(previous) and not await rag_repo.has_active_chunks(
        int(previous["id"])
    )
    # (section prefix, body) pairs: an oversized body is split under its label.
    chunks: list[tuple[str, str]] = []
    for label, section_text in document.sections or [("Document", document.text)]:
        chunks.extend(
            (f"[Section: {label}] ", chunk) for chunk in chunk_text(section_text)
        )
    if not chunks:
        chunks = [("", normalise_text(document.title))]
    canonical_url = canonical_source_url(
        document.source_type,
        document.source_id,
        metadata=document.metadata,
        supplied_url=document.url,
    )
    # Leave the previous content hash intact until every embedding succeeds.
    # Otherwise a retry can mistake stale active chunks for the refreshed index.
    replacement_chunks = None
    if content_changed or chunks_missing:
        # Only send chunks whose text is new to the provider. Ticket replies and
        # small edits otherwise re-embed every unchanged chunk of the record.
        known = (
            await rag_repo.get_chunk_embeddings(int(previous["id"]), embedding_model())
            if previous
            else {}
        )
        await _embed_batches(chunks, known)
        embedded: list[tuple[str, str]] = []
        for prefix, body in chunks:
            embedded.extend(await _embed_chunk(prefix, body, known))
        replacement_chunks = [
            {
                "chunk_index": index,
                "chunk_text": chunk,
                "chunk_hash": content_hash(chunk),
                "embedding_json": embedding_json,
                "embedding_model": embedding_model(),
                "token_count": len(chunk.split()),
            }
            for index, (chunk, embedding_json) in enumerate(embedded)
        ]
    doc_id = await rag_repo.upsert_document(
        {
            "source_type": document.source_type,
            "source_id": document.source_id,
            "company_id": document.company_id,
            "title": document.title,
            "url": canonical_url,
            "permission_scope_json": json.dumps(
                document.permission_scope or {}, ensure_ascii=False
            ),
            "metadata_json": json.dumps(
                document.metadata or {}, ensure_ascii=False, default=str
            ),
            "content_hash": new_hash,
            "embedding_model": embedding_model(),
            "source_updated_at": source_updated_at,
        }
    )
    if replacement_chunks is None:
        return doc_id
    await rag_repo.replace_chunks(doc_id, replacement_chunks)
    # A historical document with no active chunks was never retrievable. Treat
    # repairing it like a content change so relationship matching also sees it.
    if match_relationships:
        await rag_relationships.on_document_indexed(
            doc_id, content_changed=content_changed or chunks_missing
        )
    return doc_id


def source_keys_from_agent_sources(sources: Mapping[str, Any]) -> dict[str, set[str]]:
    active: dict[str, set[str]] = {}
    for source_type, values in sources.items():
        if source_type == "feature_packs" and isinstance(values, Mapping):
            iterable = (
                (f"feature:{slug}", item)
                for slug, rows in values.items()
                for item in (rows or [])
            )
        else:
            iterable = ((source_type, item) for item in (values or []))
        for normalised_type, item in iterable:
            if not isinstance(item, Mapping):
                continue
            identity = source_identity(str(normalised_type), item)
            if identity is None:
                continue
            canonical_type, source_id = identity
            active.setdefault(canonical_type, set()).add(source_id)
    return active


async def index_agent_sources(
    sources: Mapping[str, Any],
    *,
    job_id: int | None = None,
    cleanup_missing: bool = False,
) -> int:
    indexed = 0
    diagnostics: dict[str, dict[str, int]] = {}
    for source_type, values in sources.items():
        if source_type == "feature_packs" and isinstance(values, Mapping):
            iterable = (
                (f"feature:{slug}", item)
                for slug, rows in values.items()
                for item in (rows or [])
            )
        else:
            iterable = ((source_type, item) for item in (values or []))
        for normalised_type, item in iterable:
            counts = diagnostics.setdefault(
                str(normalised_type),
                {"received": 0, "indexed": 0, "skipped": 0, "failed": 0},
            )
            counts["received"] += 1
            if job_id is not None and await rag_repo.job_stop_requested(job_id):
                raise RagIndexCancelled(f"Index job {job_id} was stopped.")
            if not isinstance(item, Mapping):
                counts["skipped"] += 1
                continue
            prepared = await ai_consent.prepare_rag_source(normalised_type, item)
            if prepared is None:
                # The person opted out of AI processing: keep them out of the index.
                identity = source_identity(normalised_type, item)
                if identity is not None:
                    await rag_repo.delete_documents_for_sources(identity[0], [identity[1]])
                counts["skipped"] += 1
                continue
            item = prepared
            document = document_from_source(normalised_type, item)
            if document is None:
                counts["skipped"] += 1
                continue
            try:
                await index_document(document)
            except Exception as exc:
                # One record the provider rejects must not stop every record
                # after it from being indexed; the next run retries only it.
                counts["failed"] += 1
                log_warning(
                    "RAG source indexing failed",
                    source_type=document.source_type,
                    source_id=document.source_id,
                    error_type=type(exc).__name__,
                )
                continue
            indexed += 1
            counts["indexed"] += 1
    for source_type, counts in diagnostics.items():
        logger = log_warning if counts["skipped"] or counts["failed"] else log_info
        logger("RAG source indexing diagnostics", source_type=source_type, **counts)
    if cleanup_missing:
        if job_id is not None and await rag_repo.job_stop_requested(job_id):
            raise RagIndexCancelled(f"Index job {job_id} was stopped.")
        deleted = await cleanup_missing_agent_sources(sources)
        log_info("RAG stale source cleanup diagnostics", deleted=deleted)
    return indexed


def candidate_to_source(candidate: Mapping[str, Any]) -> dict[str, Any]:
    metadata = (
        candidate.get("metadata")
        if isinstance(candidate.get("metadata"), Mapping)
        else {}
    )
    item = dict(metadata)
    item.setdefault("id", candidate.get("source_id"))
    item.setdefault("title", candidate.get("title"))
    item.setdefault("summary", candidate.get("excerpt"))
    item.setdefault("url", candidate.get("url"))
    item.setdefault("rag_score", candidate.get("score"))
    return item


async def cleanup_missing_agent_sources(sources: Mapping[str, Any]) -> int:
    """Remove indexed RAG documents whose source records no longer exist.

    The cleanup is scoped to source types present in the current indexing pass so
    a partial future index cannot accidentally purge unrelated RAG assets.
    Related relationship matchings and queue entries are deleted before document
    removal to keep retrieval evidence from pointing at deleted tickets, chats,
    assets, or other source records.
    """

    active_sources = source_keys_from_agent_sources(sources)
    for source_type, source_ids in active_sources.items():
        log_info(
            "RAG source cleanup diagnostics",
            source_type=source_type,
            active_records=len(source_ids),
        )
    return await rag_repo.cleanup_missing_documents(
        active_sources, embedding_model=embedding_model()
    )
