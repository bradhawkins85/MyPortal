from __future__ import annotations

import asyncio
from typing import Any, Mapping, Sequence

from app.core.database import db
from app.repositories import rag_vector_index


async def get_document_by_source(
    source_type: str, source_id: str, embedding_model: str
) -> dict[str, Any] | None:
    return await db.fetch_one(
        """
        SELECT * FROM rag_documents
        WHERE source_type = ? AND source_id = ? AND embedding_model = ?
        """,
        (source_type, source_id, embedding_model),
    )


async def has_active_chunks(document_id: int) -> bool:
    """Return whether a document has at least one usable indexed chunk."""
    row = await db.fetch_one(
        """
        SELECT 1 AS present FROM rag_chunks
        WHERE document_id = ? AND is_active = 1
        LIMIT 1
        """,
        (document_id,),
    )
    return row is not None


async def get_chunk_embeddings(document_id: int, embedding_model: str) -> dict[str, str]:
    """Return stored embeddings for a document keyed by chunk hash.

    Inactive rows are included: they still hold vectors for text that may
    reappear, and every row was produced by the same embedding fingerprint.
    """
    rows = await db.fetch_all(
        """
        SELECT chunk_hash, embedding_json FROM rag_chunks
        WHERE document_id = ? AND embedding_model = ?
        ORDER BY is_active DESC, id DESC
        """,
        (document_id, embedding_model),
    )
    embeddings: dict[str, str] = {}
    for row in rows or []:
        chunk_hash = row.get("chunk_hash")
        if chunk_hash and row.get("embedding_json"):
            embeddings.setdefault(str(chunk_hash), str(row["embedding_json"]))
    return embeddings


async def get_document_diagnostic(source_type: str, source_id: str) -> dict[str, Any] | None:
    """Return index metadata and redacted chunk descriptors for one source record."""
    document = await db.fetch_one(
        """
        SELECT * FROM rag_documents
        WHERE source_type = ? AND source_id = ?
        ORDER BY is_active DESC, indexed_at DESC, id DESC LIMIT 1
        """,
        (source_type, source_id),
    )
    if not document:
        return None
    chunks = await db.fetch_all(
        """
        SELECT id, chunk_index, chunk_hash, embedding_model, token_count,
               is_active, indexed_at, LENGTH(chunk_text) AS character_count
        FROM rag_chunks WHERE document_id = ?
        ORDER BY chunk_index, id
        """,
        (document["id"],),
    )
    document["chunks"] = chunks or []
    return document


async def get_source_jobs(source_type: str, source_id: str) -> list[dict[str, Any]]:
    return await db.fetch_all(
        """
        SELECT id, status, message, started_at, finished_at, created_at
        FROM rag_index_jobs WHERE source_type = ? AND source_id = ?
        ORDER BY created_at DESC, id DESC LIMIT 10
        """,
        (source_type, source_id),
    )


async def upsert_document(record: dict[str, Any]) -> int:
    existing = await db.fetch_one(
        """
        SELECT id FROM rag_documents
        WHERE source_type = ? AND source_id = ? AND embedding_model = ?
        """,
        (record["source_type"], record["source_id"], record["embedding_model"]),
    )
    params = (
        record.get("company_id"),
        record["title"],
        record.get("url"),
        record.get("permission_scope_json"),
        record.get("metadata_json"),
        record["content_hash"],
        1,
    )
    if existing:
        await db.execute(
            """
            UPDATE rag_documents
            SET company_id = ?, title = ?, url = ?, permission_scope_json = ?,
                metadata_json = ?, content_hash = ?, is_active = ?,
                source_updated_at = ?, indexed_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (*params, record.get("source_updated_at"), existing["id"]),
        )
        return int(existing["id"])
    return await db.execute_returning_lastrowid(
        """
        INSERT INTO rag_documents
            (source_type, source_id, company_id, title, url, permission_scope_json,
             metadata_json, content_hash, embedding_model, is_active, source_updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
        """,
        (
            record["source_type"],
            record["source_id"],
            record.get("company_id"),
            record["title"],
            record.get("url"),
            record.get("permission_scope_json"),
            record.get("metadata_json"),
            record["content_hash"],
            record["embedding_model"],
            record.get("source_updated_at"),
        ),
    )


async def deactivate_document(source_type: str, source_id: str) -> int:
    rowcount = await db.execute_rowcount(
        """UPDATE rag_documents SET is_active = 0, indexed_at = CURRENT_TIMESTAMP
           WHERE source_type = ? AND source_id = ? AND is_active = 1""",
        (source_type, source_id),
    )
    if rowcount:
        await rag_vector_index.remove_source(source_type, source_id)
    return rowcount


async def replace_chunks(document_id: int, chunks: Sequence[dict[str, Any]]) -> None:
    await db.execute(
        "UPDATE rag_chunks SET is_active = 0 WHERE document_id = ?", (document_id,)
    )
    for chunk in chunks:
        existing = await db.fetch_one(
            """
            SELECT id FROM rag_chunks
            WHERE document_id = ? AND chunk_index = ? AND embedding_model = ?
            """,
            (document_id, chunk["chunk_index"], chunk["embedding_model"]),
        )
        params = (
            chunk["chunk_text"],
            chunk["chunk_hash"],
            chunk["embedding_json"],
            int(chunk.get("token_count") or 0),
            1,
        )
        if existing:
            await db.execute(
                """
                UPDATE rag_chunks
                SET chunk_text = ?, chunk_hash = ?, embedding_json = ?, token_count = ?,
                    is_active = ?, indexed_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (*params, existing["id"]),
            )
        else:
            await db.execute(
                """
                INSERT INTO rag_chunks
                    (document_id, chunk_index, chunk_text, chunk_hash, embedding_json,
                     embedding_model, token_count, is_active)
                VALUES (?, ?, ?, ?, ?, ?, ?, 1)
                """,
                (
                    document_id,
                    chunk["chunk_index"],
                    chunk["chunk_text"],
                    chunk["chunk_hash"],
                    chunk["embedding_json"],
                    chunk["embedding_model"],
                    int(chunk.get("token_count") or 0),
                ),
            )

    await rag_vector_index.sync_document(document_id)

async def list_active_chunks(
    *, embedding_model: str, source_types: Sequence[str] | None = None, limit: int = 10000
) -> list[dict[str, Any]]:
    params: list[Any] = [embedding_model]
    where = ["d.is_active = 1", "c.is_active = 1", "c.embedding_model = ?"]
    if source_types:
        where.append("d.source_type IN (" + ",".join("?" for _ in source_types) + ")")
        params.extend(source_types)
    params.append(limit)
    return await db.fetch_all(
        f"""
        SELECT c.id AS chunk_id, c.chunk_index, c.chunk_text, c.embedding_json,
               d.id AS document_id, d.source_type, d.source_id, d.company_id,
               d.title, d.url, d.permission_scope_json, d.metadata_json, d.indexed_at
        FROM rag_chunks c
        JOIN rag_documents d ON d.id = c.document_id
        WHERE {" AND ".join(where)}
        ORDER BY d.indexed_at DESC, c.id DESC
        LIMIT ?
        """,  # nosec B608
        tuple(params),
    )


async def list_active_chunks_by_ids(
    *, embedding_model: str, chunk_ids: Sequence[int]
) -> list[dict[str, Any]]:
    """Return the active chunks among ``chunk_ids`` with the same shape as
    :func:`list_active_chunks`, for rows chosen by the vector pre-filter."""
    ids = list(dict.fromkeys(int(value) for value in chunk_ids))
    rows: list[dict[str, Any]] = []
    for start in range(0, len(ids), 1000):
        batch = ids[start : start + 1000]
        placeholders = ",".join("?" for _ in batch)
        # Placeholder groups are derived only from normalised integer ids.
        rows.extend(
            await db.fetch_all(
                f"""
                SELECT c.id AS chunk_id, c.chunk_index, c.chunk_text, c.embedding_json,
                       d.id AS document_id, d.source_type, d.source_id, d.company_id,
                       d.title, d.url, d.permission_scope_json, d.metadata_json,
                       d.indexed_at
                FROM rag_chunks c
                JOIN rag_documents d ON d.id = c.document_id
                WHERE d.is_active = 1 AND c.is_active = 1 AND c.embedding_model = ?
                  AND c.id IN ({placeholders})
                """,  # nosec B608
                (embedding_model, *batch),
            )
            or []
        )
    return rows

async def health() -> dict[str, Any]:
    # Each statement is a single pass over its table so the admin page stays
    # responsive on large indexes; the chunk aggregates are answered from the
    # covering ``idx_rag_chunks_active_doc_tokens`` index rather than the
    # clustered rows that carry chunk text and embeddings. The statements are
    # independent, so they run concurrently on separate pool connections.
    (
        chunk_stats,
        doc_stats,
        by_source,
        recent_documents,
        recent_jobs,
        outbox,
        lag,
    ) = await asyncio.gather(
        db.fetch_one("""
            SELECT SUM(CASE WHEN is_active = 1 THEN 1 ELSE 0 END) AS active_count,
                   SUM(CASE WHEN is_active = 0 THEN 1 ELSE 0 END) AS stale_count,
                   COALESCE(SUM(CASE WHEN is_active = 1 THEN token_count END), 0) AS token_count,
                   COALESCE(AVG(CASE WHEN is_active = 1 THEN token_count END), 0) AS avg_tokens,
                   COALESCE(MAX(CASE WHEN is_active = 1 THEN token_count END), 0) AS max_tokens
            FROM rag_chunks
            """),
        db.fetch_one("""
            SELECT SUM(CASE WHEN is_active = 1 THEN 1 ELSE 0 END) AS active_count,
                   SUM(CASE WHEN is_active = 0 THEN 1 ELSE 0 END) AS inactive_count,
                   MIN(CASE WHEN is_active = 1 THEN indexed_at END) AS first_indexed_at,
                   MAX(CASE WHEN is_active = 1 THEN indexed_at END) AS last_indexed_at,
                   COUNT(DISTINCT CASE WHEN is_active = 1 THEN company_id END) AS company_count,
                   COUNT(DISTINCT CASE WHEN is_active = 1 THEN embedding_model END) AS model_count
            FROM rag_documents
            """),
        db.fetch_all("""
            SELECT d.source_type, COUNT(DISTINCT d.id) AS count, COUNT(c.id) AS chunk_count,
                   COALESCE(SUM(c.token_count), 0) AS token_count, MAX(d.indexed_at) AS last_indexed_at
            FROM rag_documents d
            LEFT JOIN rag_chunks c ON c.is_active = 1 AND c.document_id = d.id
            WHERE d.is_active = 1
            GROUP BY d.source_type ORDER BY d.source_type
            """),
        db.fetch_all("""
            SELECT id, source_type, source_id, company_id, title, embedding_model, indexed_at
            FROM rag_documents WHERE is_active = 1 ORDER BY indexed_at DESC, id DESC LIMIT 10
            """),
        db.fetch_all("""
            SELECT id, source_type, source_id, status, message, started_at, finished_at, created_at
            FROM rag_index_jobs ORDER BY created_at DESC, id DESC LIMIT 10
            """),
        db.fetch_one("""
            SELECT SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END) AS pending,
                   SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed,
                   MIN(CASE WHEN status = 'pending' THEN created_at END) AS oldest_pending_at
            FROM rag_index_outbox
            """),
        db.fetch_all("""
            SELECT source_type,
                   SUM(CASE WHEN source_updated_at > indexed_at THEN 1 ELSE 0 END) AS stale,
                   MAX(TIMESTAMPDIFF(SECOND, indexed_at, source_updated_at)) AS max_lag_seconds
            FROM rag_documents WHERE is_active = 1 GROUP BY source_type ORDER BY source_type
            """),
    )
    chunk_stats = chunk_stats or {}
    doc_stats = doc_stats or {}
    return {
        "documents": int(doc_stats.get("active_count") or 0),
        "inactive_documents": int(doc_stats.get("inactive_count") or 0),
        "chunks": int(chunk_stats.get("active_count") or 0),
        "stale_chunks": int(chunk_stats.get("stale_count") or 0),
        "token_count": int(chunk_stats.get("token_count") or 0),
        "avg_tokens_per_chunk": float(chunk_stats.get("avg_tokens") or 0),
        "max_tokens_per_chunk": int(chunk_stats.get("max_tokens") or 0),
        "first_indexed_at": doc_stats.get("first_indexed_at"),
        "last_indexed_at": doc_stats.get("last_indexed_at"),
        "company_count": int(doc_stats.get("company_count") or 0),
        "model_count": int(doc_stats.get("model_count") or 0),
        "sources": by_source or [],
        "recent_documents": recent_documents or [],
        "recent_jobs": recent_jobs or [],
        "outbox": outbox or {"pending": 0, "failed": 0, "oldest_pending_at": None},
        "source_lag": lag or [],
    }


async def create_job(
    source_type: str | None = None, source_id: str | None = None
) -> int:
    return await db.execute_returning_lastrowid(
        "INSERT INTO rag_index_jobs (source_type, source_id, status) VALUES (?, ?, 'queued')",
        (source_type, source_id),
    )


async def get_active_job() -> dict[str, Any] | None:
    return await db.fetch_one(
        """
        SELECT * FROM rag_index_jobs
        WHERE status IN ('queued', 'running', 'cancelling')
        ORDER BY created_at ASC, id ASC
        LIMIT 1
        """,
        (),
    )


async def update_job(
    job_id: int,
    *,
    status: str,
    message: str | None = None,
    started: bool = False,
    finished: bool = False,
) -> None:
    assignments = ["status = ?", "message = ?"]
    params: list[Any] = [status, message]
    if started:
        assignments.append("started_at = CURRENT_TIMESTAMP")
    if finished:
        assignments.append("finished_at = CURRENT_TIMESTAMP")
    params.append(job_id)
    # Assignment names are fixed within this helper and values remain bound.
    await db.execute(
        f"UPDATE rag_index_jobs SET {', '.join(assignments)} WHERE id = ?",  # nosec B608
        tuple(params),
    )


async def cleanup_finished_jobs() -> int:
    return await db.execute_rowcount(
        """
        DELETE FROM rag_index_jobs
        WHERE status IN ('completed', 'failed', 'cancelled')
        """,
        (),
    )


async def get_job(job_id: int) -> dict[str, Any] | None:
    return await db.fetch_one("SELECT * FROM rag_index_jobs WHERE id = ?", (job_id,))


async def request_job_stop(job_id: int) -> bool:
    rowcount = await db.execute_rowcount(
        """
        UPDATE rag_index_jobs
        SET status = 'cancelling', message = 'Stop requested by an administrator.'
        WHERE id = ? AND status IN ('queued', 'running')
        """,
        (job_id,),
    )
    return rowcount > 0


async def request_all_active_job_stops() -> int:
    return await db.execute_rowcount(
        """
        UPDATE rag_index_jobs
        SET status = 'cancelling', message = 'Stop requested by an administrator.'
        WHERE status IN ('queued', 'running')
        """,
        (),
    )


async def job_stop_requested(job_id: int) -> bool:
    row = await get_job(job_id)
    return str((row or {}).get("status") or "") in {"cancelling", "cancelled"}


async def delete_documents_by_ids(document_ids: Sequence[int]) -> int:
    ids = [int(value) for value in document_ids if value is not None]
    if not ids:
        return 0
    placeholders = ",".join("?" for _ in ids)
    # Placeholder groups are derived only from normalised integer document ids; values remain bound.
    await db.execute(
        f"DELETE FROM rag_relationship_queue WHERE source_document_id IN ({placeholders}) OR target_document_id IN ({placeholders})",  # nosec B608
        tuple(ids + ids),
    )
    await db.execute(
        f"DELETE FROM rag_relationships WHERE source_document_id IN ({placeholders}) OR target_document_id IN ({placeholders})",  # nosec B608
        tuple(ids + ids),
    )
    await db.execute(
        f"DELETE FROM rag_chunks WHERE document_id IN ({placeholders})", tuple(ids)  # nosec B608
    )
    await db.execute(
        f"DELETE FROM rag_documents WHERE id IN ({placeholders})", tuple(ids)  # nosec B608
    )
    await rag_vector_index.remove_documents(ids)
    return len(ids)


async def list_document_ids_for_source(source_type: str, source_ids: Sequence[str | int]) -> list[int]:
    """Return the ids of indexed RAG documents for *source_type* whose ``source_id``
    is one of *source_ids*.

    Used to clean up documents derived from a user's tickets during
    anonymisation (``source_type='tickets'``). Returns an empty list when there
    are no matching source ids.
    """
    normalised = [str(value) for value in source_ids if value is not None and str(value) != ""]
    if not normalised:
        return []
    placeholders = ",".join("?" for _ in normalised)
    rows = await db.fetch_all(
        f"SELECT id FROM rag_documents WHERE source_type = ? AND source_id IN ({placeholders})",  # nosec B608
        tuple([source_type, *normalised]),
    )
    return [int(row["id"]) for row in rows if row.get("id") is not None]


async def list_source_ids(source_type: str, prefix: str) -> list[str]:
    """Source ids of one type that start with ``prefix`` (no LIKE wildcards)."""

    rows = await db.fetch_all(
        "SELECT source_id FROM rag_documents WHERE source_type = ? AND source_id LIKE ?",
        (source_type, f"{prefix}%"),
    )
    return [str(row["source_id"]) for row in rows or []]


async def cleanup_missing_documents(
    active_sources: Mapping[str, set[str]], *, embedding_model: str
) -> int:
    rows = await db.fetch_all(
        "SELECT id, source_type, source_id FROM rag_documents WHERE embedding_model = ?",
        (embedding_model,),
    )
    stale_ids: list[int] = []
    for row in rows or []:
        source_type = str(row.get("source_type") or "")
        source_id = str(row.get("source_id") or "")
        if source_type not in active_sources:
            continue
        if source_id not in active_sources[source_type]:
            stale_ids.append(int(row["id"]))
    return await delete_documents_by_ids(stale_ids)


async def delete_documents_for_sources(source_type: str, source_ids: Sequence[str]) -> int:
    """Permanently remove every indexed document for the given sources."""

    ids = [str(value) for value in source_ids if str(value or "").strip()]
    if not ids:
        return 0
    document_ids: list[int] = []
    # Query in bounded batches; only "?" placeholders are interpolated.
    for start in range(0, len(ids), 500):
        batch = ids[start:start + 500]
        placeholders = ",".join("?" for _ in batch)
        rows = await db.fetch_all(
            "SELECT id FROM rag_documents WHERE source_type = ? AND source_id IN ("  # nosec B608
            + placeholders
            + ")",
            tuple([source_type, *batch]),
        )
        document_ids.extend(int(row["id"]) for row in rows or [])
    return await delete_documents_by_ids(document_ids)
