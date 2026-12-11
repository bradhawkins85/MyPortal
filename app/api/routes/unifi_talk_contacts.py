"""Talk contacts page: review Unifi Talk contacts not linked to MyPortal staff."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import HTMLResponse
from loguru import logger

from app.security.flash import flash_redirect
from app.services import modules as modules_service
from app.services import unifi_talk_api
from app.services import unifi_talk_contact_review as review_service

router = APIRouter(tags=["Unifi Talk"], include_in_schema=False)

PAGE = "/talk-contacts"
_TALK_ERRORS = (unifi_talk_api.UnifiTalkAPIError, unifi_talk_api.UnifiTalkConfigurationError)


def _pages(request: Request) -> Any:
    """The portal's page helpers (sign-in checks, template rendering), set by app.main."""
    return request.app.state.portal_pages


async def _context(request: Request) -> tuple[dict | None, dict | None, Any]:
    """The signed-in technician and the Unifi Talk settings, or a redirect."""
    user, redirect = await _pages(request)._require_helpdesk_page(request)
    if redirect:
        return None, None, redirect
    module = await modules_service.get_module("unifi-talk", redact=False)
    if not module or not module.get("enabled"):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    return user, module.get("settings") or {}, None


def _flag(value: Any) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "on", "yes"}


def _page(include_ex_staff: bool) -> str:
    """The page to return to, keeping the ex-staff option the technician chose."""
    return PAGE + "?include_ex_staff=1" if include_ex_staff else PAGE


def _user_id(user: dict) -> int | None:
    try:
        return int(user["id"])
    except (KeyError, TypeError, ValueError):
        return None


@router.get(PAGE, response_class=HTMLResponse)
async def talk_contacts_page(request: Request):
    """List Talk contacts that are not linked to any staff member.

    ``include_ex_staff=1`` also suggests ex-staff (disabled staff) as matches.
    """
    user, settings, redirect = await _context(request)
    if redirect:
        return redirect
    include_ex_staff = _flag(request.query_params.get("include_ex_staff"))
    review: dict[str, Any] | None = None
    error = None
    try:
        review = await review_service.load_review(settings, include_ex_staff=include_ex_staff)
    except _TALK_ERRORS as exc:
        logger.warning("Unifi Talk contacts could not be read", error=str(exc))
        error = str(exc)
    return await _pages(request)._render_template("unifi_talk/contacts.html", request, user, extra={
        "title": "Talk contacts",
        "review": review,
        "talk_error": error,
        "include_ex_staff": include_ex_staff,
        "is_super_admin": bool(user.get("is_super_admin")),
    })


async def _form(request: Request) -> Any:
    return await request.form()


def _int(value: Any) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


@router.post(PAGE + "/link")
async def link_talk_contact(request: Request):
    """Link one Talk contact to an existing staff member."""
    user, settings, redirect = await _context(request)
    if redirect:
        return redirect
    form = await _form(request)
    page = _page(_flag(form.get("include_ex_staff")))
    staff_id = _int(form.get("staff_id"))
    talk_uuid = str(form.get("talk_uuid") or "").strip()
    if not staff_id or not talk_uuid:
        return flash_redirect(page, "Choose the staff member to link to.", "error")
    try:
        result = await review_service.link_contact(
            settings, talk_uuid=talk_uuid, staff_id=staff_id, user_id=_user_id(user),
            allow_ex_staff=_flag(form.get("allow_ex_staff")),
        )
    except review_service.ContactReviewError as exc:
        return flash_redirect(page, str(exc), "error")
    except _TALK_ERRORS as exc:
        return flash_redirect(page, f"Unifi Talk could not be reached: {exc}", "error")
    name = review_service.staff_label(result["staff"])
    filled = result["filled"]
    names = {"mobile_phone": "primary phone", "landline_phone": "landline", "phone_numbers": "Talk's numbers added to phone numbers"}
    detail = f" Filled in: {', '.join(names.get(f, f.replace('_', ' ')) for f in filled)}." if filled else ""
    kept = " They are ex-staff, so the contact stays in Talk marked (Ex Staff)." if result.get("ex_staff") else ""
    return flash_redirect(page, f"Linked to {name}.{detail}{kept}", "success")


@router.post(PAGE + "/link-ex-staff")
async def link_ex_staff_talk_contacts(request: Request):
    """Link every unmatched contact that matches ex-staff (or active staff sharing it)."""
    user, settings, redirect = await _context(request)
    if redirect:
        return redirect
    form = await _form(request)
    page = _page(_flag(form.get("include_ex_staff")))
    try:
        result = await review_service.link_ex_staff_contacts(settings, user_id=_user_id(user))
    except review_service.ContactReviewError as exc:
        return flash_redirect(page, str(exc), "error")
    except _TALK_ERRORS as exc:
        return flash_redirect(page, f"Unifi Talk could not be reached: {exc}", "error")
    ex_staff, active = result["ex_staff"], result["active"]
    if not ex_staff and not active:
        return flash_redirect(page, "No unmatched contacts match ex-staff any more.", "info")
    message = f"Linked {ex_staff} contact{'' if ex_staff == 1 else 's'} to ex-staff; Talk marks them (Ex Staff)."
    if active:
        message += (
            f" {active} shared a number with active staff, so "
            f"{'it was' if active == 1 else 'they were'} linked to them instead."
        )
    return flash_redirect(page, message, "success")


@router.post(PAGE + "/add")
async def add_talk_contact(request: Request):
    """Add one Talk contact to MyPortal as a new staff member."""
    user, settings, redirect = await _context(request)
    if redirect:
        return redirect
    form = await _form(request)
    page = _page(_flag(form.get("include_ex_staff")))
    company_id = _int(form.get("company_id"))
    talk_uuid = str(form.get("talk_uuid") or "").strip()
    if not company_id or not talk_uuid:
        return flash_redirect(page, "Choose the company to add the staff member to.", "error")
    fields = {
        key: str(form.get(key) or "")
        for key in ("first_name", "last_name", "email", "mobile", "landline", "job_title")
        if key in form
    }
    try:
        created = await review_service.add_contact(
            settings, talk_uuid=talk_uuid, company_id=company_id, fields=fields,
            user_id=_user_id(user),
        )
    except review_service.ContactReviewError as exc:
        return flash_redirect(page, str(exc), "error")
    except _TALK_ERRORS as exc:
        return flash_redirect(page, f"Unifi Talk could not be reached: {exc}", "error")
    name = f"{created.get('first_name') or ''} {created.get('last_name') or ''}".strip()
    return flash_redirect(page, f"Added {name} to MyPortal and linked their Talk contact.", "success")


@router.post(PAGE + "/add-company-phone")
async def add_talk_contact_company_phone(request: Request):
    """Save a Talk contact's number as an additional phone number of a company."""
    user, settings, redirect = await _context(request)
    if redirect:
        return redirect
    if not user.get("is_super_admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden")
    form = await _form(request)
    page = _page(_flag(form.get("include_ex_staff")))
    company_id = _int(form.get("company_id"))
    talk_uuid = str(form.get("talk_uuid") or "").strip()
    if not company_id or not talk_uuid:
        return flash_redirect(page, "Choose the company to add the phone number to.", "error")
    try:
        result = await review_service.add_company_phone(
            settings, talk_uuid=talk_uuid, company_id=company_id,
            number=str(form.get("number") or ""), label=str(form.get("label") or ""),
            user_id=_user_id(user),
        )
    except review_service.ContactReviewError as exc:
        return flash_redirect(page, str(exc), "error")
    except _TALK_ERRORS as exc:
        return flash_redirect(page, f"Unifi Talk could not be reached: {exc}", "error")
    phone = result["phone_number"]
    return flash_redirect(
        page,
        f"Added {phone.get('phone')} ({phone.get('label')}) to {result['company'].get('name')}.",
        "success",
    )


@router.post(PAGE + "/add-suggested")
async def add_suggested_talk_contacts(request: Request):
    """Add the selected contacts to the company their Organization names."""
    user, settings, redirect = await _context(request)
    if redirect:
        return redirect
    form = await _form(request)
    page = _page(_flag(form.get("include_ex_staff")))
    uuids = [str(v) for v in form.getlist("talk_uuid") if str(v).strip()]
    if not uuids:
        return flash_redirect(page, "Select at least one contact to add.", "error")
    try:
        result = await review_service.add_suggested(settings, talk_uuids=uuids, user_id=_user_id(user))
    except review_service.ContactReviewError as exc:
        return flash_redirect(page, str(exc), "error")
    except _TALK_ERRORS as exc:
        return flash_redirect(page, f"Unifi Talk could not be reached: {exc}", "error")
    added, skipped = len(result["added"]), len(result["skipped"])
    message = f"Added {added} contact{'' if added == 1 else 's'} to MyPortal."
    if skipped:
        message += (
            f" {skipped} skipped: they match no company by phone number or Organization, "
            "or the email is already a staff member there. Add those one at a time."
        )
    return flash_redirect(page, message, "success" if added else "warning")


@router.post(PAGE + "/remove")
async def remove_talk_contacts(request: Request):
    """Delete the selected unmatched contacts from Unifi Talk."""
    user, settings, redirect = await _context(request)
    if redirect:
        return redirect
    form = await _form(request)
    page = _page(_flag(form.get("include_ex_staff")))
    uuids = [str(v) for v in form.getlist("talk_uuid") if str(v).strip()]
    try:
        removed = await review_service.remove_contacts(settings, talk_uuids=uuids, user_id=_user_id(user))
    except review_service.ContactReviewError as exc:
        return flash_redirect(page, str(exc), "error")
    except _TALK_ERRORS as exc:
        return flash_redirect(page, f"Unifi Talk could not be reached: {exc}", "error")
    return flash_redirect(
        page, f"Removed {removed} contact{'' if removed == 1 else 's'} from Unifi Talk.", "success"
    )
