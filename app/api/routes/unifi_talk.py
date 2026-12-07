"""Unifi Talk endpoints: read the contact directory and sync staff to it."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import HTMLResponse
from loguru import logger

from app.api.dependencies.auth import require_super_admin
from app.api.dependencies.modules import require_module_enabled
from app.security.flash import flash_redirect
from app.services import audit as audit_service
from app.services import modules as modules_service
from app.services import unifi_talk_api, unifi_talk_contact_sync

router = APIRouter(
    prefix="/api/integration-modules/unifi-talk",
    tags=["Unifi Talk"],
)


@router.get(
    "/contacts",
    summary="Read the Unifi Talk contact directory",
    description=(
        "Signs in to the Unifi console with the module's local console account "
        "and GETs the Talk contact endpoints (`/proxy/talk/api/contacts` and "
        "`/proxy/talk/api/contact_list`). Returns each endpoint's HTTP status, "
        "raw JSON and a summary of its shape. Read-only: nothing on the phone "
        "system is created, changed or deleted."
    ),
)
async def read_contacts(
    _user: dict = Depends(require_super_admin),
    module: dict[str, Any] = Depends(require_module_enabled("unifi-talk")),
) -> dict[str, Any]:
    settings = module.get("settings") or {}
    try:
        return await unifi_talk_api.fetch_contacts(settings)
    except unifi_talk_api.UnifiTalkConfigurationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except unifi_talk_api.UnifiTalkAPIError as exc:
        logger.warning("Unifi Talk contact read failed", error=str(exc))
        # 424, not 502: nginx replaces 502/503/504 on /api/ with its
        # "upgrade in progress" page, which would hide the console's answer.
        raise HTTPException(status_code=status.HTTP_424_FAILED_DEPENDENCY, detail=str(exc)) from exc


@router.get(
    "/contacts/sync-preview",
    summary="Preview the staff to Unifi Talk contact sync",
    description=(
        "Signs in to the Unifi console, reads its contacts and lists what a sync "
        "would do for every enabled staff member: create, update, link (an "
        "existing Talk contact with the same number or email) or delete. "
        "Nothing is changed in Talk or MyPortal."
    ),
)
async def preview_contact_sync(
    _user: dict = Depends(require_super_admin),
    module: dict[str, Any] = Depends(require_module_enabled("unifi-talk")),
) -> dict[str, Any]:
    try:
        return await unifi_talk_contact_sync.sync_contacts(
            module.get("settings") or {}, dry_run=True
        )
    except unifi_talk_api.UnifiTalkConfigurationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except unifi_talk_api.UnifiTalkAPIError as exc:
        logger.warning("Unifi Talk contact sync preview failed", error=str(exc))
        raise HTTPException(status_code=status.HTTP_424_FAILED_DEPENDENCY, detail=str(exc)) from exc


@router.post(
    "/contacts/sync",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Sync staff to Unifi Talk contacts now",
    description=(
        "Starts a sync in the background: creates, updates and deletes the Talk "
        "contacts linked to enabled staff. Runs even when automatic contact "
        "sync is turned off. Contacts not linked to staff are never changed."
    ),
)
async def run_contact_sync(
    request: Request,
    current_user: dict = Depends(require_super_admin),
    _module: dict[str, Any] = Depends(require_module_enabled("unifi-talk")),
) -> dict[str, str]:
    await _queue_manual_sync(request, current_user)
    return {"status": "queued"}


admin_router = APIRouter(tags=["Unifi Talk"], include_in_schema=False)


@admin_router.post("/admin/modules/unifi-talk/sync-contacts", response_class=HTMLResponse)
async def admin_run_contact_sync(request: Request):
    from app import main as main_module

    current_user, redirect = await main_module._require_super_admin_page(request)
    if redirect:
        return redirect
    module = await modules_service.get_module("unifi-talk")
    if not module or not module.get("enabled"):
        return flash_redirect("/admin/modules", "Enable the Unifi Talk module first.", "error")
    await _queue_manual_sync(request, current_user)
    return flash_redirect(
        "/admin/modules",
        "Unifi Talk contact sync started. Results are in the application log.",
        "success",
    )


async def _queue_manual_sync(request: Request, user: dict) -> None:
    unifi_talk_contact_sync.request_sync(automatic=False)
    await audit_service.record(
        action="integration.unifi_talk.contact_sync",
        request=request,
        user_id=int(user["id"]),
        entity_type="integration_module",
        metadata={"module": "unifi-talk"},
    )
