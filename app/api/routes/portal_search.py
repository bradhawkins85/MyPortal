"""Quick search across the portal, used by the *Find anything* box."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query, Request

from app.api.dependencies.auth import get_current_user
from app.services import portal_search

router = APIRouter(prefix="/api/search", tags=["Search"])


@router.get("/quick", summary="Find records by words or meaning")
async def quick_search(
    request: Request,
    q: str = Query(max_length=portal_search.MAX_QUERY, description="What to look for (at least two characters)"),
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    """Matching records the signed-in person may open, grouped by kind."""

    return {
        "groups": await portal_search.find(
            q, current_user,
            memberships=getattr(request.state, "available_companies", None) or [],
            active_company_id=getattr(request.state, "active_company_id", None),
        )
    }
