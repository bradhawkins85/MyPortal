"""Routes for on-call rotas and escalation policies (:mod:`app.services.on_call`).

Technicians see who is on call, open pages and the rotas and policies, add
cover (an override) and acknowledge pages; super admins change rotas and
policies.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse

from app.api.dependencies.auth import require_helpdesk_technician
from app.repositories import companies as companies_repo
from app.repositories import on_call as repo
from app.security.flash import flash_redirect
from app.services import audit as audit_service
from app.services import business_hours as business_hours_service
from app.services import on_call
from app.services.scheduling import list_technicians, technician_name

router = APIRouter(tags=["On call"])

PAGE_PATH = "/admin/on-call"


def _main():
    from app import main as main_module

    return main_module


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _audit(values: dict[str, Any]) -> dict[str, Any]:
    return {key: value.isoformat() if hasattr(value, "isoformat") else value for key, value in values.items()}


async def _page_user(request: Request, *, edit: bool = False):
    user, redirect = await _main()._require_helpdesk_page(request)
    if redirect:
        return None, redirect
    if edit and not user.get("is_super_admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only super admins change rotas and policies")
    return user, None


def _rota_editor(rota: dict[str, Any] | None, form: Any = None) -> dict[str, Any]:
    if form is not None:
        members = [int(value) for value in form.getlist("member_ids") if str(value).isdigit()]
        return {"id": rota["id"] if rota else None, "name": form.get("name") or "",
                "timezone": form.get("timezone") or "", "handover_time": form.get("handover_time") or "09:00",
                "shift_days": form.get("shift_days") or "7", "starts_on": form.get("starts_on") or "",
                "member_ids": members,
                "positions": {user_id: form.get(f"position_{user_id}") or "" for user_id in members}}
    if rota is None:
        return {"id": None, "handover_time": "09:00", "shift_days": 7, "member_ids": [], "positions": {},
                "starts_on": _utcnow().date().isoformat(), "timezone": business_hours_service.default_timezone_name()}
    return {**rota, "starts_on": str(rota["starts_on"])[:10],
            "positions": {user_id: index + 1 for index, user_id in enumerate(rota["member_ids"])}}


def _policy_editor(policy: dict[str, Any] | None, form: Any = None) -> dict[str, Any]:
    if form is not None:
        steps = [{"target": form.get(f"step_{index}_target") or "", "user_id": on_call._int(form.get(f"step_{index}_user_id")),
                  "after_minutes": form.get(f"step_{index}_after") or ""} for index in range(on_call.MAX_STEPS)]
        return {"id": policy["id"] if policy else None, "name": form.get("name") or "",
                "rota_id": on_call._int(form.get("rota_id")), "company_id": form.get("company_id") or "all",
                "priorities": form.getlist("priorities"),
                "outside_hours_only": str(form.get("outside_hours_only") or "") in ("1", "on"),
                "is_enabled": str(form.get("is_enabled") or "") in ("1", "on"), "steps": steps}
    if policy is None:
        return {"id": None, "priorities": ["urgent", "high"], "outside_hours_only": True, "is_enabled": True,
                "company_id": "all", "steps": [{"target": "on_call", "after_minutes": 0},
                                              {"target": "next", "after_minutes": 15}]}
    return {**policy, "company_id": policy["company_id"] or "all"}


async def _render(request: Request, user: dict[str, Any], *, rota_editing: dict[str, Any] | None = None,
                  policy_editing: dict[str, Any] | None = None, cover_for: dict[str, Any] | None = None,
                  errors: dict[str, str] | None = None, status_code: int = 200):
    now = _utcnow()
    technicians = await list_technicians()
    people = on_call.names(technicians)
    rotas = await repo.list_rotas()
    overrides = await repo.list_overrides([rota["id"] for rota in rotas], ending_after=now)
    for rota in rotas:
        rota["now"] = on_call.on_call_at(rota, overrides, now)
        rota["upcoming"] = on_call.upcoming_shifts(rota, now)
        rota["overrides"] = [item for item in overrides if int(item["rota_id"]) == rota["id"]]
        rota["member_names"] = [people.get(user_id, f"User {user_id}") for user_id in rota["member_ids"]]
    policies = await repo.list_policies()
    for policy in policies:
        policy["summary"] = on_call.describe_policy(policy, people)
    pages = await repo.list_open_pages()
    for page in pages:
        page["paged_names"] = [people.get(user_id, f"User {user_id}") for user_id in page["paged_user_ids"]]
    response = await _main()._render_template(
        "on_call/index.html", request, user,
        extra={
            "title": "On call",
            "rotas": rotas, "policies": policies, "pages": pages, "people": people,
            "technicians": [{"id": int(tech["id"]), "name": technician_name(tech)} for tech in technicians],
            "companies": await companies_repo.list_companies(),
            "can_edit": bool(user.get("is_super_admin")),
            "rota_editing": rota_editing, "policy_editing": policy_editing, "cover_for": cover_for,
            "errors": errors or {}, "targets": on_call.TARGETS, "priorities": on_call.PRIORITIES,
            "max_steps": on_call.MAX_STEPS, "timezones": business_hours_service.timezone_options(),
            "now": now,
        },
    )
    response.status_code = status_code
    return response


@router.get(PAGE_PATH, response_class=HTMLResponse, summary="On-call rotas and escalation")
async def on_call_page(request: Request, rota: int | None = Query(default=None, ge=1),
                       policy: int | None = Query(default=None, ge=1), cover: int | None = Query(default=None, ge=1),
                       new: str | None = Query(default=None, pattern="^(rota|policy)$")):
    user, redirect = await _page_user(request)
    if redirect:
        return redirect
    is_admin = bool(user.get("is_super_admin"))
    rota_editing = policy_editing = cover_for = None
    if is_admin and rota is not None:
        record = await repo.get_rota(rota)
        if not record:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Rota not found")
        rota_editing = _rota_editor(record)
    elif is_admin and policy is not None:
        record = await repo.get_policy(policy)
        if not record:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Policy not found")
        policy_editing = _policy_editor(record)
    elif is_admin and new == "rota":
        rota_editing = _rota_editor(None)
    elif is_admin and new == "policy":
        policy_editing = _policy_editor(None)
    elif cover is not None:
        cover_for = await repo.get_rota(cover)
        if not cover_for:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Rota not found")
    return await _render(request, user, rota_editing=rota_editing, policy_editing=policy_editing, cover_for=cover_for)


async def _technician_ids() -> set[int]:
    return {int(tech["id"]) for tech in await list_technicians()}


async def _save_rota(request: Request, rota_id: int | None):
    user, redirect = await _page_user(request, edit=True)
    if redirect:
        return redirect
    previous = await repo.get_rota(rota_id) if rota_id is not None else None
    if rota_id is not None and not previous:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Rota not found")
    form = await request.form()
    try:
        values = on_call.parse_rota(form, technician_ids=await _technician_ids())
    except on_call.OnCallError as exc:
        return await _render(request, user, rota_editing=_rota_editor(previous, form), errors=exc.errors,
                             status_code=400)
    saved = await repo.save_rota(rota_id, values)
    await audit_service.record(action="on_call.rota.save", request=request, user_id=user.get("id"),
                               entity_type="on_call_rota", entity_id=saved, metadata=_audit(values))
    return flash_redirect(PAGE_PATH, f"Saved rota {values['name']}.", "success")


@router.post(PAGE_PATH + "/rotas", response_class=HTMLResponse, summary="Add an on-call rota")
async def create_rota(request: Request):
    return await _save_rota(request, None)


@router.post(PAGE_PATH + "/rotas/{rota_id:int}", response_class=HTMLResponse, summary="Update an on-call rota")
async def update_rota(rota_id: int, request: Request):
    return await _save_rota(request, rota_id)


@router.post(PAGE_PATH + "/rotas/{rota_id:int}/delete", response_class=HTMLResponse, summary="Delete an on-call rota")
async def delete_rota(rota_id: int, request: Request):
    user, redirect = await _page_user(request, edit=True)
    if redirect:
        return redirect
    rota = await repo.get_rota(rota_id)
    if not rota:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Rota not found")
    await repo.delete_rota(rota_id)
    await audit_service.record(action="on_call.rota.delete", request=request, user_id=user.get("id"),
                               entity_type="on_call_rota", entity_id=rota_id, metadata={"name": rota["name"]})
    return flash_redirect(PAGE_PATH, f"Deleted rota {rota['name']}. Policies that used it page named technicians only.",
                          "success")


@router.post(PAGE_PATH + "/rotas/{rota_id:int}/overrides", response_class=HTMLResponse, summary="Add on-call cover")
async def add_override(rota_id: int, request: Request):
    user, redirect = await _page_user(request)
    if redirect:
        return redirect
    rota = await repo.get_rota(rota_id)
    if not rota:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Rota not found")
    form = await request.form()
    try:
        values = on_call.parse_override(form, technician_ids=await _technician_ids(), zone=on_call._zone(rota["timezone"]))
    except on_call.OnCallError as exc:
        return await _render(request, user, cover_for=rota, errors=exc.errors, status_code=400)
    if not user.get("is_super_admin") and int(values["user_id"]) != int(user["id"]):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You can only add cover for yourself")
    override_id = await repo.add_override(rota_id=rota_id, created_by_user_id=user.get("id"), **values)
    await audit_service.record(action="on_call.override.add", request=request, user_id=user.get("id"),
                               entity_type="on_call_override", entity_id=override_id,
                               metadata=_audit({"rota_id": rota_id, **values}))
    return flash_redirect(PAGE_PATH, f"Added cover on {rota['name']}.", "success")


@router.post(PAGE_PATH + "/overrides/{override_id:int}/delete", response_class=HTMLResponse, summary="Remove on-call cover")
async def delete_override(override_id: int, request: Request):
    user, redirect = await _page_user(request)
    if redirect:
        return redirect
    override = await repo.get_override(override_id)
    if not override:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Cover not found")
    if not user.get("is_super_admin") and int(override["user_id"]) != int(user["id"]):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You can only remove your own cover")
    await repo.delete_override(override_id)
    await audit_service.record(action="on_call.override.delete", request=request, user_id=user.get("id"),
                               entity_type="on_call_override", entity_id=override_id, metadata=_audit(override))
    return flash_redirect(PAGE_PATH, "Removed the cover.", "success")


async def _save_policy(request: Request, policy_id: int | None):
    user, redirect = await _page_user(request, edit=True)
    if redirect:
        return redirect
    previous = await repo.get_policy(policy_id) if policy_id is not None else None
    if policy_id is not None and not previous:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Policy not found")
    form = await request.form()
    try:
        values = on_call.parse_policy(
            form, rota_ids={rota["id"] for rota in await repo.list_rotas()},
            company_ids={int(company["id"]) for company in await companies_repo.list_companies()},
            technician_ids=await _technician_ids())
    except on_call.OnCallError as exc:
        return await _render(request, user, policy_editing=_policy_editor(previous, form), errors=exc.errors,
                             status_code=400)
    saved = await repo.save_policy(policy_id, values)
    await audit_service.record(action="on_call.policy.save", request=request, user_id=user.get("id"),
                               entity_type="on_call_policy", entity_id=saved, metadata=values)
    return flash_redirect(PAGE_PATH, f"Saved policy {values['name']}.", "success")


@router.post(PAGE_PATH + "/policies", response_class=HTMLResponse, summary="Add an escalation policy")
async def create_policy(request: Request):
    return await _save_policy(request, None)


@router.post(PAGE_PATH + "/policies/{policy_id:int}", response_class=HTMLResponse, summary="Update an escalation policy")
async def update_policy(policy_id: int, request: Request):
    return await _save_policy(request, policy_id)


@router.post(PAGE_PATH + "/policies/{policy_id:int}/delete", response_class=HTMLResponse,
             summary="Delete an escalation policy")
async def delete_policy(policy_id: int, request: Request):
    user, redirect = await _page_user(request, edit=True)
    if redirect:
        return redirect
    policy = await repo.get_policy(policy_id)
    if not policy:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Policy not found")
    await repo.delete_policy(policy_id)
    await audit_service.record(action="on_call.policy.delete", request=request, user_id=user.get("id"),
                               entity_type="on_call_policy", entity_id=policy_id, metadata={"name": policy["name"]})
    return flash_redirect(PAGE_PATH, f"Deleted policy {policy['name']}.", "success")


@router.post(PAGE_PATH + "/pages/{page_id:int}/acknowledge", response_class=HTMLResponse, summary="Acknowledge a page")
async def acknowledge_page(page_id: int, request: Request):
    user, redirect = await _page_user(request)
    if redirect:
        return redirect
    if not await on_call.acknowledge(page_id, int(user["id"])):
        return flash_redirect(PAGE_PATH, "That page was already acknowledged.", "info")
    await audit_service.record(action="on_call.page.acknowledge", request=request, user_id=user.get("id"),
                               entity_type="on_call_page", entity_id=page_id, metadata={})
    return flash_redirect(PAGE_PATH, "Acknowledged. Nobody else will be paged for it.", "success")


# --------------------------------------------------------------------------- #
# API
# --------------------------------------------------------------------------- #


def _iso(value: Any) -> Any:
    return value.isoformat() if hasattr(value, "isoformat") else value


@router.get("/api/on-call/now", summary="Who is on call on each rota")
async def on_call_now_api(_: dict = Depends(require_helpdesk_technician)):
    now = _utcnow()
    people = on_call.names(await list_technicians())
    rotas = await repo.list_rotas()
    overrides = await repo.list_overrides([rota["id"] for rota in rotas], ending_after=now)
    result = []
    for rota in rotas:
        current = on_call.on_call_at(rota, overrides, now)
        result.append({"rota_id": rota["id"], "rota": rota["name"],
                       "user_id": (current or {}).get("user_id"),
                       "name": people.get((current or {}).get("user_id") or 0),
                       "override": bool((current or {}).get("override")),
                       "until": _iso((current or {}).get("ends_at")),
                       "next_user_id": (current or {}).get("next_user_id")})
    return result


@router.get("/api/on-call/pages", summary="Open on-call pages")
async def pages_api(_: dict = Depends(require_helpdesk_technician)):
    return [{key: _iso(value) for key, value in page.items()} for page in await repo.list_open_pages()]


@router.post("/api/on-call/pages/{page_id}/acknowledge", summary="Acknowledge an on-call page")
async def acknowledge_api(page_id: int, request: Request, user: dict = Depends(require_helpdesk_technician)):
    acknowledged = await on_call.acknowledge(page_id, int(user["id"]))
    if acknowledged:
        await audit_service.record(action="on_call.page.acknowledge", request=request, user_id=user.get("id"),
                                   entity_type="on_call_page", entity_id=page_id, metadata={})
    return {"acknowledged": acknowledged}
