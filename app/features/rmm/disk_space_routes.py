"""Disk space forecasts (:mod:`app.services.rmm_disk_forecasts`).

Technician side (company scoped, ``menu.rmm_scripts``):

* ``GET /rmm/disk-space`` every drive on the company's devices and when it
  fills up, soonest first
* ``GET /api/rmm/disk-space`` the same as JSON
"""

from __future__ import annotations

from datetime import date
from typing import Literal

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, Field

from app.services import rmm_disk_forecasts

from .routes import _assets_routes, _context

router = APIRouter(tags=["RMM disk space"])

PAGE_PATH = "/rmm/disk-space"


class DriveForecast(BaseModel):
    asset_id: int | None = Field(description="The device's asset, when it is linked to one.")
    device: str
    drive: str = Field(description="A drive letter such as C:, or a mount point such as /var.")
    status: Literal["filling", "steady", "varies", "learning", "stale"] = Field(
        description="varies: space is freed regularly. learning: not enough readings yet. "
                    "stale: no reading in the last week.")
    days_left: int | None = Field(description="Days until the drive is full, when it is filling up.")
    full_on: date | None
    daily_loss_bytes: int | None = Field(description="Free space lost a day.")
    total_bytes: int
    free_bytes: int
    read_on: date = Field(description="The day (UTC) of the last reading.")


class DiskSpaceReport(BaseModel):
    drives: list[DriveForecast]


@router.get(PAGE_PATH, response_class=HTMLResponse, summary="Disk space forecasts")
async def disk_space_page(request: Request):
    context = await _context(request)
    if isinstance(context, RedirectResponse):
        return context
    user, company, company_id, can_edit = context
    return await _assets_routes()._main()._render_template(
        "rmm/disk_space.html", request, user,
        extra={"title": "Disk space", "company": company, "can_edit": can_edit,
               "report": await rmm_disk_forecasts.company_report(company_id)},
    )


@router.get("/api/rmm/disk-space", response_model=DiskSpaceReport, summary="When each drive on the company's devices fills up")
async def disk_space_api(request: Request) -> DiskSpaceReport:
    _user, _company, company_id, _can_edit = await _context(request, api=True)
    report = await rmm_disk_forecasts.company_report(company_id)
    return DiskSpaceReport(drives=[DriveForecast.model_validate(
        {name: item[name] for name in DriveForecast.model_fields}) for item in report["drives"]])
