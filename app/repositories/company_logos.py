"""Banner and icon images belonging to companies; the files are on disk."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from app.core.database import db


async def list_for_company(company_id: int) -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        "SELECT company_id, kind, storage_name, width, height, size_bytes, content_hash, updated_at "
        "FROM company_logos WHERE company_id = %s ORDER BY kind",
        (company_id,),
    )
    return [dict(row) for row in rows or []]


async def get(company_id: int, kind: str) -> dict[str, Any] | None:
    row = await db.fetch_one(
        "SELECT company_id, kind, storage_name, width, height, size_bytes, content_hash, updated_at "
        "FROM company_logos WHERE company_id = %s AND kind = %s",
        (company_id, kind),
    )
    return dict(row) if row else None


async def save(
    company_id: int,
    kind: str,
    *,
    storage_name: str,
    width: int,
    height: int,
    size_bytes: int,
    content_hash: str,
    uploaded_by: int | None,
) -> dict[str, Any]:
    """Store the company's image of this kind, replacing the one it had."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    if await get(company_id, kind):
        await db.execute(
            "UPDATE company_logos SET storage_name = %s, width = %s, height = %s, size_bytes = %s, "
            "content_hash = %s, uploaded_by = %s, updated_at = %s WHERE company_id = %s AND kind = %s",
            (storage_name, width, height, size_bytes, content_hash, uploaded_by, now, company_id, kind),
        )
    else:
        await db.execute(
            "INSERT INTO company_logos (company_id, kind, storage_name, width, height, size_bytes, "
            "content_hash, uploaded_by, updated_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (company_id, kind, storage_name, width, height, size_bytes, content_hash, uploaded_by, now),
        )
    return (await get(company_id, kind)) or {}


async def delete(company_id: int, kind: str) -> None:
    await db.execute("DELETE FROM company_logos WHERE company_id = %s AND kind = %s", (company_id, kind))
