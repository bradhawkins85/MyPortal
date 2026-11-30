"""Routes for the utilisation and profitability report (:mod:`app.services.utilisation`)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse, Response

from app.api.dependencies.auth import require_super_admin
from app.services import utilisation

router = APIRouter(tags=["Utilisation"])

PAGE_PATH = "/admin/utilisation"


def _main():
    from app import main as main_module

    return main_module


def _options(month: str | None, hours_per_day: str | None, cost_per_hour: str | None) -> dict[str, Any]:
    return {"month": utilisation.parse_month(month),
            "hours_per_day": utilisation.parse_number(hours_per_day, utilisation.DEFAULT_HOURS_PER_DAY, 1, 24),
            "cost_per_hour": utilisation.parse_number(cost_per_hour, 0.0, 0, 100_000)}


@router.get(PAGE_PATH, response_class=HTMLResponse, summary="Technician utilisation and profitability")
async def utilisation_page(request: Request, month: str | None = Query(default=None, max_length=7),
                           hours_per_day: str | None = Query(default=None, max_length=8),
                           cost_per_hour: str | None = Query(default=None, max_length=12)):
    user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    options = _options(month, hours_per_day, cost_per_hour)
    data = await utilisation.build(options["month"], hours_per_day=options["hours_per_day"],
                                   cost_per_hour=options["cost_per_hour"])
    return await _main()._render_template("utilisation/index.html", request, user,
                                          extra={"title": "Utilisation", "report": data})


@router.get(PAGE_PATH + ".csv", summary="Technician utilisation and profitability as CSV")
async def utilisation_csv(month: str | None = Query(default=None, max_length=7),
                          hours_per_day: str | None = Query(default=None, max_length=8),
                          cost_per_hour: str | None = Query(default=None, max_length=12),
                          _: dict = Depends(require_super_admin)):
    options = _options(month, hours_per_day, cost_per_hour)
    data = await utilisation.build(options["month"], hours_per_day=options["hours_per_day"],
                                   cost_per_hour=options["cost_per_hour"])
    return Response(utilisation.csv_text(data), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="utilisation-{data["month_value"]}.csv"'})


@router.get("/api/utilisation", summary="Technician utilisation and profitability as JSON")
async def utilisation_api(month: str | None = Query(default=None, max_length=7),
                          hours_per_day: str | None = Query(default=None, max_length=8),
                          cost_per_hour: str | None = Query(default=None, max_length=12),
                          _: dict = Depends(require_super_admin)):
    options = _options(month, hours_per_day, cost_per_hour)
    data = await utilisation.build(options["month"], hours_per_day=options["hours_per_day"],
                                   cost_per_hour=options["cost_per_hour"])
    return {**data, "month": data["month"].isoformat()}
