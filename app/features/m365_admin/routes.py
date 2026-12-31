"""Technician UI routes for Microsoft 365 spam search and purge."""

from __future__ import annotations

import re
from datetime import date, datetime, timezone
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import ValidationError

from app.repositories import companies as companies_repo
from app.repositories import m365_reported_email_ignores as ignores_repo
from app.repositories import m365_spam_purge as purge_repo
from app.repositories import staff as staff_repo
from app.schemas.m365_spam_purge import SpamPurgeRequestCreate
from app.schemas.m365_out_of_office import OutOfOfficeCreate, OutOfOfficeDisable
from app.security.flash import flash_redirect
from app.services import audit as audit_service
from app.services import m365 as m365_service
from app.services import m365_signature_addin as signature_addin_service
from app.services import m365_signature_deployment as signature_deploy_service
from app.services import m365_signatures as signatures_service
from app.services import m365_spam_purge as purge_service
from app.services import m365_oof_schedules as schedule_service
from app.services import m365_out_of_office as oof_service
from app.services import m365_reported_emails as reported_service
from app.services.m365_signature_import import (
    PASTED_SIGNATURE_TOO_LARGE_MESSAGE,
    clean_pasted_signature_html,
    import_outlook_signature,
)


router = APIRouter(tags=["Office365 Spam Purge"])


def _main():
    from app import main as main_module
    return main_module


async def _context(request: Request):
    user, redirect = await _main()._require_menu_page_access(
        request,
        "menu.m365.spam_purge",
        write=True,
        detail="Spam Search & Purge permission required",
    )
    if redirect:
        return None, None, redirect
    company_id = getattr(request.state, "active_company_id", None) or user.get("company_id")
    if company_id is None:
        return user, None, flash_redirect("/", "Select a company first.", "error")
    return user, int(company_id), None


async def _oof_context(request: Request, *, write: bool = False):
    user, redirect = await _main()._require_menu_page_access(
        request,
        "menu.m365.out_of_office",
        write=write,
        detail="Out of Office permission required",
    )
    if redirect:
        return None, None, redirect
    company_id = getattr(request.state, "active_company_id", None) or user.get("company_id")
    if company_id is None:
        return user, None, flash_redirect("/", "Select a company first.", "error")
    return user, int(company_id), None


async def _signature_context(request: Request, *, write: bool = False):
    user, redirect = await _main()._require_menu_page_access(
        request,
        "menu.m365.signatures",
        write=write,
        detail="Signature management permission required",
    )
    if redirect:
        return None, None, redirect
    company_id = getattr(request.state, "active_company_id", None) or user.get("company_id")
    if company_id is None:
        return user, None, flash_redirect("/", "Select a company first.", "error")
    return user, int(company_id), None


def _empty_signature_form() -> dict[str, str]:
    return {
        "slug": "",
        "name": "",
        "description": "",
        "html_content": "",
        "text_content": "",
        "priority": "0",
        "is_default": "",
        "schedule_start_on": "",
        "schedule_end_on": "",
        "signature_role": "primary",
        "target_mode": "everyone",
        "targeting_match": "all",
        "targeting_rules": [],
    }


def _form_targeting_rules(form) -> list[dict]:
    fields = form.getlist("rule_field")
    operators = form.getlist("rule_operator")
    values = form.getlist("rule_values")
    rules = []
    for index, field in enumerate(fields):
        rules.append(
            {
                "field": str(field or "").strip(),
                "operator": str(operators[index] if index < len(operators) else "in").strip(),
                "values": str(values[index] if index < len(values) else "").strip(),
            }
        )
    return rules


def _signature_targeting_args(form_values: dict) -> dict:
    """Service arguments for the submitted role and targeting.

    Raises ``ValueError`` when targeting is chosen without any condition.
    """
    rules = []
    if form_values["target_mode"] == "conditions":
        rules = signatures_service.normalise_targeting_rules(form_values["targeting_rules"])
        if not rules:
            raise ValueError(
                "Add at least one condition with a value, or choose Everyone under Who it applies to."
            )
    return {
        "signature_role": form_values["signature_role"],
        "targeting_match": form_values["targeting_match"],
        "targeting_rules": rules,
    }


def _optional_int(value) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _slugify_name(name: str) -> str:
    """Convert a display name to a URL-safe slug."""
    import re as _re
    slug = name.strip().lower().replace(" ", "-")
    slug = _re.sub(r"[^a-z0-9._-]", "", slug)
    return slug or "imported-signature"


def _signature_form_values(record: dict | None = None, *, form=None) -> dict[str, str]:
    if form is not None:
        return {
            "slug": str(form.get("slug") or "").strip(),
            "name": str(form.get("name") or "").strip(),
            "description": str(form.get("description") or "").strip(),
            "html_content": str(form.get("html_content") or ""),
            "text_content": str(form.get("text_content") or ""),
            "priority": str(form.get("priority") or "0").strip() or "0",
            "is_default": "on" if form.get("is_default") == "on" else "",
            "schedule_start_on": str(form.get("schedule_start_on") or "").strip(),
            "schedule_end_on": str(form.get("schedule_end_on") or "").strip(),
            "signature_role": "additional" if form.get("signature_role") == "additional" else "primary",
            "target_mode": "conditions" if form.get("target_mode") == "conditions" else "everyone",
            "targeting_match": "any" if form.get("targeting_match") == "any" else "all",
            "targeting_rules": _form_targeting_rules(form),
        }
    if not record:
        return _empty_signature_form()
    return {
        "slug": str(record.get("slug") or "").strip(),
        "name": str(record.get("name") or "").strip(),
        "description": str(record.get("description") or "").strip(),
        "html_content": str(record.get("html_content") or ""),
        "text_content": str(record.get("text_content") or ""),
        "priority": str(record.get("priority") or 0),
        "is_default": "on" if record.get("is_default") else "",
        "schedule_start_on": record["schedule_start_on"].isoformat() if record.get("schedule_start_on") else "",
        "schedule_end_on": record["schedule_end_on"].isoformat() if record.get("schedule_end_on") else "",
        "signature_role": "additional" if record.get("signature_role") == "additional" else "primary",
        "target_mode": "conditions" if record.get("targeting_rules") else "everyone",
        "targeting_match": "any" if record.get("targeting_match") == "any" else "all",
        "targeting_rules": [
            {
                "field": str(rule.get("field") or ""),
                "operator": str(rule.get("operator") or "in"),
                "values": ", ".join(str(value) for value in rule.get("values") or []),
            }
            for rule in record.get("targeting_rules") or []
        ],
    }


async def _render_signature_form(
    request: Request,
    user: dict,
    company_id: int,
    *,
    template_record: dict | None = None,
    form_values: dict | None = None,
    preview: dict | None = None,
    selected_staff_id: int | None = None,
):
    staff_options = await signatures_service.list_preview_staff(company_id)
    extra = {
        "title": "Signature management",
        "template_record": template_record or {},
        "form_values": form_values or _signature_form_values(template_record),
        "preview": preview,
        "preview_staff": staff_options,
        "selected_staff_id": selected_staff_id,
        "schedule_timezone": signatures_service.get_schedule_timezone_name(),
        "variable_suggestions": await signatures_service.list_variable_suggestions(company_id),
        "targeting_fields": await signatures_service.list_targeting_fields(company_id),
        "targeting_operators": signatures_service.TARGETING_OPERATORS,
    }
    return await _main()._render_template("m365/signatures_form.html", request, user, extra=extra)


async def _signature_preview(company_id: int, form_values: dict, staff_id: int) -> dict:
    """Render the submitted signature for a staff member and report whether
    the submitted targeting includes them."""
    preview = await signatures_service.render_preview(
        company_id,
        html_content=form_values["html_content"],
        text_content=form_values["text_content"],
        staff_id=staff_id,
    )
    rules = []
    if form_values["target_mode"] == "conditions":
        rules = signatures_service.normalise_targeting_rules(form_values["targeting_rules"])
    staff = await signatures_service.with_custom_fields(
        company_id, await staff_repo.get_staff_by_id(staff_id) or {}
    )
    preview["targeted"] = signatures_service.template_applies_to_staff(
        {"targeting_rules": rules, "targeting_match": form_values["targeting_match"]}, staff
    )
    return preview


@router.get("/m365/out-of-office", response_class=HTMLResponse)
async def out_of_office_page(request: Request):
    user, company_id, redirect = await _oof_context(request)
    if redirect:
        return redirect
    mailboxes = await oof_service.get_selectable_mailboxes(company_id)
    can_write = await _main()._has_menu_page_access(
        request, user, "menu.m365.out_of_office", write=True
    )
    state_error = None
    try:
        states = await oof_service.get_automatic_replies(company_id)
    except m365_service.M365Error as exc:
        states, state_error = [], str(exc)
    return await _main()._render_template("m365/out_of_office.html", request, user, extra={
        "title": "Out of Office", "mailboxes": mailboxes, "can_write": can_write,
        "states": states, "state_error": state_error, "outcomes": [], "submitted": {},
        "schedules": await schedule_service.list_schedules(company_id),
        "now": datetime.now(timezone.utc),
    })


@router.post("/m365/out-of-office")
async def set_out_of_office(request: Request):
    user, company_id, redirect = await _oof_context(request, write=True)
    if redirect:
        return redirect
    form = await request.form()
    submitted = {
        "mailboxes": form.getlist("mailboxes"),
        "start_time": str(form.get("start_time", "")), "end_time": str(form.get("end_time", "")),
        "internal_message": str(form.get("internal_message", "")),
        "external_message": str(form.get("external_message", "")),
        "same_message": form.get("same_message") == "on",
        "external_audience": str(form.get("external_audience", "none")),
    }
    if form.get("intent") != "disable" and form.get("mode") == "later":
        return await _save_scheduled_reply(
            request, company_id, int(user["id"]), submitted, str(form.get("schedule_id") or "").strip()
        )
    try:
        if form.get("intent") == "disable":
            payload = OutOfOfficeDisable(mailboxes=form.getlist("mailboxes"))
            results = await oof_service.disable_automatic_replies(company_id, payload)
            action = "disable"
        else:
            payload = OutOfOfficeCreate(**submitted)
            results = await oof_service.set_automatic_replies(company_id, payload)
            action = "schedule"
    except (ValueError, ValidationError) as exc:
        return flash_redirect("/m365/out-of-office", str(exc), "error")
    except m365_service.M365Error as exc:
        return flash_redirect(
            "/m365/out-of-office", f"Microsoft 365 request failed: {exc}", "error"
        )
    failures = [result for result in results if not result["success"]]
    audit_after = {
        "mailboxes": [str(item) for item in payload.mailboxes],
        "success_count": len(results) - len(failures),
        "failure_count": len(failures),
    }
    if isinstance(payload, OutOfOfficeCreate):
        audit_after.update({
            "start_time": payload.start_time.isoformat(),
            "end_time": payload.end_time.isoformat(),
            "external_audience": payload.external_audience,
        })
    await audit_service.record(
        action=f"m365.out_of_office.{action}", request=request, user_id=int(user["id"]),
        entity_type="m365_mailbox", entity_id=None,
        after=audit_after,
    )
    mailboxes = await oof_service.get_selectable_mailboxes(company_id)
    can_write = True
    try:
        states, state_error = await oof_service.get_automatic_replies(company_id), None
    except m365_service.M365Error as exc:
        states, state_error = [], str(exc)
    return await _main()._render_template("m365/out_of_office.html", request, user, extra={
        "title": "Out of Office", "mailboxes": mailboxes, "can_write": can_write,
        "states": states, "state_error": state_error, "outcomes": results,
        "submitted": submitted, "completed_action": action,
        "schedules": await schedule_service.list_schedules(company_id),
        "now": datetime.now(timezone.utc),
    })


async def _save_scheduled_reply(
    request: Request, company_id: int, user_id: int, submitted: dict[str, Any], schedule_id: str
):
    """Keep a reply in MyPortal until it starts, leaving Microsoft 365 alone."""
    try:
        payload = OutOfOfficeCreate(**submitted)
        if schedule_id:
            schedule = await schedule_service.update_schedule(
                company_id, user_id, int(schedule_id), payload, request=request
            )
        else:
            schedule = await schedule_service.create_schedule(company_id, user_id, payload, request=request)
    except ValidationError as exc:
        message = str(exc.errors()[0]["msg"]).removeprefix("Value error, ")
        return flash_redirect("/m365/out-of-office", message, "error")
    except (LookupError, ValueError) as exc:
        return flash_redirect("/m365/out-of-office", str(exc), "error")
    count = len(schedule["mailboxes"])
    return flash_redirect(
        "/m365/out-of-office",
        f"Reply scheduled for {count} mailbox{'' if count == 1 else 'es'}. Current replies keep running until it starts.",
        "success",
    )


@router.post("/m365/out-of-office/scheduled/{schedule_id}/cancel")
async def cancel_scheduled_out_of_office(schedule_id: int, request: Request):
    user, company_id, redirect = await _oof_context(request, write=True)
    if redirect:
        return redirect
    try:
        await schedule_service.cancel_schedule(company_id, int(user["id"]), schedule_id, request=request)
    except LookupError as exc:
        return flash_redirect("/m365/out-of-office", str(exc), "error")
    return flash_redirect("/m365/out-of-office", "Scheduled reply cancelled.", "success")


@router.post("/m365/out-of-office/scheduled/{schedule_id}/retry")
async def retry_scheduled_out_of_office(schedule_id: int, request: Request):
    user, company_id, redirect = await _oof_context(request, write=True)
    if redirect:
        return redirect
    try:
        await schedule_service.retry_schedule(company_id, int(user["id"]), schedule_id, request=request)
    except (LookupError, ValueError) as exc:
        return flash_redirect("/m365/out-of-office", str(exc), "error")
    return flash_redirect("/m365/out-of-office", "Trying again within the next minute.", "success")


@router.get("/m365/signatures", response_class=HTMLResponse)
async def signatures_page(request: Request):
    user, company_id, redirect = await _signature_context(request)
    if redirect:
        return redirect
    templates = [
        {**template, "audience": signatures_service.describe_targeting(template)}
        for template in await signatures_service.list_templates(company_id)
    ]
    current_primary = await signatures_service.get_primary_template(company_id)
    company = await companies_repo.get_company_by_id(company_id) or {}
    can_write = await _main()._has_menu_page_access(
        request, user, "menu.m365.signatures", write=True
    )
    delivery_mode = signature_addin_service.get_delivery_mode(company)
    addin_registration = None
    if delivery_mode == signature_addin_service.DELIVERY_ADDIN:
        addin_registration = await signature_addin_service.get_registration_status(company_id)
    return await _main()._render_template(
        "m365/signatures.html",
        request,
        user,
        extra={
            "title": "Signature management",
            "current_primary": current_primary,
            "schedule_timezone": signatures_service.get_schedule_timezone_name(),
            "schedule_today": signatures_service.current_schedule_date(),
            "templates": templates,
            "classic_outlook_enabled": bool(company.get("classic_outlook_signatures_enabled")),
            "can_write": can_write,
            "delivery_mode": delivery_mode,
            "addin_registration": addin_registration,
            "portal_base_url": signature_addin_service.portal_base_url(),
        },
    )


def _signatures_return_url(value: object) -> str:
    """Only return to the signatures list or a deploy page after a mode change."""
    target = str(value or "")
    if re.fullmatch(r"/m365/signatures(?:/\d+/deploy)?", target):
        return target
    return "/m365/signatures"


@router.post("/m365/signatures/delivery-mode")
async def set_signature_delivery_mode(request: Request):
    user, company_id, redirect = await _signature_context(request, write=True)
    if redirect:
        return redirect
    form = await request.form()
    mode = str(form.get("mode") or "")
    return_url = _signatures_return_url(form.get("return_to"))
    company = await companies_repo.get_company_by_id(company_id) or {}
    previous = signature_addin_service.get_delivery_mode(company)
    try:
        await signature_addin_service.set_delivery_mode(company_id, mode)
    except ValueError as exc:
        return flash_redirect(return_url, str(exc), "error")
    except m365_service.M365Error as exc:
        return flash_redirect(
            return_url, f"Microsoft 365 did not accept the change: {exc}", "error"
        )
    addin = mode == signature_addin_service.DELIVERY_ADDIN
    if addin:
        await signature_addin_service.ensure_addin_id(company_id)
    await audit_service.record(
        action="m365.signatures.delivery_mode",
        request=request,
        user_id=int(user["id"]),
        entity_type="company",
        entity_id=company_id,
        before={"signature_delivery_mode": previous},
        after={
            "signature_delivery_mode": mode,
            "PostponeRoamingSignaturesUntilLater": not addin,
        },
    )
    message = (
        "Roaming signatures are on and the MyPortal Outlook add-in now delivers signatures. "
        "Finish the steps under Outlook add-in setup on the Signatures page if you have not already."
        if addin
        else "Roaming signatures are postponed and Deploy pushes signatures through Exchange Online. "
        "Outlook clients can take a few hours to pick up the change."
    )
    return flash_redirect(return_url, message, "success")


@router.post("/m365/signatures/addin/prepare")
async def prepare_signature_addin(request: Request):
    user, company_id, redirect = await _signature_context(request, write=True)
    if redirect:
        return redirect
    try:
        changed = await signature_addin_service.prepare_app_registration(company_id)
    except m365_service.M365Error as exc:
        return flash_redirect(
            "/m365/signatures", f"Could not update the app registration: {exc}", "error"
        )
    await audit_service.record(
        action="m365.signatures.addin_prepare",
        request=request,
        user_id=int(user["id"]),
        entity_type="company",
        entity_id=company_id,
        after={"changed": changed},
    )
    message = (
        "App registration updated: " + ", ".join(changed) + ". Grant admin consent next."
        if changed
        else "The app registration already has everything the add-in needs."
    )
    return flash_redirect("/m365/signatures", message, "success")


@router.get("/m365/signatures/addin/grant-consent")
async def grant_signature_addin_consent(request: Request):
    user, company_id, redirect = await _signature_context(request, write=True)
    if redirect:
        return redirect
    try:
        url = await signature_addin_service.admin_consent_url(company_id)
    except m365_service.M365Error as exc:
        return flash_redirect("/m365/signatures", str(exc), "error")
    return RedirectResponse(url, status_code=303)


@router.get("/m365/signatures/addin/consent")
async def signature_addin_consent_callback(request: Request):
    user, company_id, redirect = await _signature_context(request)
    if redirect:
        return redirect
    if str(request.query_params.get("admin_consent") or "").lower() == "true":
        return flash_redirect(
            "/m365/signatures",
            "Admin consent granted. Download the manifest and add it in Integrated Apps.",
            "success",
        )
    detail = str(request.query_params.get("error_description") or "").strip()[:300]
    message = "Admin consent was not granted." + (f" Microsoft said: {detail}" if detail else "")
    return flash_redirect("/m365/signatures", message, "error")


@router.get("/m365/signatures/addin/manifest.xml")
async def download_signature_addin_manifest(request: Request):
    user, company_id, redirect = await _signature_context(request, write=True)
    if redirect:
        return redirect
    base_url = signature_addin_service.portal_base_url()
    creds = await m365_service.get_credentials(company_id)
    client_id = str((creds or {}).get("client_id") or "").strip()
    if not base_url or not client_id:
        return flash_redirect(
            "/m365/signatures",
            "Connect Microsoft 365 and set PORTAL_URL to the portal's HTTPS address first.",
            "error",
        )
    company = await companies_repo.get_company_by_id(company_id) or {}
    manifest = signature_addin_service.build_manifest(
        addin_id=await signature_addin_service.ensure_addin_id(company_id, company),
        client_id=client_id,
        base_url=base_url,
        company_name=str(company.get("name") or ""),
    )
    return Response(
        manifest,
        media_type="application/xml",
        headers={"Content-Disposition": 'attachment; filename="myportal-signatures-manifest.xml"'},
    )


@router.post("/m365/signatures/classic-outlook")
async def set_classic_outlook_signatures(request: Request):
    user, company_id, redirect = await _signature_context(request, write=True)
    if redirect:
        return redirect
    enabled = (await request.form()).get("enabled") == "1"
    await companies_repo.update_company(
        company_id, classic_outlook_signatures_enabled=1 if enabled else 0
    )
    await audit_service.record(
        action="m365.signatures.classic_outlook",
        request=request,
        user_id=int(user["id"]),
        entity_type="company",
        entity_id=company_id,
        after={"classic_outlook_signatures_enabled": enabled},
    )
    await signature_deploy_service.notify_company_tray_devices(company_id)
    message = (
        "Classic Outlook signature sync enabled. Tray agents apply the active template within an hour."
        if enabled
        else "Classic Outlook signature sync disabled. Existing signatures on devices are left in place."
    )
    return flash_redirect("/m365/signatures", message, "success")


@router.get("/m365/signatures/new", response_class=HTMLResponse)
async def signature_new_page(request: Request):
    user, company_id, redirect = await _signature_context(request, write=True)
    if redirect:
        return redirect
    return await _render_signature_form(request, user, company_id)


@router.post("/m365/signatures/new")
async def create_signature_template(request: Request):
    user, company_id, redirect = await _signature_context(request, write=True)
    if redirect:
        return redirect
    form = await request.form()
    form_values = _signature_form_values(form=form)
    preview_staff_id = _optional_int(form.get("preview_staff_id"))
    if form.get("intent") == "preview":
        if not preview_staff_id:
            return flash_redirect("/m365/signatures/new", "Choose a staff member to preview this signature.", "error")
        try:
            preview = await _signature_preview(company_id, form_values, preview_staff_id)
        except (TypeError, ValueError) as exc:
            return flash_redirect("/m365/signatures/new", str(exc), "error")
        return await _render_signature_form(
            request,
            user,
            company_id,
            form_values=form_values,
            preview=preview,
            selected_staff_id=preview_staff_id,
        )
    try:
        created = await signatures_service.create_template(
            company_id=company_id,
            slug=form_values["slug"],
            name=form_values["name"],
            description=form_values["description"] or None,
            html_content=form_values["html_content"],
            text_content=form_values["text_content"] or None,
            priority=form_values["priority"],
            is_default=form_values["is_default"] == "on",
            schedule_start_on=form_values["schedule_start_on"] or None,
            schedule_end_on=form_values["schedule_end_on"] or None,
            user_id=int(user["id"]),
            **_signature_targeting_args(form_values),
        )
    except ValueError as exc:
        return flash_redirect("/m365/signatures/new", str(exc), "error")
    await audit_service.record(
        action="m365.signatures.create",
        request=request,
        user_id=int(user["id"]),
        entity_type="m365_signature_template",
        entity_id=int(created["id"]),
        after={
            "slug": created["slug"],
            "status": created["status"],
            "signature_role": created.get("signature_role"),
            "targeting_match": created.get("targeting_match"),
            "targeting_rules": created.get("targeting_rules") or [],
        },
    )
    return flash_redirect(f"/m365/signatures/{created['id']}/edit", "Signature template created.", "success")


@router.post("/m365/signatures/clean-html")
async def clean_signature_html(request: Request):
    """Convert signature HTML pasted into the editor (Outlook, Word, webmail)
    into self-contained HTML with inline styles."""
    _, _, redirect = await _signature_context(request, write=True)
    if redirect:
        return JSONResponse({"error": "Signature management permission required."}, status_code=403)
    try:
        payload = await request.json()
    except ValueError:
        payload = None
    html_content = payload.get("html") if isinstance(payload, dict) else None
    if not isinstance(html_content, str):
        return JSONResponse({"error": "Send the pasted HTML as {\"html\": \"...\"}."}, status_code=400)
    try:
        cleaned, missing_images = clean_pasted_signature_html(html_content)
    except ValueError:
        return JSONResponse({"error": PASTED_SIGNATURE_TOO_LARGE_MESSAGE}, status_code=413)
    return JSONResponse({"html": cleaned, "missing_images": missing_images})


@router.get("/m365/signatures/import", response_class=HTMLResponse)
async def import_signature_page(request: Request):
    user, company_id, redirect = await _signature_context(request, write=True)
    if redirect:
        return redirect
    return await _render_import_page(request, user, company_id, form_values={})


@router.post("/m365/signatures/import")
async def import_signature_zip(request: Request):
    user, company_id, redirect = await _signature_context(request, write=True)
    if redirect:
        return redirect

    form = await request.form()
    file_obj = form.get("file")

    if not file_obj or not getattr(file_obj, "filename", ""):
        return await _render_import_error(request, user, company_id, "Please select a ZIP file to upload.")

    filename = file_obj.filename or ""
    if not filename.lower().endswith(".zip"):
        return await _render_import_error(request, user, company_id, "The uploaded file must be a .zip file exported from Outlook.")

    zip_bytes = await file_obj.read()

    try:
        parsed = await import_outlook_signature(
            zip_bytes,
            filename=filename,
        )
    except ValueError as exc:
        return await _render_import_error(request, user, company_id, str(exc))

    # Build template fields
    name = (form.get("name") or parsed.source_name or "Imported signature").strip()
    if not name:
        name = "Imported signature"
    slug = (form.get("slug") or "").strip().lower().replace(" ", "-") or _slugify_name(name)
    description = (form.get("description") or "Imported from Outlook signature export").strip()

    try:
        created = await signatures_service.create_template(
            company_id=company_id,
            slug=slug,
            name=name,
            description=description or None,
            html_content=parsed.html_content,
            text_content=parsed.text_content or None,
            is_default=False,
            user_id=int(user["id"]),
            signature_role="primary",
            targeting_match="all",
            targeting_rules=[],
            skip_sanitization=True,
        )
    except ValueError as exc:
        return await _render_import_error(request, user, company_id, f"Could not create template: {exc}")

    await audit_service.record(
        action="m365.signatures.import",
        request=request,
        user_id=int(user["id"]),
        entity_type="m365_signature_template",
        entity_id=int(created["id"]),
        after={
            "slug": created["slug"],
            "name": name,
            "signature_role": "primary",
            "embedded_files": [f["name"] for f in parsed.files],
            "missing_images": parsed.missing_images,
            "source_zip": filename,
        },
    )

    if parsed.missing_images:
        return flash_redirect(
            f"/m365/signatures/{created['id']}/edit",
            f"Signature '{name}' imported, but these images were not found in the ZIP: "
            f"{', '.join(parsed.missing_images)}. Include the signature's _files folder "
            "in the ZIP and import it again.",
            "warning",
        )
    return flash_redirect(
        f"/m365/signatures/{created['id']}/edit",
        f"Signature '{name}' imported from Outlook successfully.",
        "success",
    )


async def _render_import_page(request: Request, user: dict, company_id: int, *, form_values: dict) -> HTMLResponse:
    """Render the import form page."""
    return await _main()._render_template(
        "m365/signatures_import.html", request, user,
        extra={"form_values": form_values},
    )


async def _render_import_error(request: Request, user: dict, company_id: int, message: str) -> HTMLResponse:
    """Render the import form with an error message."""
    return await _main()._render_template(
        "m365/signatures_import.html", request, user,
        extra={"form_values": {}, "import_error": message},
    )


@router.get("/m365/signatures/{template_id}/edit", response_class=HTMLResponse)
async def signature_edit_page(template_id: int, request: Request):
    user, company_id, redirect = await _signature_context(request, write=True)
    if redirect:
        return redirect
    template_record = await signatures_service.get_template(company_id, template_id)
    if not template_record:
        return flash_redirect("/m365/signatures", "Signature template not found.", "error")
    return await _render_signature_form(request, user, company_id, template_record=template_record)


@router.post("/m365/signatures/{template_id}/edit")
async def update_signature_template(template_id: int, request: Request):
    user, company_id, redirect = await _signature_context(request, write=True)
    if redirect:
        return redirect
    template_record = await signatures_service.get_template(company_id, template_id)
    if not template_record:
        return flash_redirect("/m365/signatures", "Signature template not found.", "error")
    form = await request.form()
    form_values = _signature_form_values(form=form)
    preview_staff_id = _optional_int(form.get("preview_staff_id"))
    if form.get("intent") == "preview":
        if not preview_staff_id:
            return flash_redirect(f"/m365/signatures/{template_id}/edit", "Choose a staff member to preview this signature.", "error")
        try:
            preview = await _signature_preview(company_id, form_values, preview_staff_id)
        except (TypeError, ValueError) as exc:
            return flash_redirect(f"/m365/signatures/{template_id}/edit", str(exc), "error")
        template_record = dict(template_record)
        template_record.update(form_values)
        return await _render_signature_form(
            request,
            user,
            company_id,
            template_record=template_record,
            form_values=form_values,
            preview=preview,
            selected_staff_id=preview_staff_id,
        )
    try:
        updated = await signatures_service.update_template(
            company_id,
            template_id,
            slug=form_values["slug"],
            name=form_values["name"],
            description=form_values["description"] or None,
            html_content=form_values["html_content"],
            text_content=form_values["text_content"] or None,
            priority=form_values["priority"],
            is_default=form_values["is_default"] == "on",
            schedule_start_on=form_values["schedule_start_on"] or None,
            schedule_end_on=form_values["schedule_end_on"] or None,
            user_id=int(user["id"]),
            **_signature_targeting_args(form_values),
        )
    except ValueError as exc:
        return flash_redirect(f"/m365/signatures/{template_id}/edit", str(exc), "error")
    if not updated:
        return flash_redirect("/m365/signatures", "Signature template not found.", "error")
    await audit_service.record(
        action="m365.signatures.update",
        request=request,
        user_id=int(user["id"]),
        entity_type="m365_signature_template",
        entity_id=int(updated["id"]),
        after={
            "slug": updated["slug"],
            "status": updated["status"],
            "signature_role": updated.get("signature_role"),
            "targeting_match": updated.get("targeting_match"),
            "targeting_rules": updated.get("targeting_rules") or [],
        },
    )
    return flash_redirect(f"/m365/signatures/{template_id}/edit", "Signature template updated.", "success")


@router.post("/m365/signatures/{template_id}/clone")
async def clone_signature_template(template_id: int, request: Request):
    user, company_id, redirect = await _signature_context(request, write=True)
    if redirect:
        return redirect
    cloned = await signatures_service.clone_template(company_id, template_id, user_id=int(user["id"]))
    if not cloned:
        return flash_redirect("/m365/signatures", "Signature template not found.", "error")
    return flash_redirect(f"/m365/signatures/{cloned['id']}/edit", "Signature template duplicated.", "success")


@router.post("/m365/signatures/{template_id}/publish")
async def publish_signature_template(template_id: int, request: Request):
    user, company_id, redirect = await _signature_context(request, write=True)
    if redirect:
        return redirect
    updated = await signatures_service.publish_template(company_id, template_id, user_id=int(user["id"]))
    if not updated:
        return flash_redirect("/m365/signatures", "Signature template not found.", "error")
    await signature_deploy_service.notify_company_tray_devices(company_id)
    return flash_redirect(f"/m365/signatures/{template_id}/edit", "Signature template published.", "success")


@router.post("/m365/signatures/{template_id}/disable")
async def disable_signature_template(template_id: int, request: Request):
    user, company_id, redirect = await _signature_context(request, write=True)
    if redirect:
        return redirect
    updated = await signatures_service.disable_template(company_id, template_id, user_id=int(user["id"]))
    if not updated:
        return flash_redirect("/m365/signatures", "Signature template not found.", "error")
    await signature_deploy_service.notify_company_tray_devices(company_id)
    return flash_redirect(f"/m365/signatures/{template_id}/edit", "Signature template disabled.", "success")


def _classic_outlook_sync_note(notified: int | None) -> str | None:
    if notified is None:
        return None
    if notified:
        return (
            f"Classic Outlook sync requested on {notified} connected tray device(s); "
            "other devices update within an hour."
        )
    return "Classic Outlook signatures update on tray devices within an hour."


async def _render_signature_deploy(
    request: Request,
    user: dict,
    company_id: int,
    template_record: dict,
    *,
    outcomes: list | None = None,
    submitted: dict | None = None,
    classic_note: str | None = None,
):
    company = await companies_repo.get_company_by_id(company_id) or {}
    delivery_mode = signature_addin_service.get_delivery_mode(company)
    roaming = await signature_deploy_service.get_roaming_signature_status(company_id)
    return await _main()._render_template(
        "m365/signatures_deploy.html",
        request,
        user,
        extra={
            "title": "Deploy signature",
            "template_record": template_record,
            "targets": await signature_deploy_service.list_deployment_targets(
                company_id, template_record
            ),
            "targeting_summary": signatures_service.describe_targeting(template_record),
            "roaming": roaming,
            "delivery_mode": delivery_mode,
            "tenant_matches_mode": signature_addin_service.tenant_matches_mode(delivery_mode, roaming),
            "max_mailboxes": signature_deploy_service.MAX_DEPLOY_MAILBOXES,
            "outcomes": outcomes or [],
            "submitted": submitted or {},
            "classic_note": classic_note,
        },
    )


@router.get("/m365/signatures/{template_id}/deploy", response_class=HTMLResponse)
async def signature_deploy_page(template_id: int, request: Request):
    user, company_id, redirect = await _signature_context(request, write=True)
    if redirect:
        return redirect
    template_record = await signatures_service.get_template(company_id, template_id)
    if not template_record:
        return flash_redirect("/m365/signatures", "Signature template not found.", "error")
    return await _render_signature_deploy(request, user, company_id, template_record)


@router.post("/m365/signatures/{template_id}/deploy")
async def deploy_signature_template(template_id: int, request: Request):
    user, company_id, redirect = await _signature_context(request, write=True)
    if redirect:
        return redirect
    deploy_url = f"/m365/signatures/{template_id}/deploy"
    template_record = await signatures_service.get_template(company_id, template_id)
    if not template_record:
        return flash_redirect("/m365/signatures", "Signature template not found.", "error")
    company = await companies_repo.get_company_by_id(company_id) or {}
    if signature_addin_service.get_delivery_mode(company) != signature_addin_service.DELIVERY_EXCHANGE:
        return flash_redirect(
            deploy_url,
            "This company delivers signatures with the Outlook add-in, so there is nothing to push "
            "to Exchange. Switch to Exchange push on the Signatures page to deploy.",
            "error",
        )
    form = await request.form()
    submitted = {
        "mailboxes": [str(item) for item in form.getlist("mailboxes")],
        "auto_add_new": form.get("auto_add_new") == "on",
        "auto_add_reply": form.get("auto_add_reply") == "on",
    }
    # Classic Outlook is synced by the tray agent, not Exchange Online, so it
    # is requested first and is unaffected by the Exchange deployment below.
    classic_notified = None
    if template_record.get("status") == "published":
        classic_notified = await signature_deploy_service.request_classic_outlook_sync(company_id)
    classic_note = _classic_outlook_sync_note(classic_notified)
    try:
        results = await signature_deploy_service.deploy_template(
            company_id,
            template_id,
            submitted["mailboxes"],
            auto_add_new=submitted["auto_add_new"],
            auto_add_reply=submitted["auto_add_reply"],
        )
    except ValueError as exc:
        return flash_redirect(deploy_url, " ".join(filter(None, (str(exc), classic_note))), "error")
    except m365_service.M365Error as exc:
        return flash_redirect(
            deploy_url,
            " ".join(filter(None, (f"Exchange Online deployment failed: {exc}", classic_note))),
            "error",
        )
    failures = [result for result in results if not result["success"]]
    await audit_service.record(
        action="m365.signatures.deploy",
        request=request,
        user_id=int(user["id"]),
        entity_type="m365_signature_template",
        entity_id=template_id,
        after={
            "slug": template_record.get("slug"),
            "mailboxes": [result["mailbox"] for result in results],
            "success_count": len(results) - len(failures),
            "failure_count": len(failures),
            "auto_add_new": submitted["auto_add_new"],
            "auto_add_reply": submitted["auto_add_reply"],
            "classic_outlook_devices_notified": classic_notified,
        },
    )
    return await _render_signature_deploy(
        request,
        user,
        company_id,
        template_record,
        outcomes=results,
        submitted=submitted,
        classic_note=classic_note,
    )


@router.post("/m365/signatures/{template_id}/delete")
async def delete_signature_template(template_id: int, request: Request):
    user, company_id, redirect = await _signature_context(request, write=True)
    if redirect:
        return redirect
    deleted = await signatures_service.delete_template(company_id, template_id)
    if not deleted:
        return flash_redirect("/m365/signatures", "Signature template not found.", "error")
    await audit_service.record(
        action="m365.signatures.delete",
        request=request,
        user_id=int(user["id"]),
        entity_type="m365_signature_template",
        entity_id=template_id,
        after=None,
    )
    await signature_deploy_service.notify_company_tray_devices(company_id)
    return flash_redirect("/m365/signatures", "Signature template deleted.", "success")


@router.get("/m365/spam-purge", response_class=HTMLResponse)
async def spam_purge_page(request: Request):
    user, company_id, redirect = await _context(request)
    if redirect:
        return redirect
    history = await purge_repo.list_requests(company_id)
    return await _main()._render_template("m365/spam_purge.html", request, user, extra={
        "title": "Spam search & purge", "requests": history,
        "active_jobs": any(
            row["search_status"] in {"queued", "starting", "running"}
            or row["purge_status"] in {"queued", "starting", "running"}
            for row in history
        ),
    })


@router.post("/m365/spam-purge/search")
async def create_and_start_search(request: Request):
    user, company_id, redirect = await _context(request)
    if redirect:
        return redirect
    form = await request.form()
    try:
        payload = SpamPurgeRequestCreate(
            sender=form.get("sender") or None,
            subject=form.get("subject") or None,
            received_from=date.fromisoformat(str(form["receivedFrom"])) if form.get("receivedFrom") else None,
            received_to=date.fromisoformat(str(form["receivedTo"])) if form.get("receivedTo") else None,
            content_match_query=form.get("contentMatchQuery") or None,
        )
        item = await purge_service.create_request(company_id, int(user["id"]), payload.model_dump())
        await purge_service.start_search(int(item["id"]), company_id)
    except (ValueError, ValidationError, m365_service.M365Error) as exc:
        return flash_redirect("/m365/spam-purge", str(exc), "error")
    await audit_service.record(
        action="m365.spam_search.start", request=request, user_id=int(user["id"]),
        entity_type="m365_spam_purge_request", entity_id=int(item["id"]),
        after={"query": item["content_match_query"]},
    )
    return flash_redirect("/m365/spam-purge", "Compliance search queued.", "success")


@router.post("/m365/spam-purge/{request_id}/purge")
async def purge_search_result(request_id: int, request: Request):
    user, company_id, redirect = await _context(request)
    if redirect:
        return redirect
    confirmation = (await request.form()).get("confirmation", "")
    if str(confirmation).strip().upper() != "PURGE":
        return flash_redirect("/m365/spam-purge", "Type PURGE to confirm permanent deletion.", "error")
    try:
        item = await purge_service.start_purge(request_id, company_id)
    except (LookupError, ValueError, m365_service.M365Error) as exc:
        return flash_redirect("/m365/spam-purge", str(exc), "error")
    await audit_service.record(
        action="m365.spam_purge.start", request=request, user_id=int(user["id"]),
        entity_type="m365_spam_purge_request", entity_id=request_id,
        before={"matched_items": item.get("matched_items")}, after={"purge_type": "HardDelete"},
    )
    return flash_redirect("/m365/spam-purge", "Hard-delete purge queued.", "success")


@router.post("/m365/spam-purge/{request_id}/retry")
async def retry_failed_search(request_id: int, request: Request):
    user, company_id, redirect = await _context(request)
    if redirect:
        return redirect
    try:
        item = await purge_service.start_search(request_id, company_id)
    except (LookupError, ValueError, m365_service.M365Error) as exc:
        return flash_redirect("/m365/spam-purge", str(exc), "error")
    await audit_service.record(
        action="m365.spam_search.retry", request=request, user_id=int(user["id"]),
        entity_type="m365_spam_purge_request", entity_id=request_id,
        before={"search_status": "failed"},
        after={"search_status": item.get("search_status")},
    )
    return flash_redirect("/m365/spam-purge", "Compliance search retry queued.", "success")


@router.post("/m365/spam-purge/{request_id}/verify")
async def verify_purge_result(request_id: int, request: Request):
    user, company_id, redirect = await _context(request)
    if redirect:
        return redirect
    try:
        await purge_service.start_verification(request_id, company_id)
    except (LookupError, ValueError, m365_service.M365Error) as exc:
        return flash_redirect("/m365/spam-purge", str(exc), "error")
    await audit_service.record(
        action="m365.spam_purge.verify", request=request, user_id=int(user["id"]),
        entity_type="m365_spam_purge_request", entity_id=request_id,
        after={"verification_only": True},
    )
    return flash_redirect("/m365/spam-purge", "Purge verification queued. No new deletion will be submitted.", "success")


_REPORTED_KINDS = {"all", "phish", "junk"}
_REPORTED_IGNORED_FILTERS = {"hide", "show", "only"}


def _reported_filters(values) -> tuple[str, int, str]:
    """Return validated (kind, days, ignored) filters from query or form values."""
    kind = str(values.get("kind") or "all").lower()
    if kind not in _REPORTED_KINDS:
        kind = "all"
    try:
        days = int(values.get("days") or reported_service.DEFAULT_LOOKBACK_DAYS)
    except (TypeError, ValueError):
        days = reported_service.DEFAULT_LOOKBACK_DAYS
    days = max(1, min(days, reported_service.MAX_LOOKBACK_DAYS))
    ignored = str(values.get("ignored") or "hide").lower()
    if ignored not in _REPORTED_IGNORED_FILTERS:
        ignored = "hide"
    return kind, days, ignored


def _reported_emails_url(kind: str, days: int, ignored: str) -> str:
    return "/m365/reported-emails?" + urlencode({"kind": kind, "days": days, "ignored": ignored})


@router.get("/m365/reported-emails", response_class=HTMLResponse)
async def reported_emails_page(request: Request):
    user, company_id, redirect = await _context(request)
    if redirect:
        return redirect
    kind, days, ignored = _reported_filters(request.query_params)
    alerts: list[dict] = []
    warnings: list[str] = []
    load_error = None
    try:
        alerts, warnings = await reported_service.load_reported_emails(company_id, days=days)
    except (reported_service.ReportedEmailError, m365_service.M365Error) as exc:
        load_error = str(exc)
    if kind != "all":
        alerts = [alert for alert in alerts if alert["kind"] == kind]
    searches = await purge_repo.list_by_source_alerts(company_id)
    ignores = await ignores_repo.list_ignored(company_id)
    for alert in alerts:
        alert["search"] = searches.get(alert["id"])
        alert["ignored"] = alert["id"] in ignores
    ignored_count = sum(1 for alert in alerts if alert["ignored"])
    if ignored == "hide":
        alerts = [alert for alert in alerts if not alert["ignored"]]
    elif ignored == "only":
        alerts = [alert for alert in alerts if alert["ignored"]]
    return await _main()._render_template("m365/reported_emails.html", request, user, extra={
        "title": "Reported emails", "alerts": alerts, "load_error": load_error,
        "load_warnings": warnings,
        "kind": kind, "days": days, "ignored": ignored, "ignored_count": ignored_count,
    })


async def _set_reported_email_ignored(alert_id: str, request: Request, *, ignore: bool):
    user, company_id, redirect = await _context(request)
    if redirect:
        return redirect
    form = await request.form()
    back = _reported_emails_url(*_reported_filters(form))
    if not reported_service.is_valid_alert_id(alert_id):
        return flash_redirect(back, "Reported email not found.", "error")
    if ignore:
        changed = await ignores_repo.ignore(company_id, alert_id, int(user["id"]))
        message = "Report ignored. Show ignored reports to see it again."
    else:
        await ignores_repo.unignore(company_id, alert_id)
        changed = True
        message = "Report restored."
    if changed:
        await audit_service.record(
            action="m365.reported_email." + ("ignore" if ignore else "unignore"),
            request=request, user_id=int(user["id"]),
            entity_type="m365_reported_email", entity_id=None,
            after={"alert_id": alert_id, "ignored": ignore},
        )
    return flash_redirect(back, message, "success")


@router.post("/m365/reported-emails/{alert_id}/ignore")
async def ignore_reported_email(alert_id: str, request: Request):
    return await _set_reported_email_ignored(alert_id, request, ignore=True)


@router.post("/m365/reported-emails/{alert_id}/unignore")
async def unignore_reported_email(alert_id: str, request: Request):
    return await _set_reported_email_ignored(alert_id, request, ignore=False)


@router.post("/m365/reported-emails/{alert_id}/search")
async def create_search_from_reported_email(alert_id: str, request: Request):
    user, company_id, redirect = await _context(request)
    if redirect:
        return redirect
    try:
        item, created = await reported_service.create_search_from_alert(
            company_id, int(user["id"]), alert_id,
        )
    except (LookupError, ValueError, reported_service.ReportedEmailError, m365_service.M365Error) as exc:
        return flash_redirect("/m365/reported-emails", str(exc), "error")
    if not created:
        return flash_redirect(
            "/m365/spam-purge",
            "A search already exists for this alert. Review it below.",
            "info",
        )
    await audit_service.record(
        action="m365.spam_search.start", request=request, user_id=int(user["id"]),
        entity_type="m365_spam_purge_request", entity_id=int(item["id"]),
        after={"query": item["content_match_query"], "source_alert_id": alert_id},
    )
    return flash_redirect(
        "/m365/spam-purge",
        "Compliance search queued from the reported email. Review the matches before purging.",
        "success",
    )
