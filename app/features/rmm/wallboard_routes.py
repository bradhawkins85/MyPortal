"""RMM NOC wallboard (:mod:`app.services.rmm_wallboard`).

* ``GET /rmm/wallboard`` the full-screen board for the selected company
  (``menu.rmm_scripts``); super admins add ``?scope=all`` for every company
* ``GET /api/rmm/wallboard`` the board's data, refreshed by the page
* ``GET /rmm/wallboard/links`` (super admins) kiosk links for screens without a
  signed-in user; ``POST`` makes one (its URL is shown once) and
  ``POST /rmm/wallboard/links/{id}/revoke`` stops it working
* ``GET /wallboard/{token}`` and ``/wallboard/{token}/data`` the read-only
  board for a kiosk link
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from app.repositories import companies as companies_repo
from app.repositories import rmm_wallboard as repo
from app.security.flash import flash_redirect
from app.services import audit as audit_service
from app.services import rmm_wallboard

from .routes import _assets_routes, _context

router = APIRouter(tags=["RMM wallboard"])

PAGE_PATH = "/rmm/wallboard"
LINKS_PATH = "/rmm/wallboard/links"
_NO_STORE = {"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow", "Referrer-Policy": "no-referrer"}


def _company_name(company: Any) -> str:
    if isinstance(company, dict):
        return str(company.get("name") or "")
    return str(getattr(company, "name", "") or "")


async def _session_scope(request: Request, scope: str | None, *, api: bool = False):
    context = await _context(request, api=api)
    if isinstance(context, RedirectResponse):
        return context
    user, company, company_id, _can_run = context
    every = scope == "all" and bool(user.get("is_super_admin"))
    return user, (None if every else [company_id]), ("Every company" if every else _company_name(company))


def _render_board(request: Request, *, title: str, data: dict[str, Any], data_url: str, exit_url: str | None,
                  scope_toggle: dict[str, str] | None = None, status_code: int = 200):
    templates = _assets_routes()._main().templates
    response = templates.TemplateResponse(request, "rmm/wallboard.html", {
        "title": title, "board": data, "data_url": data_url, "exit_url": exit_url, "scope_toggle": scope_toggle,
    }, status_code=status_code)
    for key, value in _NO_STORE.items():
        response.headers[key] = value
    return response


@router.get(PAGE_PATH, response_class=HTMLResponse, summary="RMM NOC wallboard")
async def wallboard_page(request: Request, scope: str | None = Query(default=None, max_length=8)):
    loaded = await _session_scope(request, scope)
    if isinstance(loaded, RedirectResponse):
        return loaded
    user, company_ids, label = loaded
    toggle = None
    if user.get("is_super_admin"):
        toggle = ({"href": PAGE_PATH, "label": "This company only"} if company_ids is None
                  else {"href": PAGE_PATH + "?scope=all", "label": "Every company"})
    query = "?scope=all" if company_ids is None else ""
    return _render_board(request, title=label, data=await rmm_wallboard.board(company_ids),
                         data_url="/api/rmm/wallboard" + query, exit_url="/rmm/checks", scope_toggle=toggle)


@router.get("/api/rmm/wallboard", summary="The RMM NOC wallboard's data")
async def wallboard_api(request: Request, scope: str | None = Query(default=None, max_length=8)):
    _user, company_ids, label = await _session_scope(request, scope, api=True)
    return JSONResponse({"title": label, **await rmm_wallboard.board(company_ids)}, headers=_NO_STORE)


async def _kiosk(token: str) -> dict[str, Any]:
    link = await rmm_wallboard.resolve_token(token)
    if not link:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="This wallboard link is not valid")
    return link


@router.get("/wallboard/{token}", response_class=HTMLResponse, include_in_schema=False)
async def kiosk_page(token: str, request: Request):
    link = await _kiosk(token)
    company_ids = None if link.get("company_id") is None else [int(link["company_id"])]
    title = link.get("company_name") or "Every company"
    return _render_board(request, title=f"{title} · {link['name']}", data=await rmm_wallboard.board(company_ids),
                         data_url=f"/wallboard/{token}/data", exit_url=None)


@router.get("/wallboard/{token}/data", include_in_schema=False)
async def kiosk_data(token: str):
    link = await _kiosk(token)
    company_ids = None if link.get("company_id") is None else [int(link["company_id"])]
    title = link.get("company_name") or "Every company"
    return JSONResponse({"title": f"{title} · {link['name']}", **await rmm_wallboard.board(company_ids)},
                        headers=_NO_STORE)


# --------------------------------------------------------------------------- #
# Kiosk links (super admins)
# --------------------------------------------------------------------------- #


async def _super_admin(request: Request, *, write: bool = False):
    context = await _context(request, write=write)
    if isinstance(context, RedirectResponse):
        return context
    user, company, company_id, can_run = context
    if not user.get("is_super_admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only super admins manage wallboard links")
    return user, company, company_id, can_run


async def _render_links(request: Request, user: dict[str, Any], *, new_link: str | None = None,
                        errors: dict[str, str] | None = None, form: Any = None, status_code: int = 200):
    companies = await companies_repo.list_companies()
    response = await _assets_routes()._main()._render_template(
        "rmm/wallboard_links.html", request, user,
        extra={"title": "Wallboard links", "links": await repo.list_links(), "companies": companies,
               "new_link": new_link, "errors": errors or {},
               "form": {"name": (form.get("name") if form else "") or "",
                        "company_id": (form.get("company_id") if form else "") or ""}},
    )
    response.status_code = status_code
    if new_link:
        response.headers["Cache-Control"] = "no-store"
    return response


@router.get(LINKS_PATH, response_class=HTMLResponse, summary="Wallboard kiosk links")
async def links_page(request: Request):
    context = await _super_admin(request)
    if isinstance(context, RedirectResponse):
        return context
    return await _render_links(request, context[0])


@router.post(LINKS_PATH, response_class=HTMLResponse, summary="Make a wallboard kiosk link")
async def create_link(request: Request):
    context = await _super_admin(request, write=True)
    if isinstance(context, RedirectResponse):
        return context
    user = context[0]
    form = await request.form()
    allowed = {int(company["id"]) for company in await companies_repo.list_companies()}
    try:
        values = rmm_wallboard.parse_link(form, allowed_company_ids=allowed)
    except rmm_wallboard.LinkError as exc:
        return await _render_links(request, user, errors=exc.errors, form=form, status_code=400)
    token = rmm_wallboard.new_token()
    link_id = await repo.create_link(name=values["name"], company_id=values["company_id"],
                                     token_hash=rmm_wallboard.hash_token(token), user_id=user.get("id"))
    await audit_service.record(action="rmm.wallboard.link_create", request=request, user_id=user.get("id"),
                               entity_type="rmm_wallboard_link", entity_id=link_id, metadata=values)
    base = str(request.base_url).rstrip("/")
    return await _render_links(request, user, new_link=f"{base}/wallboard/{token}", status_code=201)


@router.post(LINKS_PATH + "/{link_id:int}/revoke", response_class=HTMLResponse, summary="Revoke a wallboard link")
async def revoke_link(link_id: int, request: Request):
    context = await _super_admin(request, write=True)
    if isinstance(context, RedirectResponse):
        return context
    user = context[0]
    link = await repo.get_link(link_id)
    if not link:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Link not found")
    await repo.revoke_link(link_id, datetime.now(timezone.utc).replace(tzinfo=None))
    await audit_service.record(action="rmm.wallboard.link_revoke", request=request, user_id=user.get("id"),
                               entity_type="rmm_wallboard_link", entity_id=link_id, metadata={"name": link["name"]})
    return flash_redirect(LINKS_PATH, f"Revoked {link['name']}. Screens using it stop updating.", "success")
