"""Portal pages and API for access reviews.

Everything is scoped to the selected company. Read access views reviews and
their PDFs; write access also starts and cancels them, changes the settings and
marks removals as done.
"""

from __future__ import annotations

from datetime import date
from functools import lru_cache
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import BaseModel, Field, model_validator

from app.repositories import access_reviews as repo
from app.security.flash import flash_redirect
from app.services import access_reviews as service
from app.services import audit as audit_service

router = APIRouter(tags=["Access reviews"])

PAGE_PATH = service.PAGE_PATH
API_PATH = "/api/access-reviews"
PERMISSION = "menu.access_reviews"

STATUSES = {
    repo.PREPARING: ("Getting the lists", "info"), repo.OPEN: ("Waiting for the reviewer", "warning"),
    repo.COMPLETED: ("Finished", "success"), repo.CANCELLED: ("Cancelled", "neutral"),
    repo.NOT_FINISHED: ("Not finished", "danger"), repo.FAILED: ("Couldn't start", "danger"),
}


@lru_cache(maxsize=1)
def _main():
    from app import main

    return main


async def _context(
    request: Request, *, write: bool = False, api: bool = False
) -> tuple[dict[str, Any], int, bool] | RedirectResponse:
    main = _main()
    user, redirect = await main._require_authenticated_user(request)
    if redirect:
        if api:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Authentication required")
        return redirect
    if user.get("company_id") is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Select a company")
    company_id = int(user["company_id"])
    membership = await main._get_effective_company_membership(request, int(user["id"]), company_id)
    if not main._membership_menu_can(user, membership, PERMISSION, write=write):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Access reviews permission required")
    return user, company_id, main._membership_menu_can(user, membership, PERMISSION, write=True)


class ReviewSettings(BaseModel):
    enabled: bool = Field(description="Start a review automatically on the next date, then every few months.")
    months: Literal[3, 6, 12] = Field(default=3, description="Months between reviews.")
    next_on: date | None = Field(default=None, description="When the next review starts.")
    reviewer_staff_id: int | None = Field(default=None, description="The staff member who is asked.")
    include_groups: bool = True
    include_mailboxes: bool = True

    @model_validator(mode="after")
    def _enough_to_run(self) -> "ReviewSettings":
        if self.enabled and self.reviewer_staff_id is None:
            raise ValueError("Choose a reviewer.")
        if self.enabled and self.next_on is None:
            raise ValueError("Choose when the next review starts.")
        return self


class RemovalUpdate(BaseModel):
    done: bool


def _utc(value: Any) -> str | None:
    at = service.when(value)
    return at.isoformat() + "Z" if at else None


def _day(value: date | None) -> str:
    return f"{value.day} {value:%B %Y}" if value else ""


def _present(review: dict[str, Any]) -> dict[str, Any]:
    """A review without its link, code or address of the reviewer's computer."""
    overdue = review["status"] == repo.OPEN and service.utcnow() >= (service.when(review["due_at"]) or service.utcnow())
    label, variant = ("Overdue", "danger") if overdue else STATUSES[review["status"]]
    return {
        "id": int(review["id"]), "status": review["status"], "status_label": label, "status_variant": variant,
        "overdue": overdue, "reviewer": review["reviewer_name"], "reviewer_email": review["reviewer_email"],
        "started_at": _utc(review["created_at"]), "due_at": _utc(review["due_at"]),
        "emailed_at": _utc(review["emailed_at"]), "completed_at": _utc(review["completed_at"]),
        "problem": review["error"] if review["status"] in {repo.PREPARING, repo.FAILED} else None,
        "notes": str(review["note"] or "").splitlines(), "comment": review["reviewer_comment"],
        "ticket_id": review["ticket_id"], "source": review["source"],
        **{key: int(review[key] or 0) for key in ("section_count", "checked_count", "removal_count", "done_count") if key in review},
    }


def _present_lists(lists: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "id": int(section["id"]), "kind": section["kind"], "name": section["name"], "detail": section["detail"],
            "checked_at": _utc(section["checked_at"]), "to_do": service.what_to_do(section),
            "people": [
                {
                    "id": int(person["id"]), "name": person["name"], "account": person["account"],
                    "details": person["details"], "last_sign_in_at": _utc(person["last_sign_in_at"]),
                    "remove": bool(person["remove_access"]), "done_at": _utc(person["done_at"]),
                }
                for person in section["people"]
            ],
        }
        for section in lists
    ]


async def _review(company_id: int, review_id: int) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    review = await repo.get_review(company_id, review_id)
    if not review:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Access review not found")
    lists = _present_lists(await service.lists_with_people(review_id))
    people = [person for section in lists for person in section["people"]]
    counts = {
        "section_count": len(lists), "checked_count": sum(1 for section in lists if section["checked_at"]),
        "removal_count": sum(1 for person in people if person["remove"]),
        "done_count": sum(1 for person in people if person["remove"] and person["done_at"]),
    }
    return _present({**review, **counts}), lists


# --------------------------------------------------------------------------- #
# Changes, shared by the pages and the API
# --------------------------------------------------------------------------- #


async def _audit(request: Request, user: dict[str, Any], company_id: int, action: str, **metadata: Any) -> None:
    await audit_service.record(
        action=f"access_reviews.{action}", request=request, user_id=int(user["id"]),
        entity_type="company", entity_id=company_id, metadata=metadata,
    )


async def _save_settings(request: Request, user: dict[str, Any], company_id: int, settings: ReviewSettings) -> None:
    if settings.reviewer_staff_id is not None and not await service.find_reviewer(company_id, settings.reviewer_staff_id):
        raise service.ReviewError(service.NO_REVIEWER)
    if settings.enabled and settings.next_on and settings.next_on < service.local_today():
        raise service.ReviewError("Choose today or a later date for the next review.")
    await repo.save_settings(company_id, settings.model_dump(), service.utcnow())
    await _audit(request, user, company_id, "settings", **settings.model_dump(mode="json"))


async def _start(request: Request, user: dict[str, Any], company_id: int) -> int:
    review_id = await service.start(company_id, user_id=int(user["id"]))
    await _audit(request, user, company_id, "start", review_id=review_id)
    return review_id


async def _cancel(request: Request, user: dict[str, Any], company_id: int, review_id: int) -> None:
    if not await repo.get_review(company_id, review_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Access review not found")
    if not await repo.close_review(review_id, repo.CANCELLED):
        raise service.ReviewError("This review has already ended.")
    await _audit(request, user, company_id, "cancel", review_id=review_id)


async def _send_again(request: Request, user: dict[str, Any], company_id: int, review_id: int) -> str:
    name = await service.send_again(company_id, review_id)
    await _audit(request, user, company_id, "send", review_id=review_id, reviewer=name)
    return name


async def _set_done(
    request: Request, user: dict[str, Any], company_id: int, review_id: int, person_id: int, done: bool
) -> None:
    if not await repo.get_review(company_id, review_id) or not await repo.set_done(
        review_id, person_id, user_id=int(user["id"]), now=service.utcnow() if done else None
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Removal not found")
    await _audit(request, user, company_id, "removal", review_id=review_id, person_id=person_id, done=done)


# --------------------------------------------------------------------------- #
# Pages
# --------------------------------------------------------------------------- #


@router.get(PAGE_PATH, response_class=HTMLResponse, summary="Access reviews of the company")
async def reviews_page(request: Request):
    context = await _context(request)
    if isinstance(context, RedirectResponse):
        return context
    user, company_id, can_edit = context
    settings = await repo.get_settings(company_id)
    reviewers = await repo.list_reviewers(company_id)
    reviews = [_present(review) for review in await repo.list_reviews(company_id)]
    return await _main()._render_template(
        "access_reviews/index.html", request, user,
        extra={
            "title": "Access reviews", "reviews": reviews, "settings": settings, "reviewers": reviewers,
            "reviewer": next((person for person in reviewers if person["id"] == settings["reviewer_staff_id"]), None),
            "active": next((review for review in reviews if review["status"] in {repo.PREPARING, repo.OPEN}), None),
            "next_on": _day(settings["next_on"]), "connected": await repo.is_connected(company_id), "today": service.local_today(), "can_edit": can_edit,
        },
    )


@router.post(f"{PAGE_PATH}/settings", summary="Save the company's access review settings")
async def save_settings(request: Request):
    context = await _context(request, write=True)
    if isinstance(context, RedirectResponse):
        return context
    user, company_id, _ = context
    form = await request.form()
    try:
        settings = ReviewSettings(
            enabled=form.get("enabled") == "on", months=int(str(form.get("months") or 3)),  # type: ignore[arg-type]
            next_on=str(form.get("next_on") or "") or None,  # type: ignore[arg-type]
            reviewer_staff_id=int(str(form["reviewer_staff_id"])) if form.get("reviewer_staff_id") else None,
            include_groups=form.get("include_groups") == "on", include_mailboxes=form.get("include_mailboxes") == "on",
        )
    except ValueError:
        return flash_redirect(PAGE_PATH, "Settings not saved. Choose a reviewer and the date of the next review.", "error")
    try:
        await _save_settings(request, user, company_id, settings)
    except service.ReviewError as exc:
        return flash_redirect(PAGE_PATH, str(exc), "error")
    return flash_redirect(PAGE_PATH, "Access review settings saved.", "success")


@router.post(f"{PAGE_PATH}/start", summary="Start an access review now")
async def start_review(request: Request):
    context = await _context(request, write=True)
    if isinstance(context, RedirectResponse):
        return context
    user, company_id, _ = context
    try:
        review_id = await _start(request, user, company_id)
    except service.ReviewError as exc:
        return flash_redirect(PAGE_PATH, str(exc), "error")
    return flash_redirect(f"{PAGE_PATH}/{review_id}", "Review started. The reviewer is emailed once the lists are ready.", "success")


@router.get(f"{PAGE_PATH}/{{review_id}}", response_class=HTMLResponse, summary="One access review and its answers")
async def review_page(request: Request, review_id: int):
    context = await _context(request)
    if isinstance(context, RedirectResponse):
        return context
    user, company_id, can_edit = context
    review, lists = await _review(company_id, review_id)
    return await _main()._render_template(
        "access_reviews/detail.html", request, user,
        extra={"title": "Access review", "review": review, "lists": lists, "can_edit": can_edit},
    )


@router.post(f"{PAGE_PATH}/{{review_id}}/cancel", summary="Cancel an access review")
async def cancel_review(request: Request, review_id: int):
    context = await _context(request, write=True)
    if isinstance(context, RedirectResponse):
        return context
    user, company_id, _ = context
    page = f"{PAGE_PATH}/{review_id}"
    try:
        await _cancel(request, user, company_id, review_id)
    except service.ReviewError as exc:
        return flash_redirect(page, str(exc), "error")
    return flash_redirect(page, "Review cancelled. The reviewer's link no longer works.", "success")


@router.post(f"{PAGE_PATH}/{{review_id}}/send", summary="Email the reviewer the link again")
async def send_review(request: Request, review_id: int):
    context = await _context(request, write=True)
    if isinstance(context, RedirectResponse):
        return context
    user, company_id, _ = context
    page = f"{PAGE_PATH}/{review_id}"
    try:
        name = await _send_again(request, user, company_id, review_id)
    except service.ReviewError as exc:
        return flash_redirect(page, str(exc), "error")
    return flash_redirect(page, f"The link was emailed to {name}.", "success")


@router.post(f"{PAGE_PATH}/{{review_id}}/people/{{person_id}}/done", summary="Mark a removal as done, or not done")
async def removal_done(request: Request, review_id: int, person_id: int):
    context = await _context(request, write=True)
    if isinstance(context, RedirectResponse):
        return context
    user, company_id, _ = context
    done = (await request.form()).get("done") == "1"
    await _set_done(request, user, company_id, review_id, person_id, done)
    return RedirectResponse(f"{PAGE_PATH}/{int(review_id)}#to-remove", status.HTTP_303_SEE_OTHER)


@router.get(f"{PAGE_PATH}/{{review_id}}/report.pdf", response_class=Response, summary="Download an access review as a PDF")
async def review_pdf(request: Request, review_id: int):
    from app.services.pdf_rendering import render_pdf

    context = await _context(request)
    if isinstance(context, RedirectResponse):
        return context
    user, company_id, _ = context
    review, lists = await _review(company_id, review_id)
    if review["status"] in {repo.PREPARING, repo.FAILED}:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "This review has no lists")
    html = _main().templates.env.get_template("access_reviews/report_pdf.html").render(
        review=review, lists=lists, company_name=await service.company_name(company_id), day=service.local_day
    )
    await _audit(request, user, company_id, "download", review_id=review_id)
    return Response(
        await render_pdf(html), media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="access-review-{int(review_id)}.pdf"', "Cache-Control": "no-store"},
    )


# --------------------------------------------------------------------------- #
# API
# --------------------------------------------------------------------------- #


def _refused(exc: service.ReviewError) -> HTTPException:
    return HTTPException(status.HTTP_409_CONFLICT, str(exc))


@router.get(API_PATH, summary="List the company's access reviews")
async def api_reviews(request: Request):
    _, company_id, _ = await _context(request, api=True)
    return {"items": [_present(review) for review in await repo.list_reviews(company_id)]}


@router.post(API_PATH, status_code=status.HTTP_202_ACCEPTED, summary="Start an access review and email the reviewer")
async def api_start(request: Request):
    user, company_id, _ = await _context(request, write=True, api=True)
    try:
        return {"id": await _start(request, user, company_id)}
    except service.ReviewError as exc:
        raise _refused(exc) from exc


@router.get(f"{API_PATH}/settings", summary="Get the company's access review settings")
async def api_settings(request: Request) -> ReviewSettings:
    _, company_id, _ = await _context(request, api=True)
    return ReviewSettings.model_construct(**await repo.get_settings(company_id))


@router.put(f"{API_PATH}/settings", summary="Change the company's access review settings")
async def api_save_settings(request: Request, payload: ReviewSettings) -> ReviewSettings:
    user, company_id, _ = await _context(request, write=True, api=True)
    try:
        await _save_settings(request, user, company_id, payload)
    except service.ReviewError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    return payload


@router.get(f"{API_PATH}/{{review_id}}", summary="Get one access review with everyone on its lists")
async def api_review(request: Request, review_id: int):
    _, company_id, _ = await _context(request, api=True)
    review, lists = await _review(company_id, review_id)
    return {**review, "lists": lists}


@router.post(f"{API_PATH}/{{review_id}}/cancel", summary="Cancel an access review")
async def api_cancel(request: Request, review_id: int):
    user, company_id, _ = await _context(request, write=True, api=True)
    try:
        await _cancel(request, user, company_id, review_id)
    except service.ReviewError as exc:
        raise _refused(exc) from exc
    return {"id": review_id, "status": repo.CANCELLED}


@router.post(f"{API_PATH}/{{review_id}}/send", summary="Email the reviewer the link again")
async def api_send(request: Request, review_id: int):
    user, company_id, _ = await _context(request, write=True, api=True)
    try:
        return {"id": review_id, "reviewer": await _send_again(request, user, company_id, review_id)}
    except service.ReviewError as exc:
        raise _refused(exc) from exc


@router.put(f"{API_PATH}/{{review_id}}/people/{{person_id}}", summary="Mark a removal as done, or not done")
async def api_removal(request: Request, review_id: int, person_id: int, payload: RemovalUpdate):
    user, company_id, _ = await _context(request, write=True, api=True)
    await _set_done(request, user, company_id, review_id, person_id, payload.done)
    return {"id": person_id, "done": payload.done}
