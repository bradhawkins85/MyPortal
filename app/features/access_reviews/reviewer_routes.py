"""The reviewer's pages, behind an emailed link and code (no portal sign-in).

* ``GET /access-reviews/link/{token}`` asks for a code, then shows what's left to check
* ``GET /access-reviews/link/{token}/lists/{id}`` one list of people
* ``POST`` to ``/code``, ``/confirm``, ``/lists/{id}`` and ``/finish`` under it

The link alone shows only the company's name. The emailed code sets a cookie that
opens this review and nothing else. The pages work without JavaScript. See
:mod:`app.services.access_reviews` for the rules.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Query, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse

from app.api.routes.auth import _request_is_secure
from app.core.config import get_settings
from app.repositories import access_reviews as repo
from app.security.client_ip import get_client_ip
from app.services import access_reviews as service
from app.services import audit as audit_service

router = APIRouter(tags=["Access review link"])

PATH = service.LINK_PATH + "/{token}"
COOKIE = "access_review"


def _base(review: dict[str, Any]) -> str:
    """The review's own address, from its stored token rather than the one in the request."""
    return f"{service.LINK_PATH}/{quote(str(review['token']), safe='')}"


async def _render(
    request: Request, review: dict[str, Any] | None, view: str, *, status_code: int = status.HTTP_200_OK, **extra: Any
) -> HTMLResponse:
    from app import main

    context = {
        "app_name": get_settings().app_name, "view": view, "base": _base(review) if review else "", "review": review,
        "company_name": await service.company_name(int(review["company_id"])) if review else "",
        "due_on": service.local_day(review["due_at"]) if review else "", "day": service.local_day,
        "code_minutes": service.CODE_MINUTES, **extra,
    }
    response = main.templates.TemplateResponse(request, "access_reviews/reviewer.html", context, status_code=status_code)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    return response


async def _open(request: Request, token: str) -> tuple[dict[str, Any], bool] | HTMLResponse:
    """The review and whether this browser has entered its code, or the page to show instead."""
    review = await service.load(token)
    if review is None:
        return await _render(request, None, "invalid", status_code=status.HTTP_404_NOT_FOUND)
    if review["status"] == repo.COMPLETED:
        return await _render(request, review, "finished")
    return review, await service.is_signed_in(review, request.cookies.get(COOKIE))


def _go(review: dict[str, Any], rest: str = "") -> RedirectResponse:
    return RedirectResponse(_base(review) + rest, status_code=status.HTTP_303_SEE_OTHER)


async def _posted(request: Request) -> dict[str, str]:
    return {key: value for key, value in (await request.form()).items() if isinstance(value, str)}


@router.get(PATH, response_class=HTMLResponse, include_in_schema=False)
async def reviewer_page(request: Request, token: str, sent: str | None = Query(default=None, max_length=4)):
    opened = await _open(request, token)
    if isinstance(opened, HTMLResponse):
        return opened
    review, signed_in = opened
    if not signed_in:
        return await _render(request, review, "code" if sent == "1" else "start")
    return await _render(request, review, "overview", lists=await repo.list_sections(int(review["id"])))


@router.post(PATH + "/code", response_class=HTMLResponse, include_in_schema=False)
async def send_code(request: Request, token: str):
    opened = await _open(request, token)
    if isinstance(opened, HTMLResponse):
        return opened
    review, signed_in = opened
    if signed_in:
        return _go(review)
    try:
        await service.request_code(review)
    except service.ReviewError as exc:
        return await _render(request, review, "start", error=str(exc), status_code=status.HTTP_429_TOO_MANY_REQUESTS)
    return _go(review, "?sent=1")


@router.post(PATH + "/confirm", response_class=HTMLResponse, include_in_schema=False)
async def confirm_code(request: Request, token: str):
    opened = await _open(request, token)
    if isinstance(opened, HTMLResponse):
        return opened
    review, _ = opened
    try:
        cookie = await service.confirm_code(review, (await _posted(request)).get("code", ""))
    except service.ReviewError as exc:
        return await _render(request, review, "code", error=str(exc), status_code=status.HTTP_400_BAD_REQUEST)
    response = _go(review)
    response.set_cookie(
        COOKIE, cookie, max_age=service.SESSION_HOURS * 3600, path=_base(review), httponly=True, samesite="lax",
        secure=_request_is_secure(request),
    )
    return response


@router.get(PATH + "/lists/{section_id}", response_class=HTMLResponse, include_in_schema=False)
async def list_page(request: Request, token: str, section_id: int):
    opened = await _open(request, token)
    if isinstance(opened, HTMLResponse):
        return opened
    review, signed_in = opened
    if not signed_in:
        return _go(review)
    lists = await service.lists_with_people(int(review["id"]))
    position = next((index for index, section in enumerate(lists) if int(section["id"]) == section_id), None)
    if position is None:
        return _go(review)
    # Someone whose account is being turned off loses the rest with it, so other lists say so.
    leaving = {
        str(person["account"]).lower() for section in lists if section["kind"] == repo.ACCOUNTS
        for person in section["people"] if person["remove_access"] and person["account"]
    }
    return await _render(
        request, review, "list", section=lists[position], position=position + 1, total=len(lists),
        previous=lists[position - 1] if position else None, leaving=leaving,
    )


@router.post(PATH + "/lists/{section_id}", response_class=HTMLResponse, include_in_schema=False)
async def save_list(request: Request, token: str, section_id: int):
    opened = await _open(request, token)
    if isinstance(opened, HTMLResponse):
        return opened
    review, signed_in = opened
    if not signed_in:
        return _go(review)
    form = await request.form()
    ticked = {int(value) for value in form.getlist("remove") if isinstance(value, str) and value.isdecimal()}
    if not await repo.save_section(int(review["id"]), section_id, ticked, service.utcnow()):
        return _go(review)
    waiting = [section for section in await repo.list_sections(int(review["id"])) if section["checked_at"] is None]
    return _go(review, f"/lists/{int(waiting[0]['id'])}" if waiting else "#finish")


@router.post(PATH + "/finish", response_class=HTMLResponse, include_in_schema=False)
async def finish_review(request: Request, token: str):
    opened = await _open(request, token)
    if isinstance(opened, HTMLResponse):
        return opened
    review, signed_in = opened
    if not signed_in:
        return _go(review)
    ip = get_client_ip(request)
    if await service.finish(review, comment=(await _posted(request)).get("comment", ""), ip=ip):
        await audit_service.log_action(
            action="access_reviews.finished", user_id=None, entity_type="company", entity_id=int(review["company_id"]),
            metadata={"review_id": int(review["id"]), "reviewer": review["reviewer_name"],
                      "reviewer_email": review["reviewer_email"]},
            request=request,
        )
    return _go(review)


__all__ = ["router"]
