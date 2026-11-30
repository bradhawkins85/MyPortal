"""RMM uptime and availability reports (:mod:`app.services.rmm_availability`).

Technician side (company scoped, ``menu.rmm_scripts``):

* ``GET /rmm/availability?month=YYYY-MM`` the company's monthly report:
  availability per device and overall, a day-by-day strip, Windows patch
  compliance and checks failing now
* ``GET /rmm/availability/report.pdf?month=YYYY-MM`` the same as a PDF
* ``GET /api/rmm/availability?month=YYYY-MM`` the report as JSON
"""

from __future__ import annotations

import re
from io import BytesIO
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse

from app.services import rmm_availability

from .routes import _assets_routes, _context, _serialise

router = APIRouter(tags=["RMM availability"])

PAGE_PATH = "/rmm/availability"


async def _report(request: Request, month: str | None, *, api: bool = False):
    context = await _context(request, api=api)
    if isinstance(context, RedirectResponse):
        return context
    user, company, company_id, _can_run = context
    report = await rmm_availability.report(company_id, rmm_availability.parse_month(month))
    return user, company, report


@router.get(PAGE_PATH, response_class=HTMLResponse, summary="RMM uptime and availability report")
async def availability_page(request: Request, month: str | None = Query(default=None, max_length=7)):
    loaded = await _report(request, month)
    if isinstance(loaded, RedirectResponse):
        return loaded
    user, company, report = loaded
    return await _assets_routes()._main()._render_template(
        "rmm/availability.html", request, user,
        extra={"title": "Availability", "company": company, "report": report},
    )


def _file_name(company: Any, report: dict[str, Any]) -> str:
    name = str((company or {}).get("name") if isinstance(company, dict) else getattr(company, "name", "") or "company")
    safe = re.sub(r"[^A-Za-z0-9]+", "-", name).strip("-")[:60] or "company"
    return f"availability-{safe}-{report['month_value']}.pdf"


@router.get(PAGE_PATH + "/report.pdf", summary="RMM availability report as a PDF")
async def availability_pdf(request: Request, month: str | None = Query(default=None, max_length=7)):
    loaded = await _report(request, month)
    if isinstance(loaded, RedirectResponse):
        return loaded
    _user, company, report = loaded
    try:
        from weasyprint import HTML  # type: ignore

        from app.services.pdf_rendering import pdf_url_fetcher
    except (ImportError, OSError) as exc:  # pragma: no cover - depends on native libraries
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail="PDF export requires WeasyPrint and its native dependencies") from exc
    html = _assets_routes()._main().templates.env.get_template("rmm/availability_pdf.html").render(
        company=company, report=report)
    buffer = BytesIO()
    HTML(string=html, url_fetcher=pdf_url_fetcher()).write_pdf(buffer)
    return StreamingResponse(iter([buffer.getvalue()]), media_type="application/pdf",
                             headers={"Content-Disposition": f'attachment; filename="{_file_name(company, report)}"'})


@router.get("/api/rmm/availability", summary="RMM uptime and availability report as JSON")
async def availability_api(request: Request, month: str | None = Query(default=None, max_length=7)):
    _user, _company, report = await _report(request, month, api=True)
    return {
        **{key: value for key, value in (_serialise({k: v for k, v in report.items()
                                                    if k not in ("devices", "days", "patch")}) or {}).items()},
        "devices": [_serialise(item) for item in report["devices"]],
        "days": [_serialise(item) for item in report["days"]],
        "patch": report["patch"],
    }
