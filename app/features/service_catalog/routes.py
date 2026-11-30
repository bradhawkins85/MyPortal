"""Routes for the service catalog (:mod:`app.services.service_catalog`)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from app.api.dependencies.auth import get_current_user
from app.core.logging import log_error
from app.repositories import service_catalog as repo
from app.security.flash import flash_redirect
from app.services import audit as audit_service
from app.services import service_catalog as catalog
from app.services.scheduling import list_technicians, technician_name

router = APIRouter(tags=["Service catalog"])

PORTAL_PATH = "/service-catalog"
ADMIN_PATH = "/admin/service-catalog"


def _main():
    from app import main as main_module

    return main_module


def _company_id(user: dict[str, Any]) -> int | None:
    try:
        return int(user.get("company_id")) if user.get("company_id") is not None else None
    except (TypeError, ValueError):
        return None


async def _portal_user(request: Request):
    return await _main()._require_menu_page_access(request, "menu.tickets")


async def _enabled_item(item_id: int) -> dict[str, Any]:
    item = await repo.get_item(item_id)
    if not item or not item["is_enabled"]:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Request type not found")
    return item


@router.get(PORTAL_PATH, response_class=HTMLResponse, summary="Service catalog")
async def catalog_page(request: Request):
    user, redirect = await _portal_user(request)
    if redirect:
        return redirect
    return await _main()._render_template("service_catalog/index.html", request, user,
                                          extra={"title": "Request something", "items": await repo.list_items(enabled_only=True)})


async def _render_request(request: Request, user: dict[str, Any], item: dict[str, Any], *,
                          answers: dict[str, Any] | None = None, errors: dict[str, str] | None = None,
                          status_code: int = 200):
    response = await _main()._render_template(
        "service_catalog/request.html", request, user,
        extra={"title": item["name"], "item": item, "answers": answers or {}, "errors": errors or {}})
    response.status_code = status_code
    return response


@router.get(PORTAL_PATH + "/{item_id:int}", response_class=HTMLResponse, summary="A service catalog request form")
async def request_page(item_id: int, request: Request):
    user, redirect = await _portal_user(request)
    if redirect:
        return redirect
    return await _render_request(request, user, await _enabled_item(item_id))


@router.post(PORTAL_PATH + "/{item_id:int}", response_class=HTMLResponse, summary="Raise a service catalog request")
async def submit_request(item_id: int, request: Request):
    user, redirect = await _portal_user(request)
    if redirect:
        return redirect
    item = await _enabled_item(item_id)
    form = await request.form()
    answers = {key[len("answer_"):]: value for key, value in form.items() if key.startswith("answer_")}
    company_id = _company_id(user)
    if company_id is None:
        return await _render_request(request, user, item, answers=answers, status_code=400,
                                     errors={"_": "Select a company before raising a request."})
    try:
        parsed = catalog.parse_answers(item, form)
    except catalog.CatalogError as exc:
        return await _render_request(request, user, item, answers=answers, errors=exc.errors, status_code=400)
    try:
        ticket = await catalog.submit(item, parsed, user=user, company_id=company_id)
    except Exception as exc:  # noqa: BLE001 - show a friendly message, log the cause
        log_error("Service catalog request failed", item_id=item_id, error=str(exc))
        return await _render_request(request, user, item, answers=answers, status_code=500,
                                     errors={"_": "We couldn't raise your request right now. Please try again."})
    return flash_redirect(f"/tickets/{ticket['id']}", f"Request raised: {item['name']}.", "success")


# --------------------------------------------------------------------------- #
# Admin
# --------------------------------------------------------------------------- #


async def _render_admin(request: Request, user: dict[str, Any], *, editing: dict[str, Any] | None = None,
                        errors: dict[str, str] | None = None, status_code: int = 200):
    items = await repo.list_items()
    for item in items:
        item["chips"] = catalog.summary_chips(item)
    technicians = [{"id": int(tech["id"]), "name": technician_name(tech)} for tech in await list_technicians()]
    response = await _main()._render_template(
        "service_catalog/admin.html", request, user,
        extra={"title": "Service catalog", "items": items, "editing": editing, "errors": errors or {},
               "technicians": technicians, "field_types": catalog.FIELD_TYPES, "priorities": catalog.PRIORITIES})
    response.status_code = status_code
    return response


def _editor(item: dict[str, Any] | None, *, duplicate: bool = False) -> dict[str, Any]:
    if item is None:
        return {"id": None, "priority": "normal", "is_enabled": True, "sort_order": 0, "rows": catalog.editor_rows(None)}
    editing = {**item, "rows": catalog.editor_rows(item)}
    if duplicate:
        editing.update(id=None, name=f"{item['name']} (copy)")
    return editing


@router.get(ADMIN_PATH, response_class=HTMLResponse, summary="Manage the service catalog")
async def admin_page(request: Request, item: int | None = Query(default=None, ge=1),
                     duplicate: int | None = Query(default=None, ge=1), new: bool = Query(default=False)):
    user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    editing = None
    if item is not None or duplicate is not None:
        record = await repo.get_item(item or duplicate or 0)
        if not record:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Request type not found")
        editing = _editor(record, duplicate=duplicate is not None)
    elif new:
        editing = _editor(None)
    return await _render_admin(request, user, editing=editing)


async def _save(request: Request, item_id: int | None):
    user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    if item_id is not None and not await repo.get_item(item_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Request type not found")
    form = await request.form()
    technicians = {int(tech["id"]) for tech in await list_technicians()}
    try:
        values = catalog.parse_item(form, technician_ids=technicians)
    except catalog.CatalogError as exc:
        return await _render_admin(request, user, editing=catalog.posted_item(form, item_id), errors=exc.errors,
                                   status_code=400)
    saved = await repo.save_item(item_id, values)
    await audit_service.record(action="service_catalog.save", request=request, user_id=user.get("id"),
                               entity_type="service_catalog_item", entity_id=saved, metadata=values)
    return flash_redirect(ADMIN_PATH, f"Saved {values['name']}.", "success")


@router.post(ADMIN_PATH, response_class=HTMLResponse, summary="Add a request type")
async def create_item(request: Request):
    return await _save(request, None)


@router.post(ADMIN_PATH + "/{item_id:int}", response_class=HTMLResponse, summary="Update a request type")
async def update_item(item_id: int, request: Request):
    return await _save(request, item_id)


@router.post(ADMIN_PATH + "/{item_id:int}/delete", response_class=HTMLResponse, summary="Delete a request type")
async def delete_item(item_id: int, request: Request):
    user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    item = await repo.get_item(item_id)
    if not item:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Request type not found")
    await repo.delete_item(item_id)
    await audit_service.record(action="service_catalog.delete", request=request, user_id=user.get("id"),
                               entity_type="service_catalog_item", entity_id=item_id, metadata={"name": item["name"]})
    return flash_redirect(ADMIN_PATH, f"Deleted {item['name']}. Tickets already raised are unchanged.", "success")


# --------------------------------------------------------------------------- #
# API
# --------------------------------------------------------------------------- #


class CatalogRequestIn(BaseModel):
    answers: dict[str, Any] = Field(default_factory=dict, description="Answers by field key")


@router.get("/api/service-catalog", summary="Request types customers can raise")
async def list_api(_: dict = Depends(get_current_user)):
    return [{"id": item["id"], "name": item["name"], "description": item.get("description"),
             "fields": item["fields"], "requires_approval": item["requires_approval"]}
            for item in await repo.list_items(enabled_only=True)]


@router.post("/api/service-catalog/{item_id}/requests", status_code=status.HTTP_201_CREATED,
             summary="Raise a service catalog request")
async def submit_api(item_id: int, payload: CatalogRequestIn, request: Request,
                     user: dict = Depends(get_current_user)):
    if not await _main()._has_menu_page_access(request, user, "menu.tickets", write=True):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Ticket access required")
    item = await _enabled_item(item_id)
    company_id = _company_id(user)
    if company_id is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="No company associated with the current user")
    form = {f"answer_{key}": ("1" if value is True else "" if value is False else value)
            for key, value in payload.answers.items()}
    try:
        parsed = catalog.parse_answers(item, form)
    except catalog.CatalogError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=exc.errors) from exc
    ticket = await catalog.submit(item, parsed, user=user, company_id=company_id)
    return {"ticket_id": ticket["id"], "ticket_number": ticket.get("ticket_number")}
