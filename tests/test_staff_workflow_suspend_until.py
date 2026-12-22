from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.features.staff import handlers as staff_handlers
from app.services import staff_onboarding_workflows as workflows
from tests.staff_workflow_stubs import stub_workflow_run

NOW = datetime(2026, 12, 14, 9, 0, 0)


@pytest.fixture(autouse=True)
def _workflow_run(monkeypatch):
    stub_workflow_run(monkeypatch)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _suspend(**overrides):
    step = {
        "type": "suspend_until",
        "name": "Wait for cloud sync",
        "_workflow_step_name": "Wait for cloud sync",
        "resume_mode": "duration",
        "duration_value": 2,
        "duration_unit": "hours",
    }
    step.update(overrides)
    return step


@pytest.fixture
def mocks(monkeypatch):
    monkeypatch.setattr(workflows, "_utc_now_naive", lambda: NOW)
    monkeypatch.setattr(
        workflows.staff_custom_fields_repo,
        "get_all_staff_field_values",
        AsyncMock(return_value={}),
    )
    monkeypatch.setattr(
        workflows.company_repo,
        "get_company_by_id",
        AsyncMock(return_value={"id": 9, "name": "Test Company"}),
    )
    repo = workflows.workflow_repo
    monkeypatch.setattr(
        repo, "list_step_logs_for_execution_ids", AsyncMock(return_value={88: []})
    )
    monkeypatch.setattr(
        repo,
        "list_external_checkpoints_for_execution_ids",
        AsyncMock(return_value={88: []}),
    )
    found = {
        "append_log": AsyncMock(),
        "update_state": AsyncMock(),
        "execution": AsyncMock(return_value={"id": 88, "requested_timezone": None}),
        "get": AsyncMock(return_value=None),
        "create": AsyncMock(return_value={"id": 4}),
        "finish": AsyncMock(),
    }
    monkeypatch.setattr(repo, "append_step_log", found["append_log"])
    monkeypatch.setattr(repo, "update_execution_state", found["update_state"])
    monkeypatch.setattr(repo, "get_execution_by_id", found["execution"])
    monkeypatch.setattr(repo, "get_workflow_suspension", found["get"])
    monkeypatch.setattr(repo, "create_workflow_suspension", found["create"])
    monkeypatch.setattr(repo, "finish_workflow_suspension", found["finish"])
    return found


def _use_steps(monkeypatch, steps):
    monkeypatch.setattr(workflows, "_normalise_workflow_steps", lambda *_a, **_k: steps)


async def _execute(*, staff=None, direction=workflows.DIRECTION_OFFBOARDING):
    return await workflows._execute_policy_steps(
        execution_id=88,
        company_id=9,
        staff=staff or {"id": 1001, "email": "leaver@example.com"},
        direction=direction,
        policy_config={"workflow_key": "leaver"},
        max_retries=0,
        waiting_external_state=workflows.STATE_OFFBOARDING_WAITING_EXTERNAL,
    )


@pytest.mark.anyio
async def test_duration_suspends_the_workflow_and_records_when_to_resume(
    monkeypatch, mocks
):
    _use_steps(monkeypatch, [_suspend(), {"type": "send_custom_email", "name": "Later"}])

    result = await _execute()

    assert result["paused"] is True
    assert result["pause_reason"] == "suspended"
    assert result["current_step"] == "0:Wait for cloud sync"
    assert result["resume_at"] == "2026-12-14T11:00:00Z"
    assert mocks["create"].await_args.kwargs["resume_at"] == NOW + timedelta(hours=2)
    state = mocks["update_state"].await_args.kwargs
    assert state["state"] == workflows.STATE_OFFBOARDING_WAITING_EXTERNAL
    assert state["last_error"] == "Suspended until 14 Dec 2026 11:00 UTC"
    log = mocks["append_log"].await_args.kwargs
    assert log["status"] == "paused"
    assert log["request_payload"]["resume_at"] == "2026-12-14T11:00:00Z"


@pytest.mark.anyio
async def test_scheduled_date_uses_the_offboarding_date_in_the_request_timezone(
    monkeypatch, mocks
):
    mocks["execution"].return_value = {
        "id": 88,
        "requested_timezone": "Australia/Melbourne",
    }
    _use_steps(monkeypatch, [_suspend(resume_mode="scheduled_date")])

    result = await _execute(
        staff={
            "id": 1001,
            "date_offboarded": "2026-12-20T17:00:00",
            "offboarding_action_immediately": 1,
        }
    )

    assert result["paused"] is True
    # 17:00 in Melbourne (UTC+11 in December) is 06:00 UTC.
    assert mocks["create"].await_args.kwargs["resume_at"] == datetime(2026, 12, 20, 6, 0)
    assert mocks["update_state"].await_args.kwargs["last_error"] == (
        "Suspended until 20 Dec 2026 17:00 (Australia/Melbourne)"
    )


@pytest.mark.anyio
async def test_scheduled_date_already_passed_continues_straight_away(monkeypatch, mocks):
    _use_steps(monkeypatch, [_suspend(resume_mode="scheduled_date")])

    result = await _execute(staff={"id": 1001, "date_offboarded": "2026-12-01T09:00:00"})

    assert result == {"paused": False}
    mocks["create"].assert_not_awaited()
    first = mocks["append_log"].await_args_list[0].kwargs
    assert first["status"] == "success"
    assert first["response_payload"]["suspended_until"] == "2026-12-01T09:00:00Z"


@pytest.mark.anyio
async def test_scheduled_date_without_a_date_fails_the_step(monkeypatch, mocks):
    _use_steps(monkeypatch, [_suspend(resume_mode="scheduled_date")])

    with pytest.raises(workflows.WorkflowStepError, match="has none"):
        await _execute(staff={"id": 1001})


@pytest.mark.anyio
async def test_specific_datetime_accepts_a_workflow_variable(monkeypatch, mocks):
    _use_steps(
        monkeypatch,
        [_suspend(resume_mode="datetime", resume_at="${vars.offboarding.termination_at}")],
    )

    await _execute(staff={"id": 1001, "date_offboarded": "2026-12-18T08:30:00"})

    assert mocks["create"].await_args.kwargs["resume_at"] == datetime(2026, 12, 18, 8, 30)


@pytest.mark.anyio
async def test_still_suspended_step_pauses_again_without_a_new_record(monkeypatch, mocks):
    mocks["get"].return_value = {
        "id": 4,
        "status": "waiting",
        "resume_at": NOW + timedelta(minutes=5),
    }
    _use_steps(monkeypatch, [_suspend()])

    result = await _execute()

    assert result["paused"] is True
    mocks["create"].assert_not_awaited()
    mocks["finish"].assert_not_awaited()
    mocks["append_log"].assert_not_awaited()


@pytest.mark.anyio
async def test_due_suspension_resumes_and_runs_the_next_steps(monkeypatch, mocks):
    mocks["get"].return_value = {
        "id": 4,
        "status": "waiting",
        "resume_at": NOW - timedelta(minutes=1),
    }
    _use_steps(
        monkeypatch,
        [
            _suspend(),
            {
                "type": "build_variable",
                "name": "After",
                "output_var": "after",
                "value": "${vars.suspended_until}",
            },
        ],
    )

    result = await _execute()

    assert result == {"paused": False}
    mocks["finish"].assert_awaited_once_with(4)
    success = [
        call.kwargs
        for call in mocks["append_log"].await_args_list
        if call.kwargs["status"] == "success"
    ]
    assert success[0]["step_name"] == "Wait for cloud sync"
    assert success[0]["response_payload"] == {
        "suspended_until": "2026-12-14T08:59:00Z",
        "resumed_at": "2026-12-14T09:00:00Z",
    }
    assert any(entry["step_name"] == "After" for entry in success)


def test_bad_duration_is_rejected():
    with pytest.raises(workflows.WorkflowStepError):
        workflows._resolve_suspend_until(
            {"resume_mode": "duration", "duration_value": "0"},
            staff={},
            direction="offboarding",
            requested_timezone=None,
            local_timezone=None,
            now=NOW,
        )
    with pytest.raises(workflows.WorkflowStepError):
        workflows._resolve_suspend_until(
            {"resume_mode": "datetime", "resume_at": "next week"},
            staff={},
            direction="offboarding",
            requested_timezone=None,
            local_timezone=None,
            now=NOW,
        )


def test_onboarding_scheduled_date_uses_the_start_date():
    resume_at = workflows._resolve_suspend_until(
        {"resume_mode": "scheduled_date"},
        staff={"date_onboarded": "2027-01-04"},
        direction="onboarding",
        requested_timezone=None,
        local_timezone=None,
        now=NOW,
    )

    assert resume_at == datetime(2027, 1, 4, 0, 0)


# --------------------------------------------------------------------------- #
# Scheduler runner and manual resume
# --------------------------------------------------------------------------- #


@pytest.mark.anyio
async def test_runner_resumes_only_workflows_still_suspended_on_the_step(monkeypatch):
    monkeypatch.setattr(
        workflows.workflow_repo,
        "list_due_workflow_suspensions",
        AsyncMock(
            return_value=[
                {"execution_id": 88, "company_id": 9, "staff_id": 1001,
                 "step_name": "Wait for cloud sync",
                 "execution_current_step": "0:Wait for cloud sync"},
                {"execution_id": 89, "company_id": 9, "staff_id": 1002,
                 "step_name": "Wait for cloud sync",
                 "execution_current_step": "3:AD sync done"},
            ]
        ),
    )
    resume = AsyncMock(return_value={"state": workflows.STATE_OFFBOARDING_COMPLETED})
    monkeypatch.setattr(
        workflows, "resume_staff_onboarding_workflow_after_external_confirmation", resume
    )

    result = await workflows.process_due_suspended_steps()

    assert result == {"resumed": 1, "skipped": 0}
    assert resume.await_args.kwargs["execution_id"] == 88


@pytest.mark.anyio
async def test_manual_resume_ends_the_suspension(monkeypatch):
    repo = workflows.workflow_repo
    monkeypatch.setattr(
        repo,
        "get_execution_by_id",
        AsyncMock(
            return_value={
                "id": 88,
                "company_id": 9,
                "staff_id": 1001,
                "state": workflows.STATE_OFFBOARDING_WAITING_EXTERNAL,
                "current_step": "0:Wait for cloud sync",
            }
        ),
    )
    monkeypatch.setattr(repo, "list_step_logs_for_execution_ids", AsyncMock(return_value={}))
    monkeypatch.setattr(repo, "append_step_log", AsyncMock())
    monkeypatch.setattr(repo, "cancel_waiting_script_step_runs", AsyncMock())
    cancel = AsyncMock()
    monkeypatch.setattr(repo, "cancel_waiting_workflow_suspensions", cancel)
    monkeypatch.setattr(
        workflows,
        "resume_staff_onboarding_workflow_after_external_confirmation",
        AsyncMock(return_value={"state": workflows.STATE_OFFBOARDING_COMPLETED}),
    )

    await workflows.resume_paused_workflow_execution(execution_id=88, initiated_by_user_id=1)

    cancel.assert_awaited_once_with(88)


# --------------------------------------------------------------------------- #
# Designer and migration
# --------------------------------------------------------------------------- #


def test_catalogs_offer_suspend_until_in_the_pauses_category():
    for catalog in (
        staff_handlers._ONBOARDING_STEP_CATALOG,
        staff_handlers._OFFBOARDING_STEP_CATALOG,
    ):
        entry = {step["type"]: step for step in staff_handlers._designer_step_catalog(catalog)}[
            "suspend_until"
        ]
        assert entry["name"] == "Suspend Until"
        assert entry["category"] == "flow"
    fields = {
        field["name"]: field
        for field in staff_handlers._designer_step_form_schema()["suspend_until"]["fields"]
    }
    assert [option["value"] for option in fields["resume_mode"]["options"]] == [
        "duration",
        "scheduled_date",
        "datetime",
    ]
    assert set(fields) == {"resume_mode", "duration_value", "duration_unit", "resume_at"}


def test_migration_creates_the_suspension_table():
    sql = (
        Path(__file__).resolve().parents[1]
        / "migrations"
        / "651_staff_workflow_suspensions.sql"
    ).read_text()

    assert sql.startswith("-- phase: expand")
    assert "CREATE TABLE IF NOT EXISTS staff_workflow_suspensions" in sql
    assert "uq_staff_workflow_suspensions_step" in sql


@pytest.mark.anyio
async def test_suspended_offboarding_is_not_escalated_as_stale(monkeypatch):
    stale_iso = (datetime.utcnow() - timedelta(hours=80)).isoformat()
    monkeypatch.setattr(
        workflows.staff_repo,
        "get_staff_by_id",
        AsyncMock(
            return_value={
                "id": 1001,
                "company_id": 9,
                "onboarding_status": workflows.STATE_OFFBOARDING_WAITING_EXTERNAL,
                "updated_at": stale_iso,
            }
        ),
    )
    monkeypatch.setattr(
        workflows.workflow_repo,
        "get_company_workflow_policy",
        AsyncMock(return_value={"is_enabled": True, "workflow_key": "leaver", "config": {}}),
    )
    monkeypatch.setattr(
        workflows.workflow_repo,
        "get_execution_by_staff_id",
        AsyncMock(return_value={"id": 88, "helpdesk_ticket_id": None}),
    )
    monkeypatch.setattr(
        workflows.workflow_repo,
        "get_waiting_workflow_suspension",
        AsyncMock(return_value={"id": 4, "status": "waiting"}),
    )
    ticket = AsyncMock(return_value=7001)
    monkeypatch.setattr(workflows, "_create_failure_ticket", ticket)

    result = await workflows.run_staff_onboarding_workflow(
        company_id=9,
        staff_id=1001,
        initiated_by_user_id=None,
        direction=workflows.DIRECTION_OFFBOARDING,
    )

    assert result["state"] == "ignored"
    assert result["reason"] == "suspended"
    ticket.assert_not_awaited()
