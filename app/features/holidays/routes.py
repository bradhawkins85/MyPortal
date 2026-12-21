"""Holiday admin page routes for the ``holidays`` feature pack."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from app.repositories import holidays as holidays_repo
from app.security.flash import flash_redirect
from app.services import audit as audit_service
from app.services import holidays as holidays_service

router = APIRouter(tags=["Holidays"])

_URL = "/admin/holidays"


def _main():
    from app import main as main_module

    return main_module


def _parse_date(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value or "").strip())
    except ValueError:
        return None


def _parse_form(form: Any) -> tuple[str, date | None, date | None]:
    name = str(form.get("name") or "").strip()
    return name, _parse_date(form.get("startsOn")), _parse_date(form.get("endsOn"))


def _audit_values(record: dict[str, Any] | None) -> dict[str, Any] | None:
    if not record:
        return None
    return {
        "name": record.get("name"),
        "starts_on": record["starts_on"].isoformat() if record.get("starts_on") else None,
        "ends_on": record["ends_on"].isoformat() if record.get("ends_on") else None,
    }


def format_day(value: date) -> str:
    """A calendar day as people read it, e.g. ``Fri 18 Dec 2026`` (no time zone shift)."""

    return f"{value:%a} {value.day} {value:%b %Y}"


def _describe(record: dict[str, Any]) -> dict[str, Any]:
    starts_on: date = record["starts_on"]
    ends_on: date = record["ends_on"]
    reopens = ends_on + timedelta(days=1)
    return {
        **record,
        "days": (ends_on - starts_on).days + 1,
        "reopens": reopens,
        "starts_label": format_day(starts_on),
        "ends_label": format_day(ends_on),
        "reopens_label": format_day(reopens),
    }


def group_holidays(records: list[dict[str, Any]], today: date) -> dict[str, list[dict[str, Any]]]:
    """Split holidays into current, upcoming (soonest first) and past (latest first)."""

    groups: dict[str, list[dict[str, Any]]] = {"current": [], "upcoming": [], "past": []}
    for record in records:
        if not record.get("starts_on") or not record.get("ends_on"):
            continue
        described = _describe(record)
        if record["ends_on"] < today:
            groups["past"].append(described)
        elif record["starts_on"] > today:
            groups["upcoming"].append(described)
        else:
            groups["current"].append(described)
    groups["current"].sort(key=lambda r: (r["starts_on"], r["id"]))
    groups["upcoming"].sort(key=lambda r: (r["starts_on"], r["id"]))
    groups["past"].sort(key=lambda r: (r["ends_on"], r["id"]), reverse=True)
    return groups


@router.get("/admin/holidays", response_class=HTMLResponse)
async def admin_holidays_page(request: Request):
    user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    records = await holidays_repo.list_holidays()
    today = holidays_service.today()
    groups = group_holidays(records, today)
    extra = {
        "title": "Holidays",
        "holiday_groups": groups,
        "holiday_total": sum(len(items) for items in groups.values()),
        "holiday_today": today,
        "holiday_today_label": format_day(today),
        "holiday_max_name_length": holidays_service.MAX_NAME_LENGTH,
    }
    return await _main()._render_template("admin/holidays.html", request, user, extra=extra)


@router.post("/admin/holidays")
async def admin_create_holiday(request: Request):
    user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    name, starts_on, ends_on = _parse_form(await request.form())
    error = holidays_service.validate(name, starts_on, ends_on)
    if error:
        return flash_redirect(_URL, error, "error")
    created = await holidays_repo.create_holiday(name=name, starts_on=starts_on, ends_on=ends_on)
    await holidays_service.after_change()
    await audit_service.log_action(
        action="holiday.create",
        user_id=(user or {}).get("id"),
        entity_type="holiday",
        entity_id=(created or {}).get("id"),
        new_value=_audit_values(created),
        request=request,
    )
    return flash_redirect(_URL, f"{name} added.", "success")


@router.post("/admin/holidays/{holiday_id}")
async def admin_update_holiday(holiday_id: int, request: Request):
    user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    existing = await holidays_repo.get_holiday(holiday_id)
    if not existing:
        return flash_redirect(_URL, "That holiday no longer exists.", "error")
    name, starts_on, ends_on = _parse_form(await request.form())
    error = holidays_service.validate(name, starts_on, ends_on)
    if error:
        return flash_redirect(_URL, error, "error")
    updated = await holidays_repo.update_holiday(
        holiday_id, name=name, starts_on=starts_on, ends_on=ends_on
    )
    await holidays_service.after_change()
    await audit_service.log_action(
        action="holiday.update",
        user_id=(user or {}).get("id"),
        entity_type="holiday",
        entity_id=holiday_id,
        previous_value=_audit_values(existing),
        new_value=_audit_values(updated),
        request=request,
    )
    return flash_redirect(_URL, f"{name} saved.", "success")


@router.post("/admin/holidays/{holiday_id}/delete")
async def admin_delete_holiday(holiday_id: int, request: Request):
    user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    existing = await holidays_repo.get_holiday(holiday_id)
    if not existing:
        return flash_redirect(_URL, "That holiday no longer exists.", "error")
    await holidays_repo.delete_holiday(holiday_id)
    await holidays_service.after_change()
    await audit_service.log_action(
        action="holiday.delete",
        user_id=(user or {}).get("id"),
        entity_type="holiday",
        entity_id=holiday_id,
        previous_value=_audit_values(existing),
        request=request,
    )
    return flash_redirect(_URL, f"{existing.get('name') or 'Holiday'} deleted.", "success")
