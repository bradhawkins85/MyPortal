"""The page behind a quote's link (no sign-in).

* ``GET /quotes/magic/{token}`` the quote; ``do=accept``, ``do=ask`` or ``do=decline``
  opens that form, and ``confirm=<reference>`` asks for the emailed code
* ``GET /quotes/magic/{token}/pdf`` the PDF
* ``POST`` to ``/accept``, ``/confirm``, ``/ask`` and ``/decline`` under it

The secret token is the credential, so these routes never read a session. The
page doesn't name anyone at the company or show its address. It works without
JavaScript. See :mod:`app.services.quote_acceptance` for the rules.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from app.core.config import get_settings
from app.features.quotes import routes as quotes_routes
from app.security.client_ip import get_client_ip
from app.services import business_hours, quote_acceptance

router = APIRouter(tags=["Quote link"])

PATH = "/quotes/magic/{token}"
FORMS = {"accept", "ask", "decline"}


def _local_date(value: Any) -> str:
    moment = quote_acceptance.as_utc(value)
    if moment is None:
        return ""
    local = moment.astimezone(business_hours.resolve_zone(None))
    return f"{local.day} {local:%B %Y}"


def _render(
    request: Request,
    token: str,
    view: quote_acceptance.QuoteView | None,
    *,
    form: str | None = None,
    values: Mapping[str, Any] | None = None,
    errors: Mapping[str, str] | None = None,
    reference: str = "",
    pending: Mapping[str, Any] | None = None,
    notice: str = "",
    status_code: int = status.HTTP_200_OK,
) -> HTMLResponse:
    from app import main

    context: dict[str, Any] = {
        "title": f"Quote {view.number}" if view else "Quote",
        "app_name": get_settings().app_name,
        "view": view,
        "base": f"/quotes/magic/{quote(token, safe='')}",
        "form": form,
        "values": values or {},
        "errors": errors or {},
        "reference": reference,
        "pending": pending,
        "notice": notice,
        "code_minutes": quote_acceptance.CODE_MINUTES,
    }
    if view:
        context["expires_on"] = _local_date(view.quote.get("expires_at"))
        context["answered_on"] = _local_date((view.response or {}).get("responded_at"))
        context["items"] = [
            {**item, "available": quotes_routes._quote_item_stock_status(item)[1]} for item in view.items
        ]
    response = main.templates.TemplateResponse(request, "shop/quote_public.html", context, status_code=status_code)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    return response


def _redirect(view: quote_acceptance.QuoteView, query: str = "") -> RedirectResponse:
    """Back to the quote's page, by its stored token rather than the one in the request."""
    token = quote(str(view.quote["magic_link_token"]), safe="")
    return RedirectResponse(f"/quotes/magic/{token}{query}", status_code=status.HTTP_303_SEE_OTHER)


def _not_found(request: Request, token: str) -> HTMLResponse:
    return _render(request, token, None, status_code=status.HTTP_404_NOT_FOUND)


@router.get(PATH, response_class=HTMLResponse, name="public_quote_page", include_in_schema=False)
async def public_quote_page(
    request: Request,
    token: str,
    do: str | None = Query(default=None, max_length=16),
    confirm: str | None = Query(default=None, max_length=64),
    sent: str | None = Query(default=None, max_length=4),
):
    view = await quote_acceptance.load(token)
    if view is None:
        return _not_found(request, token)
    if confirm and not (view.accepted or view.expired):
        pending = await quote_acceptance.pending(view, confirm)
        if pending is None:
            return _render(request, token, view, form="accept", errors={
                "form": "That code has expired. Fill in the form again and we'll send a new one."})
        return _render(request, token, view, form="confirm", reference=confirm, pending=pending)
    form = do if do in FORMS else None
    if form in {"accept", "decline"} and (view.accepted or view.expired):
        form = None
    values = {"po_number": view.quote.get("po_number") or ""} if form == "accept" else {}
    notice = "Your question is on its way. We'll reply by email." if sent == "1" else ""
    return _render(request, token, view, form=form, values=values, notice=notice)


@router.get(PATH + "/pdf", response_class=Response, name="public_quote_pdf", include_in_schema=False)
async def public_quote_pdf(request: Request, token: str, with_images: bool = Query(True, alias="withImages")):
    from app.services.pdf_rendering import render_pdf

    view = await quote_acceptance.load(token)
    if view is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Quote link not found")
    html = quotes_routes.build_quote_pdf_html(
        request=request,
        company=view.company,
        quote=view.quote,
        items=view.items,
        include_line_images=with_images,
        freight_amount=view.freight,
        watermark_expired=view.expired and not view.accepted,
    )
    filename = f"{view.number}-{'with-images' if with_images else 'no-images'}.pdf"
    return Response(
        content=await render_pdf(html, base_url=str(request.base_url)),
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


async def _posted(request: Request) -> dict[str, str]:
    return {key: value for key, value in (await request.form()).items() if isinstance(value, str)}


@router.post(PATH + "/accept", response_class=HTMLResponse, include_in_schema=False)
async def request_acceptance_code(request: Request, token: str):
    view = await quote_acceptance.load(token)
    if view is None:
        return _not_found(request, token)
    posted = await _posted(request)
    try:
        reference = await quote_acceptance.request_code(view, posted)
    except quote_acceptance.FormError as exc:
        return _form_error(request, token, view, "accept", posted, exc)
    return _redirect(view, f"?confirm={reference}")


@router.post(PATH + "/confirm", response_class=HTMLResponse, include_in_schema=False)
async def confirm_acceptance(request: Request, token: str):
    view = await quote_acceptance.load(token)
    if view is None:
        return _not_found(request, token)
    posted = await _posted(request)
    reference = posted.get("reference", "")[:64]
    try:
        await quote_acceptance.confirm(
            view, reference, posted.get("code", ""), ip=get_client_ip(request), request=request
        )
    except quote_acceptance.TotalChanged as exc:
        return _render(
            request, token, view, form="confirm", reference=reference,
            pending=await quote_acceptance.pending(view, reference), status_code=status.HTTP_409_CONFLICT,
            errors={"form": f"The freight estimate has changed, so the total is now ${exc.total:,.2f}. "
                            "Enter the code again to accept the new total."},
        )
    except quote_acceptance.FormError as exc:
        if "code" in exc.errors:
            return _render(
                request, token, view, form="confirm", reference=reference, errors=exc.errors,
                pending=await quote_acceptance.pending(view, reference), status_code=status.HTTP_400_BAD_REQUEST,
            )
        return _form_error(request, token, await quote_acceptance.load(token) or view, "accept", {}, exc)
    return _redirect(view)


@router.post(PATH + "/ask", response_class=HTMLResponse, include_in_schema=False)
async def ask_about_quote(request: Request, token: str):
    view = await quote_acceptance.load(token)
    if view is None:
        return _not_found(request, token)
    posted = await _posted(request)
    try:
        await quote_acceptance.ask(view, posted)
    except quote_acceptance.FormError as exc:
        return _form_error(request, token, view, "ask", posted, exc)
    return _redirect(view, "?sent=1")


@router.post(PATH + "/decline", response_class=HTMLResponse, include_in_schema=False)
async def decline_quote(request: Request, token: str):
    view = await quote_acceptance.load(token)
    if view is None:
        return _not_found(request, token)
    posted = await _posted(request)
    try:
        await quote_acceptance.decline(view, posted, ip=get_client_ip(request), request=request)
    except quote_acceptance.FormError as exc:
        return _form_error(request, token, view, "decline", posted, exc)
    return _redirect(view)


def _form_error(
    request: Request, token: str, view: quote_acceptance.QuoteView, form: str,
    posted: Mapping[str, str], error: quote_acceptance.FormError,
) -> HTMLResponse:
    closed = view.accepted or (view.expired and form != "ask")
    return _render(
        request, token, view, form=None if closed else form, values=posted,
        errors={} if closed else error.errors, status_code=status.HTTP_400_BAD_REQUEST,
    )


__all__ = ["router"]
