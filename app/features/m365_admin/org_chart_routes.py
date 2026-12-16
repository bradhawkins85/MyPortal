"""Office 365 org chart built from active staff and their managers."""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from app.security.flash import flash_redirect
from app.services import audit as audit_service
from app.services import m365_org_chart as org_chart_service

router = APIRouter(tags=["Office365 Org Chart"])

PAGE = "/m365/org-chart"
MENU_KEY = "menu.m365.org_chart"


def _main():
    from app import main as main_module
    return main_module


async def _context(request: Request, *, write: bool = False):
    user, redirect = await _main()._require_menu_page_access(
        request,
        MENU_KEY,
        write=write,
        detail="Org chart permission required",
    )
    if redirect:
        return None, None, redirect
    company_id = getattr(request.state, "active_company_id", None) or user.get("company_id")
    if company_id is None:
        return user, None, flash_redirect("/", "Select a company first.", "error")
    return user, int(company_id), None


@router.get(PAGE, response_class=HTMLResponse)
async def org_chart_page(request: Request):
    """Show the company's org chart, top-down from people with no manager."""
    user, company_id, redirect = await _context(request)
    if redirect:
        return redirect
    can_write = await _main()._has_menu_page_access(request, user, MENU_KEY, write=True)
    chart = await org_chart_service.get_org_chart(company_id)
    return await _main()._render_template(
        "m365/org_chart.html",
        request,
        user,
        extra={"title": "Org Chart", "chart": chart, "can_write": can_write},
    )


async def _set_hidden(request: Request, staff_id: int, hidden: bool):
    user, company_id, redirect = await _context(request, write=True)
    if redirect:
        return redirect
    try:
        member = await org_chart_service.set_hidden(
            company_id, staff_id, hidden, int(user["id"])
        )
    except LookupError:
        return flash_redirect(PAGE, "That person is no longer an active staff member.", "error")
    await audit_service.record(
        action="m365.org_chart.hide" if hidden else "m365.org_chart.show",
        request=request,
        user_id=int(user["id"]),
        entity_type="staff",
        entity_id=staff_id,
        after={"company_id": company_id, "hidden": hidden},
    )
    name = " ".join(
        part for part in (member.get("first_name"), member.get("last_name")) if part
    ) or "Staff member"
    message = f"{name} is hidden from the org chart." if hidden else f"{name} is shown on the org chart again."
    return flash_redirect(PAGE, message, "success")


@router.post(PAGE + "/staff/{staff_id}/hide")
async def hide_from_org_chart(request: Request, staff_id: int):
    """Hide a staff member from the chart; their reports move up to the next manager shown."""
    return await _set_hidden(request, staff_id, True)


@router.post(PAGE + "/staff/{staff_id}/show")
async def show_on_org_chart(request: Request, staff_id: int):
    """Show a hidden staff member on the chart again."""
    return await _set_hidden(request, staff_id, False)
