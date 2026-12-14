"""Configurable dashboard layout and panel-data API."""

from __future__ import annotations

from typing import Any
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app.api.dependencies.auth import (
    get_current_user,
    require_helpdesk_technician,
    require_super_admin,
)
from app.core.logging import log_error
from app.repositories import companies as company_repo
from app.repositories import company_memberships as membership_repo
from app.repositories import dashboard_layouts as layouts_repo
from app.repositories import reporting as reporting_repo
from app.repositories import roles as roles_repo
from app.repositories import user_companies as user_company_repo
from app.security.menu_permissions import menu_has_access, normalize_menu_permissions
from app.services import audit as audit_service
from app.services import dashboard_layouts as layouts_service
from app.services.system_variables import get_system_variables

router = APIRouter(prefix="/api/dashboard", tags=["Dashboard"])


def _company_id(request: Request) -> int | None:
    value = getattr(request.state, "active_company_id", None)
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


async def _editable(user: dict, request: Request) -> bool:
    """Return whether the active role grants write access to the dashboard."""
    if user.get("is_super_admin"):
        return True

    membership = getattr(request.state, "active_membership", None)
    company_id = _company_id(request) or user.get("company_id")
    if membership is None and company_id is not None:
        try:
            membership = await user_company_repo.get_user_company(
                int(user["id"]), int(company_id)
            )
        except (TypeError, ValueError):
            membership = None
        if membership is not None:
            request.state.active_membership = membership

    permissions = normalize_menu_permissions(
        (membership or {}).get("menu_permissions")
        or (membership or {}).get("permissions")
    )
    return menu_has_access(permissions, "menu.dashboard", write=True)


async def _can_manage_library(user: dict) -> bool:
    """Admins and technicians build and assign shared dashboard layouts."""
    if user.get("is_super_admin"):
        return True
    try:
        return bool(
            await membership_repo.user_has_permission(
                int(user["id"]), "helpdesk.technician"
            )
        )
    except (KeyError, TypeError, ValueError):
        return False


async def _viewer_role_id(user: dict, company_id: int | None) -> int | None:
    """The role the viewer holds in the active company, for tile visibility.

    A super admin previewing a role through the role switcher is treated as
    holding that role.
    """
    selected = user.get("selected_role_id")
    if selected is not None:
        try:
            return int(selected)
        except (TypeError, ValueError):
            return None
    if company_id is None:
        return None
    try:
        membership = await membership_repo.get_membership_by_company_user(
            int(company_id), int(user["id"])
        )
    except (KeyError, TypeError, ValueError):
        return None
    if not membership or membership.get("status") not in (None, "active"):
        return None
    try:
        return int(membership["role_id"])
    except (KeyError, TypeError, ValueError):
        return None


async def _require_editable(user: dict, request: Request) -> None:
    if not await _editable(user, request) and not await _can_manage_library(user):
        raise HTTPException(
            status_code=403,
            detail="Dashboard editing requires Read/Write Dashboard access.",
        )


async def _audit(action: str, user: dict, request: Request, layout_id: int, **metadata):
    try:
        await audit_service.log_action(
            action=action,
            user_id=int(user["id"]),
            entity_type="dashboard_layout",
            entity_id=int(layout_id),
            metadata=metadata or None,
            request=request,
        )
    except Exception as exc:  # pragma: no cover - auditing must not block saving
        log_error("Dashboard layout audit failed", action=action, error=str(exc))


async def _viewer_layout(
    user_id: int, company_id: int | None, editable: bool
) -> tuple[Any, str, str | None]:
    """Pick the layout a viewer sees and say where it came from.

    Order: the editor's personal layout, the library layout assigned to the
    active company, the older per-company layout, the library default, then the
    built-in layout.
    """
    if editable:
        personal = await layouts_repo.get_personal(user_id)
        if personal:
            return personal, "personal", None
    if company_id:
        assigned = await layouts_repo.get_company_assignment(company_id)
        if assigned and assigned.get("layout"):
            return assigned["layout"], "assigned", assigned["name"]
        company = await layouts_repo.get_company(company_id)
        if company:
            return company, "company", None
    default = await layouts_repo.get_default_library()
    if default and default.get("layout"):
        return default["layout"], "default", default["name"]
    return layouts_service.DEFAULT_LAYOUT, "built-in", None


@router.get("")
async def get_dashboard(request: Request, user: dict = Depends(get_current_user)):
    user_id = int(user["id"])
    company_id = _company_id(request)
    editable = await _editable(user, request)
    # Read-only roles must always inherit the layout assigned to their active
    # company.  In particular, do not let an old personal layout continue to
    # override the centrally managed layout after a role loses write access.
    raw, source, layout_name = await _viewer_layout(user_id, company_id, editable)
    try:
        layout = layouts_service.validate_layout(raw)
    except layouts_service.InvalidDashboardLayout:
        layout = layouts_service.validate_layout(layouts_service.DEFAULT_LAYOUT)
        source, layout_name = "built-in", None
    # Role visibility is for shared layouts. A personal layout belongs to its
    # editor, and super admins see every tile so they can manage them.
    filter_roles = (
        source != "personal"
        and not user.get("is_super_admin")
        and any(panel.get("roles") for panel in layout["panels"])
    )
    resolved = await layouts_service.resolve_layout(
        layout,
        company_id=company_id,
        can_run_all=bool(user.get("is_super_admin")),
        user_id=user_id,
        filter_roles=filter_roles,
        role_id=await _viewer_role_id(user, company_id) if filter_roles else None,
    )
    return {
        "layout": resolved,
        "source": source,
        "layout_name": layout_name,
        "editable": editable,
        "can_assign_company": bool(user.get("is_super_admin")),
        "can_manage_library": await _can_manage_library(user),
    }


@router.put("")
async def save_dashboard(
    payload: dict[str, Any], request: Request, user: dict = Depends(get_current_user)
):
    await _require_editable(user, request)
    try:
        layout = layouts_service.validate_layout(payload)
    except layouts_service.InvalidDashboardLayout as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    await layouts_repo.set_personal(int(user["id"]), layout)
    return {"layout": layout, "source": "personal"}


@router.post("/resolve")
async def resolve_dashboard(
    payload: dict[str, Any], request: Request, user: dict = Depends(get_current_user)
):
    """Resolve an edited, unsaved layout so its panels can preview live data."""
    await _require_editable(user, request)
    try:
        layout = layouts_service.validate_layout(payload)
    except layouts_service.InvalidDashboardLayout as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    resolved = await layouts_service.resolve_layout(
        layout,
        company_id=_company_id(request),
        can_run_all=bool(user.get("is_super_admin")),
        user_id=int(user["id"]),
        include_restricted=True,
    )
    return {"layout": resolved}


@router.delete("")
async def reset_dashboard(request: Request, user: dict = Depends(get_current_user)):
    await _require_editable(user, request)
    await layouts_repo.delete_personal(int(user["id"]))
    return {"reset": True}


@router.get("/catalog")
async def dashboard_catalog(request: Request, user: dict = Depends(get_current_user)):
    reports = await (
        reporting_repo.list_queries()
        if user.get("is_super_admin")
        else reporting_repo.list_queries_for_user(int(user["id"]))
    )
    variables = get_system_variables()
    return {
        "reports": [
            {"slug": r["slug"], "name": r["name"], "description": r.get("description")}
            for r in reports
        ],
        "variables": [{"name": k, "preview": v} for k, v in sorted(variables.items())],
        "roles": await _catalog_roles(user, request),
    }


async def _catalog_roles(user: dict, request: Request) -> list[dict[str, Any]]:
    """Roles a dashboard editor may limit tiles to."""
    if not (await _editable(user, request) or await _can_manage_library(user)):
        return []
    return [
        {"id": int(role["id"]), "name": role["name"]}
        for role in await roles_repo.list_roles()
    ]


@router.put("/companies/{company_id}")
async def assign_company_dashboard(
    company_id: int, payload: dict[str, Any], user: dict = Depends(require_super_admin)
):
    try:
        layout = layouts_service.validate_layout(payload)
    except layouts_service.InvalidDashboardLayout as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    await layouts_repo.set_company(company_id, layout, int(user["id"]))
    return {"company_id": company_id, "layout": layout}


class LibraryLayoutPayload(BaseModel):
    name: str = Field(..., max_length=100, description="Layout name shown to staff.")
    description: str | None = Field(None, max_length=255)
    layout: dict[str, Any] = Field(..., description="Dashboard layout with a panels array.")


class LibraryClonePayload(BaseModel):
    name: str | None = Field(None, max_length=100, description="Defaults to '<name> (copy)'.")


class LibraryAssignmentPayload(BaseModel):
    company_ids: list[int] = Field(
        default_factory=list,
        description="Every company that should use this layout. Companies left out fall back to the default.",
    )


def _summary(item: dict[str, Any]) -> dict[str, Any]:
    layout = item.get("layout") or {}
    panels = layout.get("panels") if isinstance(layout, dict) else None
    return {
        "id": item["id"],
        "name": item["name"],
        "description": item.get("description"),
        "is_default": bool(item.get("is_default")),
        "assigned_count": int(item.get("assigned_count") or 0),
        "panel_count": len(panels) if isinstance(panels, list) else 0,
        "updated_at": item.get("updated_at"),
    }


async def _library_or_404(layout_id: int) -> dict[str, Any]:
    item = await layouts_repo.get_library(layout_id)
    if not item:
        raise HTTPException(status_code=404, detail="Dashboard layout not found.")
    return item


def _validated(payload: LibraryLayoutPayload) -> tuple[str, str | None, dict[str, Any]]:
    try:
        name, description = layouts_service.clean_library_details(
            payload.name, payload.description
        )
        layout = layouts_service.validate_layout({**payload.layout, "title": name})
    except layouts_service.InvalidDashboardLayout as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return name, description, layout


@router.get("/library", summary="List shared dashboard layouts")
async def list_library_layouts(_: dict = Depends(require_helpdesk_technician)):
    return {"layouts": [_summary(item) for item in await layouts_repo.list_library()]}


@router.post("/library", status_code=201, summary="Save a new shared dashboard layout")
async def create_library_layout(
    payload: LibraryLayoutPayload,
    request: Request,
    user: dict = Depends(require_helpdesk_technician),
):
    name, description, layout = _validated(payload)
    layout_id = await layouts_repo.create_library(name, description, layout, int(user["id"]))
    await _audit("dashboard.layout.create", user, request, layout_id, name=name)
    return _summary(await _library_or_404(layout_id))


@router.get("/library/{layout_id}", summary="Load a shared dashboard layout")
async def get_library_layout(
    layout_id: int, request: Request, user: dict = Depends(require_helpdesk_technician)
):
    item = await _library_or_404(layout_id)
    try:
        layout = layouts_service.validate_layout(item.get("layout"))
    except layouts_service.InvalidDashboardLayout as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    resolved = await layouts_service.resolve_layout(
        layout,
        company_id=_company_id(request),
        can_run_all=bool(user.get("is_super_admin")),
        user_id=int(user["id"]),
        include_restricted=True,
    )
    return {
        **_summary(item),
        "layout": resolved,
        "company_ids": await layouts_repo.list_assigned_company_ids(layout_id),
    }


@router.put("/library/{layout_id}", summary="Update a shared dashboard layout")
async def update_library_layout(
    layout_id: int,
    payload: LibraryLayoutPayload,
    request: Request,
    user: dict = Depends(require_helpdesk_technician),
):
    await _library_or_404(layout_id)
    name, description, layout = _validated(payload)
    await layouts_repo.update_library(layout_id, name, description, layout, int(user["id"]))
    await _audit("dashboard.layout.update", user, request, layout_id, name=name)
    return _summary(await _library_or_404(layout_id))


@router.post(
    "/library/{layout_id}/clone",
    status_code=201,
    summary="Clone a shared dashboard layout",
)
async def clone_library_layout(
    layout_id: int,
    request: Request,
    payload: LibraryClonePayload | None = None,
    user: dict = Depends(require_helpdesk_technician),
):
    source = await _library_or_404(layout_id)
    existing = {item["name"] for item in await layouts_repo.list_library()}
    requested = (payload.name if payload else None) or layouts_service.clone_name(
        source["name"], existing
    )
    clone = LibraryLayoutPayload(
        name=requested, description=source.get("description"), layout=source.get("layout") or {}
    )
    name, description, layout = _validated(clone)
    new_id = await layouts_repo.create_library(name, description, layout, int(user["id"]))
    await _audit(
        "dashboard.layout.clone", user, request, new_id, name=name, source_id=layout_id
    )
    return _summary(await _library_or_404(new_id))


@router.delete("/library/{layout_id}", summary="Delete a shared dashboard layout")
async def delete_library_layout(
    layout_id: int, request: Request, user: dict = Depends(require_helpdesk_technician)
):
    item = await _library_or_404(layout_id)
    await layouts_repo.delete_library(layout_id)
    await _audit("dashboard.layout.delete", user, request, layout_id, name=item["name"])
    return {"deleted": True}


@router.put(
    "/library/{layout_id}/default",
    summary="Make this the default layout for companies with no assignment",
)
async def set_default_library_layout(
    layout_id: int, request: Request, user: dict = Depends(require_helpdesk_technician)
):
    item = await _library_or_404(layout_id)
    await layouts_repo.set_default_library(layout_id)
    await _audit("dashboard.layout.update", user, request, layout_id, name=item["name"], is_default=True)
    return {"default_id": layout_id}


@router.delete(
    "/library/{layout_id}/default",
    summary="Stop using this layout as the default",
)
async def clear_default_library_layout(
    layout_id: int, request: Request, user: dict = Depends(require_helpdesk_technician)
):
    item = await _library_or_404(layout_id)
    if item.get("is_default"):
        await layouts_repo.set_default_library(None)
        await _audit("dashboard.layout.update", user, request, layout_id, name=item["name"], is_default=False)
    return {"default_id": None}


@router.get(
    "/library-companies",
    summary="List companies with the shared dashboard layout each one uses",
)
async def list_library_companies(_: dict = Depends(require_helpdesk_technician)):
    assignments = await layouts_repo.list_assignments()
    companies = await company_repo.list_companies()
    return {
        "companies": [
            {
                "id": int(company["id"]),
                "name": company.get("name") or f"Company {company['id']}",
                "layout_id": assignments.get(int(company["id"])),
            }
            for company in companies
            if company.get("id") is not None
        ]
    }


@router.put(
    "/library/{layout_id}/companies",
    summary="Choose which companies use a shared dashboard layout",
)
async def assign_library_layout(
    layout_id: int,
    payload: LibraryAssignmentPayload,
    request: Request,
    user: dict = Depends(require_helpdesk_technician),
):
    item = await _library_or_404(layout_id)
    known = {int(company["id"]) for company in await company_repo.list_companies(include_archived=True)}
    unknown = sorted(set(payload.company_ids) - known)
    if unknown:
        raise HTTPException(status_code=422, detail=f"Unknown company IDs: {unknown}")
    await layouts_repo.assign_companies(layout_id, payload.company_ids, int(user["id"]))
    company_ids = await layouts_repo.list_assigned_company_ids(layout_id)
    await _audit(
        "dashboard.layout.assign", user, request, layout_id, name=item["name"], company_ids=company_ids
    )
    return {"layout_id": layout_id, "company_ids": company_ids}
