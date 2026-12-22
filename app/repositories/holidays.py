"""Holiday periods: named stretches of days when the provider is closed."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from app.core.database import db


def _coerce_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value[:10])
        except ValueError:
            return None
    return None


def _normalise(row: dict[str, Any]) -> dict[str, Any]:
    record = dict(row)
    record["id"] = int(record["id"])
    record["name"] = str(record.get("name") or "")
    record["starts_on"] = _coerce_date(record.get("starts_on"))
    record["ends_on"] = _coerce_date(record.get("ends_on"))
    return record


async def list_holidays() -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        "SELECT id, name, starts_on, ends_on, created_at, updated_at "
        "FROM holidays ORDER BY starts_on, id",
        (),
    )
    return [_normalise(row) for row in rows or []]


async def get_holiday(holiday_id: int) -> dict[str, Any] | None:
    row = await db.fetch_one(
        "SELECT id, name, starts_on, ends_on, created_at, updated_at FROM holidays WHERE id = %s",
        (int(holiday_id),),
    )
    return _normalise(row) if row else None


async def create_holiday(*, name: str, starts_on: date, ends_on: date) -> dict[str, Any] | None:
    holiday_id = await db.execute_returning_lastrowid(
        "INSERT INTO holidays (name, starts_on, ends_on) VALUES (%s, %s, %s)",
        (name, starts_on, ends_on),
    )
    return await get_holiday(int(holiday_id)) if holiday_id else None


async def update_holiday(
    holiday_id: int, *, name: str, starts_on: date, ends_on: date
) -> dict[str, Any] | None:
    await db.execute_rowcount(
        "UPDATE holidays SET name = %s, starts_on = %s, ends_on = %s WHERE id = %s",
        (name, starts_on, ends_on, int(holiday_id)),
    )
    return await get_holiday(holiday_id)


async def delete_holiday(holiday_id: int) -> bool:
    deleted = await db.execute_rowcount(
        "DELETE FROM holidays WHERE id = %s", (int(holiday_id),)
    )
    return bool(deleted)
