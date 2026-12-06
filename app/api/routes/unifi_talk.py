"""Read-only Unifi Talk endpoints (contact directory discovery)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from loguru import logger

from app.api.dependencies.auth import require_super_admin
from app.api.dependencies.modules import require_module_enabled
from app.services import unifi_talk_api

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
