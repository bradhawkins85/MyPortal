"""Routes for change management (:mod:`app.services.change_requests`)."""

from __future__ import annotations

from datetime import timezone
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse

from app.api.dependencies.auth import require_helpdesk_technician
from app.repositories import change_requests as repo
from app.repositories import companies as companies_repo
from app.security.flash import flash_redirect
from app.services import audit as audit_service
from app.services import business_hours as business_hours_service
from app.services import change_requests as changes

router = APIRouter(tags=["Change management"])

PAGE_PATH = "/admin/changes"


def _main():
    from app import main as main_module

    return main_module


async def _user(request: Request):
    return await _main()._require_helpdesk_page(request)


def _local(value: Any, zone_name: str) -> str:
    moment = changes.as_utc(value)
    if moment is None:
        return ""
    return moment.replace(tzinfo=timezone.utc).astimezone(ZoneInfo(zone_name)).strftime("%Y-%m-%dT%H:%M")


async def _change(change_id: int) -> dict[str, Any]:
    change = await repo.get_change(change_id)
    if not change:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Change request not found")
    return await changes.refresh(change)


async def _assets_by_company(company_ids: list[int]) -> dict[int, list[dict[str, Any]]]:
    return {company_id: await repo.company_assets(company_id) for company_id in company_ids}


async def _render(request: Request, user: dict[str, Any], *, editing: dict[str, Any] | None = None,
                  errors: dict[str, str] | None = None, company_filter: int | None = None, status_code: int = 200):
    zone_name = business_hours_service.default_timezone_name()
    companies = await companies_repo.list_companies()
    items = [changes.view(await changes.refresh(change)) for change in await repo.list_changes(company_id=company_filter)]
    groups = {
        "open": [item for item in items if item["status"] in ("pending_approval", "approved")],
        "draft": [item for item in items if item["status"] in ("draft", "rejected")],
        "closed": [item for item in items if item["status"] in ("completed", "failed", "cancelled")],
    }
    assets = {}
    if editing is not None and editing.get("company_id"):
        assets = {int(editing["company_id"]): await repo.company_assets(int(editing["company_id"]))}
    response = await _main()._render_template(
        "changes/index.html", request, user,
        extra={"title": "Changes", "groups": groups, "count": len(items), "companies": companies,
               "company_filter": company_filter, "editing": editing, "errors": errors or {}, "assets": assets,
               "change_types": changes.CHANGE_TYPES, "risks": changes.RISKS, "zone_name": zone_name})
    response.status_code = status_code
    return response


@router.get(PAGE_PATH, response_class=HTMLResponse, summary="Change requests")
async def changes_page(request: Request, change: int | None = Query(default=None, ge=1),
                       new: bool = Query(default=False), company_id: int | None = Query(default=None, ge=1)):
    user, redirect = await _user(request)
    if redirect:
        return redirect
    zone_name = business_hours_service.default_timezone_name()
    editing = None
    if change is not None:
        record = await _change(change)
        if record["status"] not in changes.EDITABLE:
            return flash_redirect(f"{PAGE_PATH}/{change}", "Only draft or rejected changes can be edited.", "info")
        editing = {**record, "planned_start_local": _local(record.get("planned_start"), zone_name),
                   "planned_end_local": _local(record.get("planned_end"), zone_name)}
    elif new:
        editing = {"id": None, "company_id": company_id, "change_type": "normal", "risk": "medium",
                   "hold_alerts": True, "asset_ids": []}
    return await _render(request, user, editing=editing, company_filter=company_id if not new else None)


@router.get(PAGE_PATH + "/{change_id:int}", response_class=HTMLResponse, summary="A change request")
async def change_page(change_id: int, request: Request):
    user, redirect = await _user(request)
    if redirect:
        return redirect
    from app.repositories import approval_matrix as approval_repo

    record = await _change(change_id)
    names = {int(asset["id"]): str(asset["name"]) for asset in await repo.company_assets(record["company_id"])}
    workflow = await approval_repo.get_ticket_workflow(int(record["ticket_id"])) if record.get("ticket_id") else None
    return await _main()._render_template(
        "changes/detail.html", request, user,
        extra={"title": f"Change #{change_id}", "change": changes.view(record, names), "workflow": workflow})


async def _save(request: Request, change_id: int | None):
    user, redirect = await _user(request)
    if redirect:
        return redirect
    previous = await _change(change_id) if change_id is not None else None
    if previous is not None and previous["status"] not in changes.EDITABLE:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Only draft or rejected changes can be edited")
    form = await request.form()
    company_ids = {int(company["id"]) for company in await companies_repo.list_companies()}
    chosen = changes._int(form.get("company_id"))
    assets = await _assets_by_company([chosen] if chosen in company_ids else [])
    zone_name = business_hours_service.default_timezone_name()
    try:
        values = changes.parse_form(form, company_ids=company_ids, zone_name=zone_name,
                                    asset_ids_for={key: {int(item["id"]) for item in value} for key, value in assets.items()})
    except changes.ChangeError as exc:
        editing = {"id": change_id, "company_id": chosen, "title": form.get("title") or "",
                   "description": form.get("description") or "", "change_type": form.get("change_type") or "normal",
                   "risk": form.get("risk") or "medium", "impact": form.get("impact") or "",
                   "rollback_plan": form.get("rollback_plan") or "",
                   "planned_start_local": form.get("planned_start") or "", "planned_end_local": form.get("planned_end") or "",
                   "hold_alerts": str(form.get("hold_alerts") or "") in ("1", "on"),
                   "asset_ids": [changes._int(value) for value in form.getlist("asset_ids")]}
        return await _render(request, user, editing=editing, errors=exc.errors, status_code=400)
    if previous is None:
        change_id = await repo.create_change(values, user_id=user.get("id"))
    else:
        await repo.update_change(change_id, values)
    await audit_service.record(action="changes.save", request=request, user_id=user.get("id"),
                               entity_type="change_request", entity_id=change_id,
                               metadata={key: (value.isoformat() if hasattr(value, "isoformat") else value)
                                         for key, value in values.items()})
    return flash_redirect(f"{PAGE_PATH}/{change_id}", f"Saved change #{change_id}.", "success")


@router.post(PAGE_PATH, response_class=HTMLResponse, summary="Add a change request")
async def create_change(request: Request):
    return await _save(request, None)


@router.post(PAGE_PATH + "/{change_id:int}", response_class=HTMLResponse, summary="Update a change request")
async def update_change(change_id: int, request: Request):
    return await _save(request, change_id)


@router.post(PAGE_PATH + "/{change_id:int}/submit", response_class=HTMLResponse, summary="Send a change for approval")
async def submit_change(change_id: int, request: Request):
    user, redirect = await _user(request)
    if redirect:
        return redirect
    change = await _change(change_id)
    try:
        outcome = await changes.submit(change, user_id=int(user["id"]))
    except changes.ChangeError as exc:
        return flash_redirect(f"{PAGE_PATH}/{change_id}", " ".join(exc.errors.values()), "error")
    await audit_service.record(action="changes.submit", request=request, user_id=user.get("id"),
                               entity_type="change_request", entity_id=change_id, metadata={"status": outcome})
    message = ("Sent for approval. The company's approvers decide on its ticket." if outcome == "pending_approval"
               else "Approved: standard changes, and companies without change approval, need no approval.")
    return flash_redirect(f"{PAGE_PATH}/{change_id}", message, "success")


@router.post(PAGE_PATH + "/{change_id:int}/close", response_class=HTMLResponse, summary="Complete or cancel a change")
async def close_change(change_id: int, request: Request):
    user, redirect = await _user(request)
    if redirect:
        return redirect
    change = await _change(change_id)
    form = await request.form()
    result = str(form.get("result") or "")
    try:
        await changes.close(change, status=result, outcome=str(form.get("outcome") or ""))
    except changes.ChangeError as exc:
        return flash_redirect(f"{PAGE_PATH}/{change_id}", " ".join(exc.errors.values()), "error")
    await audit_service.record(action="changes.close", request=request, user_id=user.get("id"),
                               entity_type="change_request", entity_id=change_id, metadata={"status": result})
    label = changes.STATUSES.get(result, ("Closed", ""))[0]
    return flash_redirect(f"{PAGE_PATH}/{change_id}", f"Change #{change_id}: {label}.", "success")


@router.post(PAGE_PATH + "/{change_id:int}/delete", response_class=HTMLResponse, summary="Delete a draft change")
async def delete_change(change_id: int, request: Request):
    user, redirect = await _user(request)
    if redirect:
        return redirect
    change = await _change(change_id)
    if change["status"] != "draft":
        return flash_redirect(f"{PAGE_PATH}/{change_id}", "Only drafts can be deleted; cancel the change instead.",
                              "error")
    await repo.delete_change(change_id)
    await audit_service.record(action="changes.delete", request=request, user_id=user.get("id"),
                               entity_type="change_request", entity_id=change_id, metadata={"title": change["title"]})
    return flash_redirect(PAGE_PATH, "Deleted the draft change.", "success")


def _api(change: dict[str, Any]) -> dict[str, Any]:
    return {key: (value.isoformat() if hasattr(value, "isoformat") else value) for key, value in changes.view(change).items()}


@router.get("/api/changes", summary="Change requests")
async def list_api(company_id: int | None = Query(default=None, ge=1), _: dict = Depends(require_helpdesk_technician)):
    return [_api(await changes.refresh(change)) for change in await repo.list_changes(company_id=company_id)]


@router.get("/api/changes/{change_id}", summary="A change request")
async def get_api(change_id: int, _: dict = Depends(require_helpdesk_technician)):
    return _api(await _change(change_id))
