"""Adding, replacing and removing company banners and icons."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import HTTPException, UploadFile

from app.repositories import company_logos as logos_repo
from app.services import company_logo_files as files
from app.services import unifi_talk_contact_sync


def _changed(kind: str) -> None:
    if kind == "icon":
        unifi_talk_contact_sync.request_sync()


async def save_logo(company_id: int, kind: str, upload: UploadFile, *, user_id: int | None) -> dict[str, Any]:
    """Validate and store an upload as the company's banner or icon."""
    files.require_kind(kind)
    try:
        data = await upload.read(files.MAX_BYTES + 1)
    finally:
        await upload.close()
    if len(data) > files.MAX_BYTES:
        raise HTTPException(status_code=413, detail="The image is larger than the 5 MB limit.")
    previous = await logos_repo.get(company_id, kind)
    stored = await asyncio.to_thread(files.store, data, company_id, kind)
    try:
        saved = await logos_repo.save(company_id, kind, **stored, uploaded_by=user_id)
    except Exception:
        files.logo_path({**stored, "company_id": company_id}).unlink(missing_ok=True)
        raise
    if previous:
        files.logo_path(previous).unlink(missing_ok=True)
    _changed(kind)
    return saved


async def remove_logo(company_id: int, kind: str) -> bool:
    """Remove the company's banner or icon; ``False`` when it has none."""
    files.require_kind(kind)
    logo = await logos_repo.get(company_id, kind)
    if not logo:
        return False
    if kind == "icon":
        await logos_repo.mark_icon_removed(company_id)
    await logos_repo.delete(company_id, kind)
    files.logo_path(logo).unlink(missing_ok=True)
    _changed(kind)
    return True


async def save_found_icon(company_id: int, data: bytes, source_host: str, *, replacing: str | None) -> bool:
    """Store an icon found on the company's website, unless one was uploaded.

    ``replacing`` is the storage name of the found icon it takes over from.
    """
    stored = await asyncio.to_thread(files.store, data, company_id, "icon", from_website=True)
    saved = False
    try:
        saved = await logos_repo.save_found_icon(
            company_id, replacing=replacing, source_host=source_host, **stored
        )
    finally:
        if not saved:
            files.logo_path({**stored, "company_id": company_id}).unlink(missing_ok=True)
    if saved:
        if replacing:
            files.logo_path({"company_id": company_id, "storage_name": replacing}).unlink(missing_ok=True)
        _changed("icon")
    return saved
