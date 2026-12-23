from __future__ import annotations

import json
from datetime import datetime, timedelta
from collections.abc import Iterable
from typing import Any

from app.core.database import db

_ENTITY_BATCH = 500


async def create_audit_log(
    *,
    user_id: int | None,
    action: str,
    entity_type: str | None = None,
    entity_id: int | None = None,
    previous_value: Any = None,
    new_value: Any = None,
    metadata: dict[str, Any] | None = None,
    api_key: str | None = None,
    ip_address: str | None = None,
    request_id: str | None = None,
    impersonator_user_id: int | None = None,
) -> None:
    await db.execute(
        """
        INSERT INTO audit_logs (user_id, impersonator_user_id, action, entity_type, entity_id, previous_value, new_value, metadata, api_key, ip_address, request_id, created_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            user_id,
            impersonator_user_id,
            action,
            entity_type,
            entity_id,
            _serialise(previous_value),
            _serialise(new_value),
            _serialise(metadata or {}),
            api_key,
            ip_address,
            request_id,
            datetime.utcnow(),
        ),
    )


async def list_audit_logs(
    *,
    entity_type: str | None = None,
    entity_id: int | None = None,
    user_id: int | None = None,
    impersonator_user_id: int | None = None,
    action: str | None = None,
    metadata_filters: dict[str, Any] | None = None,
    request_id: str | None = None,
    ip_address: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    search: str | None = None,
    limit: int = 200,
    offset: int = 0,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if entity_type:
        clauses.append("al.entity_type = %s")
        params.append(entity_type)
    if entity_id is not None:
        clauses.append("al.entity_id = %s")
        params.append(entity_id)
    if user_id is not None:
        clauses.append("al.user_id = %s")
        params.append(user_id)
    if impersonator_user_id is not None:
        clauses.append("al.impersonator_user_id = %s")
        params.append(impersonator_user_id)
    if action:
        clauses.append("al.action LIKE %s")
        params.append(f"%{action}%")
    if metadata_filters:
        for key, value in metadata_filters.items():
            clauses.append("JSON_UNQUOTE(JSON_EXTRACT(al.metadata, %s)) = %s")
            params.extend([f"$.{key}", str(value)])
    if request_id:
        clauses.append("al.request_id = %s")
        params.append(request_id)
    if ip_address:
        clauses.append("al.ip_address = %s")
        params.append(ip_address)
    if since is not None:
        clauses.append("al.created_at >= %s")
        params.append(since)
    if until is not None:
        clauses.append("al.created_at <= %s")
        params.append(until)
    if search:
        clauses.append(
            "(al.action LIKE %s OR al.entity_type LIKE %s OR u.email LIKE %s OR iu.email LIKE %s)"
        )
        like_value = f"%{search}%"
        params.extend([like_value, like_value, like_value, like_value])
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(int(limit))
    params.append(int(offset))
    rows = await db.fetch_all(
        """
        SELECT al.*, u.email AS user_email, iu.email AS impersonator_email
        FROM audit_logs AS al
        LEFT JOIN users AS u ON u.id = al.user_id
        LEFT JOIN users AS iu ON iu.id = al.impersonator_user_id
        """  # nosec B608
        + where
        + """
        ORDER BY al.created_at DESC
        LIMIT %s OFFSET %s
        """,
        tuple(params),
    )
    return [_normalise(row) for row in rows]


async def list_recent_by_entity(
    entity_type: str, entity_ids: Iterable[int], *, per_entity: int = 50
) -> dict[int, list[dict[str, Any]]]:
    """Return the newest entries for each record, newest first, keyed by record id."""
    identifiers = sorted({int(entity_id) for entity_id in entity_ids})
    grouped: dict[int, list[dict[str, Any]]] = {}
    for start in range(0, len(identifiers), _ENTITY_BATCH):
        batch = identifiers[start:start + _ENTITY_BATCH]
        placeholders = ", ".join(["%s"] * len(batch))
        rows = await db.fetch_all(
            """
            SELECT recent.*, u.email AS user_email, iu.email AS impersonator_email
            FROM (
                SELECT al.*, ROW_NUMBER() OVER (
                    PARTITION BY al.entity_id ORDER BY al.created_at DESC, al.id DESC
                ) AS entry_position
                FROM audit_logs AS al
                WHERE al.entity_type = %s AND al.entity_id IN ("""  # nosec B608
            + placeholders
            + """)
            ) AS recent
            LEFT JOIN users AS u ON u.id = recent.user_id
            LEFT JOIN users AS iu ON iu.id = recent.impersonator_user_id
            WHERE recent.entry_position <= %s
            ORDER BY recent.created_at DESC, recent.id DESC
            """,
            (entity_type, *batch, int(per_entity)),
        )
        for row in rows:
            entry = _normalise(row)
            entry.pop("entry_position", None)
            grouped.setdefault(int(entry["entity_id"]), []).append(entry)
    return grouped


async def count_audit_logs(
    *,
    entity_type: str | None = None,
    entity_id: int | None = None,
    user_id: int | None = None,
    impersonator_user_id: int | None = None,
    action: str | None = None,
    metadata_filters: dict[str, Any] | None = None,
    request_id: str | None = None,
    ip_address: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    search: str | None = None,
) -> int:
    clauses: list[str] = []
    params: list[Any] = []
    if entity_type:
        clauses.append("al.entity_type = %s")
        params.append(entity_type)
    if entity_id is not None:
        clauses.append("al.entity_id = %s")
        params.append(entity_id)
    if user_id is not None:
        clauses.append("al.user_id = %s")
        params.append(user_id)
    if impersonator_user_id is not None:
        clauses.append("al.impersonator_user_id = %s")
        params.append(impersonator_user_id)
    if action:
        clauses.append("al.action LIKE %s")
        params.append(f"%{action}%")
    if metadata_filters:
        for key, value in metadata_filters.items():
            clauses.append("JSON_UNQUOTE(JSON_EXTRACT(al.metadata, %s)) = %s")
            params.extend([f"$.{key}", str(value)])
    if request_id:
        clauses.append("al.request_id = %s")
        params.append(request_id)
    if ip_address:
        clauses.append("al.ip_address = %s")
        params.append(ip_address)
    if since is not None:
        clauses.append("al.created_at >= %s")
        params.append(since)
    if until is not None:
        clauses.append("al.created_at <= %s")
        params.append(until)
    if search:
        clauses.append(
            "(al.action LIKE %s OR al.entity_type LIKE %s"
            " OR al.user_id IN (SELECT u.id FROM users AS u WHERE u.email LIKE %s)"
            " OR al.impersonator_user_id IN (SELECT iu.id FROM users AS iu WHERE iu.email LIKE %s))"
        )
        like_value = f"%{search}%"
        params.extend([like_value, like_value, like_value, like_value])
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    row = await db.fetch_one(
        """
        SELECT COUNT(*) AS total
        FROM audit_logs AS al
        """  # nosec B608
        + where,
        tuple(params),
    )
    if not row:
        return 0
    return int(row.get("total") or 0)


async def list_distinct_actions(limit: int = 200) -> list[str]:
    """Return the most recent distinct ``action`` values for filter UIs."""

    rows = await db.fetch_all(
        """
        SELECT action, MAX(created_at) AS last_seen
        FROM audit_logs
        GROUP BY action
        ORDER BY last_seen DESC
        LIMIT %s
        """,
        (int(limit),),
    )
    return [str(row.get("action")) for row in rows if row.get("action")]


_PRUNE_BATCH_SIZE = 5000


async def prune_audit_logs(*, retention_days: int) -> int:
    """Delete audit_logs rows older than ``retention_days`` days.

    Deletes in batches of ``_PRUNE_BATCH_SIZE`` rows so a first run on a
    large table does not hold a table-level lock for an extended period.

    Returns the total number of rows removed. Set ``retention_days`` to 0
    (or less) to disable pruning - the function becomes a no-op in that case.
    """

    if retention_days is None or retention_days <= 0:
        return 0
    cutoff = datetime.utcnow() - timedelta(days=int(retention_days))
    total_removed = 0
    while True:
        removed = await db.execute_rowcount(
            """
            DELETE FROM audit_logs
            WHERE id IN (
                SELECT id FROM (
                    SELECT id FROM audit_logs
                    WHERE created_at < %s
                    ORDER BY created_at ASC
                    LIMIT %s
                ) AS _batch
            )
            """,
            (cutoff, _PRUNE_BATCH_SIZE),
        )
        total_removed += removed
        if removed < _PRUNE_BATCH_SIZE:
            break
    return total_removed


async def get_audit_log(log_id: int) -> dict[str, Any] | None:
    row = await db.fetch_one(
        """
        SELECT al.*, u.email AS user_email, iu.email AS impersonator_email
        FROM audit_logs AS al
        LEFT JOIN users AS u ON u.id = al.user_id
        LEFT JOIN users AS iu ON iu.id = al.impersonator_user_id
        WHERE al.id = %s
        """,
        (log_id,),
    )
    if not row:
        return None
    return _normalise(row)


def _serialise(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, (str, int, float, bool)):
        return json.dumps(value)
    return json.dumps(value, default=str)


def _deserialise(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return value


def _normalise(row: dict[str, Any]) -> dict[str, Any]:
    return {
        **row,
        "previous_value": _deserialise(row.get("previous_value")),
        "new_value": _deserialise(row.get("new_value")),
        "metadata": _deserialise(row.get("metadata")),
        "created_at": row.get("created_at"),
    }
