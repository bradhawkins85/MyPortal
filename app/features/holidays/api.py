"""REST API for holidays (``/api/holidays``)."""

from __future__ import annotations

from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, Field

from app.api.dependencies.auth import require_super_admin
from app.repositories import holidays as holidays_repo
from app.services import audit as audit_service
from app.services import holidays as holidays_service

router = APIRouter(prefix="/api/holidays", tags=["Holidays"])


class HolidayIn(BaseModel):
    name: str = Field(..., description="Holiday name, e.g. Christmas 2026", max_length=150)
    starts_on: date = Field(..., description="First closed day (inclusive)")
    ends_on: date = Field(..., description="Last closed day (inclusive)")


class HolidayOut(BaseModel):
    id: int
    name: str
    starts_on: date
    ends_on: date


def _validated(payload: HolidayIn) -> tuple[str, date, date]:
    name = payload.name.strip()
    error = holidays_service.validate(name, payload.starts_on, payload.ends_on)
    if error:
        raise HTTPException(status_code=422, detail=error)
    return name, payload.starts_on, payload.ends_on


def _audit_values(record: dict[str, Any] | None) -> dict[str, Any] | None:
    if not record:
        return None
    return {
        "name": record.get("name"),
        "starts_on": str(record.get("starts_on") or ""),
        "ends_on": str(record.get("ends_on") or ""),
    }


@router.get("", response_model=list[HolidayOut], summary="List holidays")
async def list_holidays(_: dict = Depends(require_super_admin)) -> list[dict[str, Any]]:
    return await holidays_repo.list_holidays()


@router.get("/{holiday_id}", response_model=HolidayOut, summary="Get a holiday")
async def get_holiday(holiday_id: int, _: dict = Depends(require_super_admin)) -> dict[str, Any]:
    record = await holidays_repo.get_holiday(holiday_id)
    if not record:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Holiday not found")
    return record


@router.post("", response_model=HolidayOut, status_code=status.HTTP_201_CREATED, summary="Create a holiday")
async def create_holiday(
    payload: HolidayIn, request: Request, user: dict = Depends(require_super_admin)
) -> dict[str, Any]:
    name, starts_on, ends_on = _validated(payload)
    created = await holidays_repo.create_holiday(name=name, starts_on=starts_on, ends_on=ends_on)
    if not created:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Holiday was not saved")
    await holidays_service.after_change()
    await audit_service.log_action(
        action="holiday.create",
        user_id=user.get("id"),
        entity_type="holiday",
        entity_id=created.get("id"),
        new_value=_audit_values(created),
        request=request,
    )
    return created


@router.put("/{holiday_id}", response_model=HolidayOut, summary="Update a holiday")
async def update_holiday(
    holiday_id: int,
    payload: HolidayIn,
    request: Request,
    user: dict = Depends(require_super_admin),
) -> dict[str, Any]:
    existing = await holidays_repo.get_holiday(holiday_id)
    if not existing:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Holiday not found")
    name, starts_on, ends_on = _validated(payload)
    updated = await holidays_repo.update_holiday(
        holiday_id, name=name, starts_on=starts_on, ends_on=ends_on
    )
    await holidays_service.after_change()
    await audit_service.log_action(
        action="holiday.update",
        user_id=user.get("id"),
        entity_type="holiday",
        entity_id=holiday_id,
        previous_value=_audit_values(existing),
        new_value=_audit_values(updated),
        request=request,
    )
    return updated or existing


@router.delete("/{holiday_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Delete a holiday")
async def delete_holiday(
    holiday_id: int, request: Request, user: dict = Depends(require_super_admin)
) -> Response:
    existing = await holidays_repo.get_holiday(holiday_id)
    if not existing:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Holiday not found")
    await holidays_repo.delete_holiday(holiday_id)
    await holidays_service.after_change()
    await audit_service.log_action(
        action="holiday.delete",
        user_id=user.get("id"),
        entity_type="holiday",
        entity_id=holiday_id,
        previous_value=_audit_values(existing),
        request=request,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)
