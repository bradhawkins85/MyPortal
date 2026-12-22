"""Scheduled jobs that start late still run, and stopping puts work down safely."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services import scheduler as scheduler_module
from app.services.scheduler import SchedulerService

pytestmark = pytest.mark.anyio

TASK = {"id": 7, "cron": "0 2 * * *", "command": "sync_staff", "company_id": 1}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
async def service(monkeypatch):
    monkeypatch.setattr(
        scheduler_module.scheduled_tasks_repo, "list_active_tasks", AsyncMock(return_value=[TASK])
    )
    monkeypatch.setattr(scheduler_module.module_repo, "list_modules", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        scheduler_module.module_capabilities, "modules_for_command", lambda _command: ()
    )
    monkeypatch.setattr(SchedulerService, "_ensure_monitoring_jobs", AsyncMock())
    service = SchedulerService()
    service._started = True
    service._scheduler.start(paused=True)
    yield service
    service._scheduler.shutdown(wait=False)


async def test_a_late_daily_task_still_runs(service, monkeypatch):
    ran = asyncio.Event()

    async def run_task(_task):
        ran.set()

    monkeypatch.setattr(service, "_run_task", run_task)
    monkeypatch.setattr(scheduler_module, "_slot_gated", lambda func: func)
    await service.refresh()
    job = service._scheduler.get_job("scheduled-task-7")
    job.modify(next_run_time=datetime.now(timezone.utc) - timedelta(minutes=2))

    service._scheduler.resume()
    await asyncio.wait_for(ran.wait(), 5)


async def test_tasks_stay_scheduled_while_the_list_is_loading(service, monkeypatch):
    await service.refresh()

    async def slow_list():
        assert service._scheduler.get_job("scheduled-task-7") is not None
        return [TASK]

    monkeypatch.setattr(scheduler_module.scheduled_tasks_repo, "list_active_tasks", slow_list)
    await service.refresh()
    assert service._scheduler.get_job("scheduled-task-7") is not None


async def test_stop_puts_automations_and_workflows_down(monkeypatch):
    calls: list[str] = []
    service = SchedulerService()
    service._started = True
    service._scheduler = MagicMock()
    service._scheduler.pause.side_effect = lambda: calls.append("pause")
    service._scheduler.shutdown.side_effect = lambda **_: calls.append("shutdown")

    def _note(name):
        async def _run(*_args, **_kwargs):
            calls.append(name)

        return _run

    monkeypatch.setattr(
        scheduler_module.automations_service, "stop_running_automations", _note("automations")
    )
    monkeypatch.setattr(
        scheduler_module.staff_onboarding_workflows_service, "stop_active_runs", _note("workflows")
    )
    await service.stop()
    assert calls == ["pause", "automations", "shutdown", "workflows"]


@pytest.mark.parametrize(
    ("job", "function"),
    [
        ("_run_staff_workflow_recovery_runner", "recover_interrupted_executions"),
        ("_run_staff_workflow_escalation_runner", "escalate_overdue_workflows"),
    ],
)
async def test_staff_workflow_jobs_run_on_one_worker_only(monkeypatch, job, function):
    run = AsyncMock(return_value={})
    monkeypatch.setattr(scheduler_module.staff_onboarding_workflows_service, function, run)
    lock = MagicMock()
    monkeypatch.setattr(scheduler_module.db, "acquire_lock", lock)
    service = SchedulerService()

    lock.return_value.__aenter__ = AsyncMock(return_value=False)
    lock.return_value.__aexit__ = AsyncMock(return_value=None)
    await getattr(service, job)()
    run.assert_not_awaited()

    lock.return_value.__aenter__ = AsyncMock(return_value=True)
    await getattr(service, job)()
    run.assert_awaited_once_with()
