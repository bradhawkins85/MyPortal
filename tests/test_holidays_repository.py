from __future__ import annotations

from datetime import date, datetime
from unittest.mock import AsyncMock

import pytest

from app.repositories import holidays as repo


@pytest.mark.anyio("asyncio")
async def test_create_holiday_binds_params(monkeypatch):
    execute = AsyncMock(return_value=7)
    monkeypatch.setattr(repo.db, "execute_returning_lastrowid", execute)
    monkeypatch.setattr(
        repo,
        "get_holiday",
        AsyncMock(return_value={"id": 7, "name": "Christmas 2026"}),
    )

    created = await repo.create_holiday(
        name="Christmas 2026", starts_on=date(2026, 12, 18), ends_on=date(2027, 1, 11)
    )

    sql, params = execute.await_args.args
    assert "%s" in sql and "Christmas" not in sql
    assert params == ("Christmas 2026", date(2026, 12, 18), date(2027, 1, 11))
    assert created["id"] == 7


@pytest.mark.anyio("asyncio")
async def test_list_holidays_coerces_dates(monkeypatch):
    monkeypatch.setattr(
        repo.db,
        "fetch_all",
        AsyncMock(
            return_value=[
                {
                    "id": "3",
                    "name": "Christmas 2026",
                    "starts_on": datetime(2026, 12, 18),
                    "ends_on": "2027-01-11",
                }
            ]
        ),
    )

    records = await repo.list_holidays()

    assert records == [
        {"id": 3, "name": "Christmas 2026", "starts_on": date(2026, 12, 18), "ends_on": date(2027, 1, 11)}
    ]


@pytest.mark.anyio("asyncio")
async def test_update_and_delete_bind_id(monkeypatch):
    rowcount = AsyncMock(return_value=1)
    monkeypatch.setattr(repo.db, "execute_rowcount", rowcount)
    monkeypatch.setattr(repo, "get_holiday", AsyncMock(return_value={"id": 4}))

    await repo.update_holiday(4, name="Staff Day", starts_on=date(2027, 3, 1), ends_on=date(2027, 3, 1))
    sql, params = rowcount.await_args.args
    assert params == ("Staff Day", date(2027, 3, 1), date(2027, 3, 1), 4)

    assert await repo.delete_holiday(4) is True
    sql, params = rowcount.await_args.args
    assert sql == "DELETE FROM holidays WHERE id = %s"
    assert params == (4,)
