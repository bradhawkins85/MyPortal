"""Run now/next: a queued run skips its scheduled time and jumps the device's queue."""
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from app.features.rmm import routes
from app.repositories import rmm as repo
from app.services import rmm_scripts
from tests.test_rmm_scripts import sqlite_db, anyio_backend, _sync, _enrol  # noqa: F401


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def queue(script, agent, **kwargs):
    return await rmm_scripts.queue_for_agent(
        script=script, agent=agent, entries={}, inputs=[], timeout_seconds=60,
        requested_by_user_id=None, **kwargs,
    )


async def finish(agent, run_id):
    await rmm_scripts.record_result(agent, run_id, {"exit_code": 0})


@pytest.mark.anyio
async def test_run_next_jumps_the_queue_but_waits_for_the_running_script(sqlite_db, monkeypatch):
    await _sync(monkeypatch, {"rmm/Common/a.ps1": "echo 1"})
    script = (await repo.list_scripts())[0]
    _, agent = await _enrol(sqlite_db)
    running = await queue(script, agent)
    second = await queue(script, agent)
    third = await queue(script, agent)
    last = await queue(script, agent)
    assert [job["id"] for job in await rmm_scripts.claim_jobs(agent)] == [running]

    assert await repo.run_next(last)
    assert await repo.run_next(third)
    # The script already running is not interrupted.
    assert await rmm_scripts.claim_jobs(agent) == []
    await finish(agent, running)
    # The most recent "run next" goes first, then earlier ones, then queue order.
    assert [job["id"] for job in await rmm_scripts.claim_jobs(agent)] == [third]
    await finish(agent, third)
    assert [job["id"] for job in await rmm_scripts.claim_jobs(agent)] == [last]
    await finish(agent, last)
    assert [job["id"] for job in await rmm_scripts.claim_jobs(agent)] == [second]


@pytest.mark.anyio
async def test_run_now_drops_the_scheduled_time(sqlite_db, monkeypatch):
    await _sync(monkeypatch, {"rmm/Common/a.ps1": "echo 1"})
    script = (await repo.list_scripts())[0]
    _, agent = await _enrol(sqlite_db)
    later = await queue(script, agent, scheduled_for=_now() + timedelta(hours=3))
    assert (await repo.get_run(later))["scheduled"] is True
    assert await rmm_scripts.claim_jobs(agent) == []

    assert await repo.run_next(later)
    run = await repo.get_run(later)
    assert run["scheduled"] is False and run["scheduled_for"] is None and run["run_next_at"]
    assert [job["id"] for job in await rmm_scripts.claim_jobs(agent)] == [later]
    # Only runs the device has not collected can move.
    assert not await repo.run_next(later)


@pytest.mark.anyio
async def test_queue_state_changes_when_a_run_moves_to_the_front(sqlite_db, monkeypatch):
    await _sync(monkeypatch, {"rmm/Common/a.ps1": "echo 1"})
    script = (await repo.list_scripts())[0]
    _, agent = await _enrol(sqlite_db)
    await queue(script, agent)
    waiting = await queue(script, agent)
    before = (await repo.queue_states())[int(agent["id"])]
    await repo.run_next(waiting)
    assert (await repo.queue_states())[int(agent["id"])] != before


def test_mark_run_next_offers_the_action_only_to_waiting_runs():
    now = "2026-12-09 10:00:00"
    runs = [
        {"id": 5, "agent_id": 1, "status": "queued", "scheduled": False, "queued_at": "2026-12-09 10:05:00"},
        {"id": 4, "agent_id": 1, "status": "queued", "scheduled": True, "queued_at": "2026-12-09 10:04:00"},
        {"id": 3, "agent_id": 1, "status": "queued", "scheduled": False, "queued_at": "2026-12-09 10:03:00",
         "run_anyway": True},
        {"id": 2, "agent_id": 1, "status": "running", "queued_at": now},
        {"id": 1, "agent_id": 1, "status": "completed", "queued_at": now},
        {"id": 9, "agent_id": 2, "status": "queued", "scheduled": False, "queued_at": now},
    ]
    actions = {run["id"]: run["run_next_action"] for run in rmm_scripts.mark_run_next(runs)}
    assert actions == {5: "next", 4: "now", 3: None, 2: None, 1: None, 9: None}

    # Once moved to the front with nothing running, it no longer waits.
    queued = [
        {"id": 7, "agent_id": 1, "status": "queued", "scheduled": False, "queued_at": "2026-12-09 10:07:00",
         "run_next_at": "2026-12-09 10:10:00"},
        {"id": 6, "agent_id": 1, "status": "queued", "scheduled": False, "queued_at": "2026-12-09 10:06:00"},
    ]
    actions = {run["id"]: run["run_next_action"] for run in rmm_scripts.mark_run_next(queued)}
    assert actions == {7: None, 6: "next"}


@pytest.mark.anyio
async def test_run_next_api_moves_the_run_wakes_the_agent_and_audits(monkeypatch):
    monkeypatch.setattr(routes, "_context", AsyncMock(return_value=({"id": 9}, {}, 1, True)))
    run = {"id": 42, "company_id": 1, "agent_id": 3, "status": "queued", "scheduled_for": None}
    monkeypatch.setattr(repo, "get_run", AsyncMock(return_value=run))
    move = AsyncMock(return_value=True)
    monkeypatch.setattr(repo, "run_next", move)
    woken = []
    monkeypatch.setattr(rmm_scripts, "notify_agent", woken.append)
    audit = AsyncMock()
    monkeypatch.setattr(routes.audit_service, "record", audit)

    result = await routes.run_next_api(42, None, asset_id=10)
    assert result["run"]["id"] == 42
    move.assert_awaited_once_with(42)
    assert woken == [3]
    assert audit.await_args.kwargs["action"] == "rmm.script.run_next"

    move.return_value = False
    response = await routes.run_next_api(42, None, asset_id=10)
    assert response.status_code == 409


@pytest.mark.anyio
async def test_run_next_api_refuses_other_companies_runs(monkeypatch):
    monkeypatch.setattr(routes, "_context", AsyncMock(return_value=({"id": 9}, {}, 1, True)))
    monkeypatch.setattr(repo, "get_run", AsyncMock(return_value={"id": 42, "company_id": 2}))
    move = AsyncMock()
    monkeypatch.setattr(repo, "run_next", move)
    with pytest.raises(routes.HTTPException) as exc:
        await routes.run_next_api(42, None, asset_id=10)
    assert exc.value.status_code == 404
    move.assert_not_awaited()
