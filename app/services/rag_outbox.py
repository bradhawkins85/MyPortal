from __future__ import annotations

from datetime import datetime
from typing import Any

from app.core.database import db
from app.core.logging import log_error, log_info
from app.repositories import knowledge_base as kb_repo
from app.repositories import rag_index as rag_repo
from app.repositories import tickets as tickets_repo
from app.services import ai_consent, rag_index

SUPPORTED_SOURCES = frozenset({"tickets", "knowledge_base"})
MAX_ATTEMPTS = 8
CURRENT_PRIORITY = 0
BACKFILL_PRIORITY = 1000


async def enqueue(
    source_type: str,
    source_id: int | str,
    *,
    action: str = "upsert",
    source_updated_at: datetime | None = None,
    priority: int = CURRENT_PRIORITY,
) -> None:
    """Durably coalesce a source change without doing indexing in the request."""
    if source_type not in SUPPORTED_SOURCES or action not in {"upsert", "delete"}:
        raise ValueError("Unsupported RAG outbox event")
    # Service unit tests commonly replace only the source repository. In a real
    # request the source mutation itself cannot succeed without this connection.
    if not db.is_connected():
        return
    if db.is_sqlite():
        sql = """
        INSERT INTO rag_index_outbox
            (source_type, source_id, action, source_updated_at, priority, status, available_at)
        VALUES (?, ?, ?, ?, ?, 'pending', CURRENT_TIMESTAMP)
        ON CONFLICT(source_type, source_id) DO UPDATE SET action = excluded.action,
            source_updated_at = excluded.source_updated_at,
            priority = CASE
                WHEN rag_index_outbox.status IN ('completed', 'failed') THEN excluded.priority
                ELSE MIN(rag_index_outbox.priority, excluded.priority)
            END,
            status = 'pending',
            attempt_count = 0, available_at = CURRENT_TIMESTAMP,
            claimed_at = NULL, completed_at = NULL, last_error = NULL,
            updated_at = CURRENT_TIMESTAMP
        """
    else:
        sql = """
        INSERT INTO rag_index_outbox
            (source_type, source_id, action, source_updated_at, priority, status, available_at)
        VALUES (?, ?, ?, ?, ?, 'pending', CURRENT_TIMESTAMP)
        ON DUPLICATE KEY UPDATE action = VALUES(action),
            source_updated_at = VALUES(source_updated_at),
            priority = CASE
                WHEN status IN ('completed', 'failed') THEN VALUES(priority)
                ELSE LEAST(priority, VALUES(priority))
            END,
            status = 'pending',
            attempt_count = 0, available_at = CURRENT_TIMESTAMP,
            claimed_at = NULL, completed_at = NULL, last_error = NULL,
            updated_at = CURRENT_TIMESTAMP
        """
    await db.execute(
        sql,
        (source_type, str(source_id), action, source_updated_at, priority),
    )


async def _load_source(source_type: str, source_id: str) -> dict[str, Any] | None:
    numeric_id = int(source_id)
    if source_type == "tickets":
        item = await tickets_repo.get_ticket(numeric_id)
        if item:
            item = dict(item)
            item["replies"] = await tickets_repo.list_replies(numeric_id)
            # Requesters who opted out of AI processing stay out of the index,
            # as do replies written by people who opted out.
            prepared = await ai_consent.prepare_rag_source(source_type, item)
            if prepared is None:
                await rag_repo.delete_documents_for_sources(source_type, [str(source_id)])
                return None
            item = dict(prepared)
        return item
    item = await kb_repo.get_article_by_id(numeric_id)
    if item:
        item = dict(item)
        if not item.get("is_published"):
            return None
        item["article_permission_scope"] = item.get("permission_scope")
        item["allowed_company_ids"] = item.get("company_ids") or []
    return item


async def _store_source(
    source_type: str,
    source_id: str,
    item: dict[str, Any] | None,
    *,
    source_updated_at: datetime | None = None,
) -> dict[str, int]:
    """Index one loaded source, or take it out of the index when it is gone."""

    document = rag_index.document_from_source(source_type, item) if item else None
    if document is None:
        deactivated = await rag_repo.deactivate_document(source_type, source_id)
    else:
        await rag_index.index_document(document, source_updated_at=source_updated_at)
        deactivated = 0
    if source_type == "tickets":
        notes = (
            rag_index.internal_note_documents(source_id, item) if item and document else []
        )
        for note in notes:
            await rag_index.index_document(
                note, source_updated_at=source_updated_at, match_relationships=False
            )
        current = {note.source_id for note in notes}
        stale = [
            value
            for value in await rag_repo.list_source_ids("ticket_comments", f"{source_id}:")
            if value not in current
        ]
        if stale:
            await rag_repo.delete_documents_for_sources("ticket_comments", stale)
    return {"indexed": int(document is not None), "deactivated": deactivated}


async def reindex_source(source_type: str, source_id: str) -> dict[str, int]:
    """Synchronously refresh one allowlisted source for an administrator action."""
    if source_type not in SUPPORTED_SOURCES or not str(source_id).isdigit():
        raise ValueError("Unsupported RAG source")
    item = await _load_source(source_type, source_id)
    return await _store_source(
        source_type,
        source_id,
        item,
        source_updated_at=item.get("updated_at") if item else None,
    )


async def process_pending(*, limit: int = 100) -> dict[str, int]:
    """Process persisted work with bounded exponential retry and stale-lease repair."""
    stale_lease = (
        "datetime(CURRENT_TIMESTAMP, '-15 minutes')"
        if db.is_sqlite()
        else "CURRENT_TIMESTAMP - INTERVAL 15 MINUTE"
    )
    await db.execute(
        "UPDATE rag_index_outbox SET status = 'pending', claimed_at = NULL "
        "WHERE status = 'processing' AND claimed_at < " + stale_lease  # nosec B608
    )
    rows = await db.fetch_all(
        """SELECT * FROM rag_index_outbox
           WHERE status = 'pending' AND available_at <= CURRENT_TIMESTAMP
           ORDER BY priority, available_at, id LIMIT ?""",
        (max(1, min(limit, 500)),),
    )
    result = {"processed": 0, "failed": 0, "retried": 0}
    for row in rows:
        claimed = await db.execute_rowcount(
            """UPDATE rag_index_outbox SET status = 'processing', claimed_at = CURRENT_TIMESTAMP
               WHERE id = ? AND status = 'pending'""",
            (row["id"],),
        )
        if not claimed:
            continue
        try:
            item = (
                None
                if row["action"] == "delete"
                else await _load_source(row["source_type"], row["source_id"])
            )
            await _store_source(
                row["source_type"],
                row["source_id"],
                item,
                source_updated_at=row.get("source_updated_at")
                or (item.get("updated_at") if item else None),
            )
            await db.execute(
                """UPDATE rag_index_outbox SET status = 'completed', completed_at = CURRENT_TIMESTAMP,
                   last_error = NULL, updated_at = CURRENT_TIMESTAMP WHERE id = ?""",
                (row["id"],),
            )
            result["processed"] += 1
        except Exception as exc:
            attempts = int(row.get("attempt_count") or 0) + 1
            terminal = attempts >= MAX_ATTEMPTS
            delay = min(3600, 2**attempts * 15)
            availability = (
                "datetime(CURRENT_TIMESTAMP, '+' || ? || ' seconds')"
                if db.is_sqlite()
                else "CURRENT_TIMESTAMP + INTERVAL ? SECOND"
            )
            await db.execute(
                "UPDATE rag_index_outbox SET status = ?, attempt_count = ?, "
                "available_at = "
                + availability  # nosec B608
                + ", last_error = ?, claimed_at = NULL, "
                "updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (
                    "failed" if terminal else "pending",
                    attempts,
                    delay,
                    str(exc)[:2000],
                    row["id"],
                ),
            )
            result["failed" if terminal else "retried"] += 1
            log_error(
                "RAG incremental indexing failed",
                source_type=row["source_type"],
                source_id=row["source_id"],
                attempts=attempts,
            )
    return result


async def reconcile(*, page_size: int = 250) -> dict[str, int]:
    """Queue every existing source behind current indexing work.

    Reconciliation deliberately does not embed records inline.  Persisting the
    complete backfill at the lowest priority lets the incremental worker drain
    new and changed records first while still eventually visiting older data.
    """
    counts = {"queued": 0, "skipped": 0, "failed": 0, "deactivated": 0}
    active: dict[str, set[str]] = {"tickets": set(), "knowledge_base": set()}
    offset = 0
    while True:
        page = await tickets_repo.list_tickets(limit=page_size, offset=offset)
        if not page:
            break
        for item in page:
            source_id = str(item["id"])
            active["tickets"].add(source_id)
            try:
                await enqueue(
                    "tickets",
                    source_id,
                    source_updated_at=item.get("updated_at"),
                    priority=BACKFILL_PRIORITY,
                )
                counts["queued"] += 1
            except Exception as exc:
                counts["failed"] += 1
                log_error(
                    "RAG reconciliation record failed",
                    source_type="tickets",
                    source_id=source_id,
                    error=str(exc),
                )
        offset += len(page)
    articles = await kb_repo.list_articles(include_unpublished=True)
    for item in articles:
        source_id = str(item["id"])
        active["knowledge_base"].add(source_id)
        if not item.get("is_published"):
            await rag_repo.deactivate_document("knowledge_base", source_id)
            counts["skipped"] += 1
            continue
        try:
            await enqueue(
                "knowledge_base",
                source_id,
                source_updated_at=item.get("updated_at"),
                priority=BACKFILL_PRIORITY,
            )
            counts["queued"] += 1
        except Exception as exc:
            counts["failed"] += 1
            log_error(
                "RAG reconciliation record failed",
                source_type="knowledge_base",
                source_id=source_id,
                error=str(exc),
            )
    counts["deactivated"] = await rag_repo.cleanup_missing_documents(
        active, embedding_model=rag_index.embedding_model()
    )
    log_info("RAG reconciliation completed", **counts)
    return counts
