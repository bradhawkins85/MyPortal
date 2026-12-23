"""Banner and icon images belonging to companies; the files are on disk."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from app.core.database import db


async def list_for_company(company_id: int) -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        "SELECT company_id, kind, storage_name, width, height, size_bytes, content_hash, source_host, updated_at "
        "FROM company_logos WHERE company_id = %s ORDER BY kind",
        (company_id,),
    )
    return [dict(row) for row in rows or []]


async def get(company_id: int, kind: str) -> dict[str, Any] | None:
    row = await db.fetch_one(
        "SELECT company_id, kind, storage_name, width, height, size_bytes, content_hash, source_host, updated_at "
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
            "content_hash = %s, uploaded_by = %s, source_host = NULL, updated_at = %s WHERE company_id = %s AND kind = %s",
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


async def save_found_icon(
    company_id: int,
    *,
    replacing: str | None,
    source_host: str,
    storage_name: str,
    width: int,
    height: int,
    size_bytes: int,
    content_hash: str,
) -> bool:
    """Store an icon found on ``source_host``, never over an uploaded one.

    ``replacing`` is the storage name of the found icon it takes over from, or
    ``None`` when the company had no icon. ``False`` when that has changed.
    """
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    if replacing:
        return await db.execute_rowcount(
            "UPDATE company_logos SET storage_name = %s, width = %s, height = %s, size_bytes = %s, "
            "content_hash = %s, source_host = %s, uploaded_by = NULL, updated_at = %s "
            "WHERE company_id = %s AND kind = 'icon' AND storage_name = %s AND source_host IS NOT NULL",
            (storage_name, width, height, size_bytes, content_hash, source_host, now, company_id, replacing),
        ) > 0
    try:
        await db.execute(
            "INSERT INTO company_logos (company_id, kind, storage_name, width, height, size_bytes, "
            "content_hash, source_host, updated_at) VALUES (%s, 'icon', %s, %s, %s, %s, %s, %s, %s)",
            (company_id, storage_name, width, height, size_bytes, content_hash, source_host, now),
        )
    except Exception:
        if await get(company_id, "icon"):  # one was uploaded in the meantime
            return False
        raise
    return True


async def get_icon_search(company_id: int) -> dict[str, Any] | None:
    row = await db.fetch_one(
        "SELECT company_id, domains_hash, searched_at, removed FROM company_icon_searches WHERE company_id = %s",
        (company_id,),
    )
    return dict(row) if row else None


async def icon_search_is_current(company_id: int, domains_hash: str, since: datetime) -> bool:
    """Whether these domains have been searched after ``since``."""
    row = await db.fetch_one(
        "SELECT company_id FROM company_icon_searches "
        "WHERE company_id = %s AND domains_hash = %s AND searched_at > %s",
        (company_id, domains_hash, since),
    )
    return row is not None


async def record_icon_search(company_id: int, domains_hash: str) -> None:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    if await get_icon_search(company_id):
        await db.execute(
            "UPDATE company_icon_searches SET domains_hash = %s, searched_at = %s WHERE company_id = %s",
            (domains_hash, now, company_id),
        )
    else:
        await db.execute(
            "INSERT INTO company_icon_searches (company_id, domains_hash, searched_at) VALUES (%s, %s, %s)",
            (company_id, domains_hash, now),
        )


async def mark_icon_removed(company_id: int) -> None:
    """Stop looking for an icon by itself: someone removed the company's icon."""
    if await get_icon_search(company_id):
        await db.execute("UPDATE company_icon_searches SET removed = 1 WHERE company_id = %s", (company_id,))
    else:
        await db.execute("INSERT INTO company_icon_searches (company_id, removed) VALUES (%s, 1)", (company_id,))


async def list_companies_missing_icon() -> list[int]:
    """Active companies without an icon, leaving out those whose icon was removed."""
    rows = await db.fetch_all(
        "SELECT c.id FROM companies c "
        "LEFT JOIN company_logos l ON l.company_id = c.id AND l.kind = 'icon' "
        "LEFT JOIN company_icon_searches s ON s.company_id = c.id "
        "WHERE l.id IS NULL AND COALESCE(s.removed, 0) = 0 "
        "AND COALESCE(c.archived, 0) = 0 AND COALESCE(c.pending_approval, 0) = 0 ORDER BY c.id"
    )
    return [int(row["id"]) for row in rows or []]


async def list_site_contact_emails(company_id: int) -> list[str]:
    """Emails of the site contacts given when the client was onboarded."""
    rows = await db.fetch_all(
        "SELECT s.email FROM company_site_profiles p JOIN staff s ON s.id = p.primary_contact_staff_id "
        "WHERE p.company_id = %s ORDER BY p.address_id",
        (company_id,),
    )
    return [str(row["email"]) for row in rows or [] if row["email"]]
