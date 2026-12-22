"""Automations run when due, once, in order, and survive restarts and errors."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from starlette.datastructures import FormData

from app.api.routes import automations as routes
from app.features.automations import handlers
from app.repositories import business_hours as business_hours_repo
from app.schemas.automations import AutomationCreate, AutomationRunResponse, AutomationUpdate
from app.services import automations as service
from tests.staff_workflow_database import create_schema, use_sqlite

pytestmark = pytest.mark.anyio

NOW = datetime.now(timezone.utc)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class World:
    """An in-memory automations table, and a record of what each run did."""

    def __init__(self) -> None:
        self.rows: dict[int, dict] = {}
        self.ran: list[int] = []
        self.runs: list[dict] = []
        self.deferred: list[dict] = []
        self.finished_deferred: list[tuple[int, str]] = []
        self.hold: dict[int, asyncio.Event] = {}
        self.fail: set[int] = set()

    def add(self, automation_id: int, **fields) -> dict:
        row = {
            "id": automation_id,
            "name": f"Automation {automation_id}",
            "status": "active",
            "kind": "scheduled",
            "cadence": "daily",
            "action_module": f"module-{automation_id}",
            "action_payload": {},
            "next_run_at": NOW - timedelta(minutes=5),
            "last_run_at": None,
            **fields,
        }
        self.rows[automation_id] = row
        return row


@pytest.fixture
def world(monkeypatch) -> World:
    state = World()
    repo = service.automation_repo

    async def get_automation(automation_id):
        row = state.rows.get(automation_id)
        return dict(row) if row else None

    async def list_due(limit=20):
        return [
            dict(row)
            for row in state.rows.values()
            if row["status"] == "active" and row["next_run_at"] and row["next_run_at"] <= NOW
        ]

    async def set_next_run(automation_id, next_run_at):
        state.rows[automation_id]["next_run_at"] = next_run_at

    async def mark_started(automation_id):
        state.rows[automation_id]["last_run_at"] = datetime.now(timezone.utc)

    async def record_run(**run):
        state.runs.append(run)

    async def trigger_module(slug, payload, background=False):
        automation_id = int(slug.rsplit("-", 1)[1])
        if automation_id in state.hold:
            await state.hold[automation_id].wait()
        if automation_id in state.fail:
            raise RuntimeError("module broke")
        state.ran.append(automation_id)
        return {"status": "succeeded"}

    async def create_deferred_run(**run):
        state.deferred.append(run)

    async def finish_deferred_run(run_id, *, status, error_message=None):
        state.finished_deferred.append((run_id, status))

    monkeypatch.setattr(repo, "get_automation", get_automation)
    monkeypatch.setattr(repo, "list_due_automations", list_due)
    monkeypatch.setattr(repo, "set_next_run", set_next_run)
    monkeypatch.setattr(repo, "mark_started", mark_started)
    monkeypatch.setattr(repo, "record_run", record_run)
    monkeypatch.setattr(repo, "set_last_error", AsyncMock())
    monkeypatch.setattr(repo, "record_event_checks", AsyncMock())
    monkeypatch.setattr(
        repo,
        "list_automations",
        AsyncMock(side_effect=lambda **_: [dict(row) for row in state.rows.values()]),
    )
    monkeypatch.setattr(
        repo,
        "list_event_automations",
        AsyncMock(
            side_effect=lambda key: [
                dict(row) for row in state.rows.values() if row.get("trigger_event") == key
            ]
        ),
    )
    monkeypatch.setattr(service, "_record_action_history", AsyncMock())
    monkeypatch.setattr(service.module_dispatch, "trigger_module", trigger_module)
    monkeypatch.setattr(service.db, "is_connected", lambda: True)
    monkeypatch.setattr(service.business_hours_repo, "create_deferred_run", create_deferred_run)
    monkeypatch.setattr(service.business_hours_repo, "finish_deferred_run", finish_deferred_run)
    monkeypatch.setattr(
        service.business_hours_repo, "list_due_deferred_runs", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(
        service.business_hours_repo, "list_stale_deferred_runs", AsyncMock(return_value=[])
    )
    monkeypatch.setattr("app.services.slas.emit_due_events", AsyncMock())
    for name in ("_RUNS_IN_PROGRESS", "_EVENT_BATCHES", "_DEFERRED_RUNS_IN_PROGRESS"):
        monkeypatch.setattr(service, name, set())
    monkeypatch.setattr(service, "_BACKGROUND_TASKS", set())
    monkeypatch.setattr(service, "_stopping", False)
    return state


async def _background_work_done() -> None:
    while service._BACKGROUND_TASKS:
        await asyncio.wait_for(asyncio.gather(*service._BACKGROUND_TASKS), 5)
        await asyncio.sleep(0)


# --- one-time automations ----------------------------------------------------


async def test_one_time_automation_runs_once(world):
    due = NOW - timedelta(minutes=5)
    world.add(1, cadence=None, run_once=True, scheduled_time=due, next_run_at=due)

    await service.process_due_automations()
    await service.process_due_automations()

    assert world.ran == [1]
    assert world.rows[1]["next_run_at"] is None


async def test_one_time_automation_can_be_moved_to_a_new_time():
    later = NOW + timedelta(days=2)
    automation = {
        "kind": "scheduled",
        "run_once": True,
        "scheduled_time": later,
        "last_run_at": NOW - timedelta(days=1),
    }
    assert service.calculate_next_run(automation) == later


# --- restarts and schedules --------------------------------------------------


async def test_startup_keeps_overdue_and_planned_runs(world):
    overdue = NOW - timedelta(hours=3)
    planned = NOW + timedelta(hours=2)
    world.add(1, next_run_at=overdue)
    world.add(2, cadence="weekly", next_run_at=planned)
    world.add(3, next_run_at=None)
    world.add(4, kind="event", next_run_at=planned)

    await service.refresh_all_schedules()

    assert world.rows[1]["next_run_at"] == overdue
    assert world.rows[2]["next_run_at"] == planned
    assert world.rows[3]["next_run_at"] > NOW
    assert world.rows[4]["next_run_at"] is None


async def test_renaming_an_automation_keeps_its_next_run(world):
    planned = NOW + timedelta(hours=2)
    before = dict(world.add(1, next_run_at=planned))
    world.rows[1]["name"] = "Renamed"

    await service.refresh_schedule(1, previous=before)
    assert world.rows[1]["next_run_at"] == planned

    world.rows[1]["cadence"] = "hourly"
    await service.refresh_schedule(1, previous=before)
    assert world.rows[1]["next_run_at"] < planned


async def test_reactivated_automation_gets_a_new_time(world):
    before = {**world.add(1), "status": "inactive"}

    await service.refresh_schedule(1, previous=before)

    assert world.rows[1]["next_run_at"] > NOW


# --- isolation ---------------------------------------------------------------


async def test_sla_error_does_not_stop_automations(world, monkeypatch):
    world.add(1)
    monkeypatch.setattr(
        "app.services.slas.emit_due_events", AsyncMock(side_effect=RuntimeError("bad SLA"))
    )
    await service.process_due_automations()
    assert world.ran == [1]


async def test_one_failing_automation_does_not_stop_the_next(world, monkeypatch):
    world.add(1)
    world.add(2)
    original = service.automation_repo.mark_started

    async def mark_started(automation_id):
        if automation_id == 1:
            raise RuntimeError("database hiccup")
        await original(automation_id)

    monkeypatch.setattr(service.automation_repo, "mark_started", mark_started)
    await service.process_due_automations()
    assert world.ran == [2]


# --- run now -----------------------------------------------------------------


async def test_run_now_deals_with_a_run_already_listed_as_due(world):
    listed = dict(world.add(1))

    await service.execute_now(1)
    result = await service._execute_automation(listed, due=True)

    assert world.ran == [1]
    assert result["reason"] == "No longer due"


async def test_run_now_leaves_the_planned_run_alone(world):
    planned = NOW + timedelta(hours=2)
    world.add(1, next_run_at=planned)
    world.add(2, cadence=None, run_once=True, scheduled_time=planned, next_run_at=planned)

    for automation_id in (1, 2):
        result = await service.execute_now(automation_id)
        assert result["next_run_at"] == planned
        assert world.rows[automation_id]["next_run_at"] == planned


async def test_run_now_while_running_is_refused_by_the_api(monkeypatch):
    monkeypatch.setattr(
        service,
        "execute_now",
        AsyncMock(return_value={"status": "skipped", "reason": service.ALREADY_RUNNING_REASON}),
    )
    with pytest.raises(HTTPException) as refused:
        await routes.execute_automation_now(1, current_user={"id": 1})
    assert refused.value.status_code == 409


def test_runs_with_several_steps_can_be_listed():
    run = AutomationRunResponse(
        id=1,
        automation_id=1,
        status="succeeded",
        started_at=NOW,
        finished_at=NOW,
        duration_ms=1,
        result_payload=[{"module": "smtp", "status": "succeeded"}],
        error_message=None,
    )
    assert run.result_payload[0]["module"] == "smtp"


# --- events ------------------------------------------------------------------


async def test_event_automations_run_one_after_another_in_order(world):
    for automation_id in (1, 2, 3):
        world.add(automation_id, kind="event", trigger_event="tickets.created", next_run_at=None)
    world.hold[1] = asyncio.Event()
    world.fail.add(2)

    result = await service.handle_event("tickets.created", {"ticket": {"id": 9}})
    await asyncio.sleep(0.05)
    assert [item["status"] for item in result] == ["queued"] * 3
    assert world.ran == []  # the later ones wait for the first

    world.hold[1].set()
    await _background_work_done()
    assert world.ran == [1, 3]


async def test_stopping_waits_for_a_running_automation(world):
    world.add(1, kind="event", trigger_event="tickets.created", next_run_at=None)
    world.hold[1] = asyncio.Event()
    await service.handle_event("tickets.created", {"ticket": {"id": 9}})
    asyncio.get_running_loop().call_later(0.05, world.hold[1].set)

    await service.stop_running_automations(grace_seconds=5)

    assert world.ran == [1]
    assert [run["status"] for run in world.runs] == ["succeeded"]
    assert world.deferred == []


async def test_stopping_saves_event_automations_that_had_not_started(world):
    for automation_id in (1, 2):
        world.add(automation_id, kind="event", trigger_event="tickets.created", next_run_at=None)
    world.hold[1] = asyncio.Event()  # never set: too slow to finish
    context = {"ticket": {"id": 9, "company_id": 7}}
    await service.handle_event("tickets.created", context)
    await asyncio.sleep(0.05)

    await service.stop_running_automations(grace_seconds=0.05)

    assert world.ran == []
    assert [(run["automation_id"], run["status"]) for run in world.runs] == [(1, "failed")]
    assert "restarted" in world.runs[0]["error_message"]
    [saved] = world.deferred
    assert saved["automation_id"] == 2
    assert (saved["company_id"], saved["ticket_id"], saved["context"]) == (7, 9, context)


async def test_stopping_a_scheduled_run_records_it_and_plans_the_next(world):
    world.add(1)
    world.add(2)
    world.hold[1] = asyncio.Event()
    job = asyncio.create_task(service.process_due_automations())
    await asyncio.sleep(0.05)

    await service.stop_running_automations(grace_seconds=0.05)
    await asyncio.gather(job, return_exceptions=True)

    assert [(run["automation_id"], run["status"]) for run in world.runs] == [(1, "failed")]
    assert world.rows[1]["next_run_at"] > NOW
    assert world.rows[2]["next_run_at"] < NOW  # still due after the restart


# --- paused runs -------------------------------------------------------------


async def test_interrupted_paused_run_is_closed_and_not_repeated(world, monkeypatch):
    world.add(1, kind="event", next_run_at=None)
    stale = {"id": 5, "automation_id": 1, "context": {"ticket": {"id": 9}}, "heartbeat_at": NOW}
    monkeypatch.setattr(
        service.business_hours_repo, "list_stale_deferred_runs", AsyncMock(return_value=[stale])
    )
    await service.process_deferred_runs()

    assert world.finished_deferred == [(5, "failed")]
    assert world.ran == []
    assert [run["status"] for run in world.runs] == ["failed"]


async def test_stopping_closes_a_paused_run_only_when_it_was_cut_off(world, monkeypatch):
    world.add(1, kind="event", next_run_at=None)
    monkeypatch.setattr(
        service.business_hours_repo,
        "list_due_deferred_runs",
        AsyncMock(return_value=[{"id": 5, "automation_id": 1, "context": {"ticket": {"id": 9}}}]),
    )
    monkeypatch.setattr(
        service.business_hours_repo, "claim_deferred_run", AsyncMock(return_value=True)
    )
    for finishes, expected in ((True, "completed"), (False, "failed")):
        service.accept_automation_runs()
        world.finished_deferred.clear()
        world.hold[1] = asyncio.Event()
        job = asyncio.create_task(service.process_deferred_runs())
        await asyncio.sleep(0.05)
        if finishes:
            asyncio.get_running_loop().call_later(0.05, world.hold[1].set)
        await service.stop_running_automations(grace_seconds=2 if finishes else 0.05)
        await asyncio.gather(job, return_exceptions=True)
        assert world.finished_deferred == [(5, expected)]


@pytest.fixture
async def database(monkeypatch, tmp_path):
    use_sqlite(monkeypatch, tmp_path / "automations.db")
    await service.db.connect()
    try:
        await create_schema()
        yield service.db
    finally:
        await service.db.disconnect()


async def test_stale_paused_runs_are_found_by_their_heartbeat(database):
    for automation_id in (1, 2):
        await business_hours_repo.create_deferred_run(
            automation_id=automation_id,
            event_name="tickets.created",
            company_id=None,
            ticket_id=9,
            context={"ticket": {"id": 9}},
            run_after=NOW - timedelta(hours=1),
        )
    first, second = await business_hours_repo.list_due_deferred_runs(NOW)
    assert await business_hours_repo.claim_deferred_run(first["id"])
    assert not await business_hours_repo.claim_deferred_run(first["id"])

    assert await business_hours_repo.list_stale_deferred_runs(NOW - timedelta(minutes=10)) == []
    [stale] = await business_hours_repo.list_stale_deferred_runs(NOW + timedelta(minutes=10))
    assert stale["id"] == first["id"]
    assert stale["context"] == {"ticket": {"id": 9}}

    # Claimed before heartbeats existed: only stale a day after it was due.
    await database.execute(
        "UPDATE automation_deferred_runs SET status = 'processing' WHERE id = ?", (second["id"],)
    )
    assert await business_hours_repo.list_stale_deferred_runs(NOW - timedelta(minutes=10)) == []
    found = await business_hours_repo.list_stale_deferred_runs(NOW + timedelta(days=1))
    assert [run["id"] for run in found] == [first["id"], second["id"]]


# --- saving a schedule -------------------------------------------------------


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"cron_expression": "every day"}, "not valid"),
        ({"cron_expression": "99 0 * * *"}, "not valid"),
        ({"cron_expression": "0 0 30 2 *"}, "never comes due"),
        ({"cron_expression": "0 0 1 1 * 2020"}, "never comes due"),
        ({"cadence": "fortnightly"}, "Choose hourly"),
        ({}, "Choose how often"),
        ({"run_once": True}, "date and time"),
    ],
)
async def test_schedules_that_never_run_are_refused(fields, message):
    with pytest.raises(ValueError, match=message):
        service.validate_schedule({"kind": "scheduled", "status": "active", **fields})
    payload = AutomationCreate(name="Test", kind="scheduled", status="active", **fields)
    with pytest.raises(HTTPException) as refused:
        await routes.create_automation(payload, request=None, current_user={"id": 1})
    assert refused.value.status_code == 422


@pytest.mark.parametrize(
    "automation",
    [
        {"kind": "event", "status": "active"},
        {"kind": "scheduled", "status": "inactive"},
        {"kind": "scheduled", "status": "active", "cadence": "daily"},
        {"kind": "scheduled", "status": "active", "cron_expression": "0 9 L * *"},
        {"kind": "scheduled", "status": "active", "run_once": True, "scheduled_time": NOW},
    ],
)
def test_schedules_that_run_are_accepted(automation):
    service.validate_schedule(automation)


async def test_api_update_checks_the_whole_schedule(world):
    world.add(1)
    with pytest.raises(HTTPException) as refused:
        await routes.update_automation(
            1, AutomationUpdate(cadence=None), request=None, current_user={"id": 1}
        )
    assert refused.value.status_code == 422


def _form(**fields) -> FormData:
    return FormData({"name": "Test", "kind": "scheduled", "status": "active", **fields})


def test_form_refuses_an_invalid_cron_expression():
    data, state, error, code = handlers._parse_automation_form_submission(
        _form(cronExpression="0 25 * * *"), kind="scheduled"
    )
    assert data is None and code == 400
    assert "0 25 * * *" in error
    assert state["cronExpression"] == "0 25 * * *"


def test_one_time_form_uses_the_portal_time_zone(monkeypatch):
    monkeypatch.setattr(
        "app.services.business_hours.default_timezone_name", lambda: "Australia/Brisbane"
    )
    data, _, error, _ = handlers._parse_automation_form_submission(
        _form(cadence="once", scheduledTime="2030-01-02T09:00"), kind="scheduled"
    )
    assert error is None
    assert data["run_once"] is True
    assert data["scheduled_time"] == datetime(2030, 1, 1, 23, tzinfo=timezone.utc)
    assert handlers._automation_to_form_values(data)["scheduledTime"] == "2030-01-02T09:00"
