"""The scheduled Tactical RMM company push and pull."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest

from app.services.scheduler import SchedulerService


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("command", "function"),
    [
        ("push_tactical_companies", "push_companies_to_tacticalrmm"),
        ("pull_tactical_companies", "pull_companies_from_tacticalrmm"),
    ],
)
async def test_the_task_runs_and_records_its_result(command, function):
    with (
        patch("app.services.scheduler.db.acquire_lock") as lock,
        patch("app.services.scheduler.scheduled_tasks_repo.has_run_since", AsyncMock(return_value=False)),
        patch("app.services.scheduler.module_repo.get_module", AsyncMock(return_value={"enabled": True})),
        patch(f"app.services.modules.{function}", AsyncMock(return_value={"companies": 3})) as run,
        patch("app.services.scheduler.scheduled_tasks_repo.record_task_run", AsyncMock()) as record,
    ):
        lock.return_value.__aenter__.return_value = True
        await SchedulerService()._run_task({"id": 5, "command": command, "company_id": None, "cron": "0 2 * * *"})

    run.assert_awaited_once()
    result = record.await_args.kwargs
    assert result["status"] == "succeeded"
    assert json.loads(result["details"]) == {"companies": 3}
