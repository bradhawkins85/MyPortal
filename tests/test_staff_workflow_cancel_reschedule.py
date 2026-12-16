from __future__ import annotations

from datetime import datetime
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.services import staff_onboarding_workflows as workflows


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def audit(monkeypatch):
    log_action = AsyncMock()
    monkeypatch.setattr(workflows.audit_service, "log_action", log_action)
    return log_action


def _offboarding_execution(**overrides):
    execution = {
        "id": 71,
        "staff_id": 9,
        "company_id": 3,
        "direction": "offboarding",
        "state": "offboarding_approved",
        "scheduled_for_utc": datetime(2027, 1, 10, 17, 0),
        "requested_timezone": None,
    }
    execution.update(overrides)
    return execution


@pytest.mark.anyio
async def test_reschedule_moves_queued_offboarding_to_new_date(monkeypatch, audit):
    monkeypatch.setattr(
        workflows.workflow_repo,
        "list_scheduled_executions_for_staff",
        AsyncMock(return_value=[_offboarding_execution()]),
    )
    monkeypatch.setattr(
        workflows.staff_repo,
        "get_staff_by_id",
        AsyncMock(
            return_value={"id": 9, "company_id": 3, "date_offboarded": "2027-02-01T09:30:00"}
        ),
    )
    reschedule = AsyncMock(return_value=True)
    monkeypatch.setattr(workflows.workflow_repo, "reschedule_execution", reschedule)

    moved = await workflows.reschedule_pending_executions(staff_id=9, initiated_by_user_id=1)

    reschedule.assert_awaited_once_with(71, scheduled_for_utc=datetime(2027, 2, 1, 9, 30))
    assert moved[0]["scheduled_for_utc"] == "2027-02-01T09:30:00"
    assert moved[0]["previous_scheduled_for_utc"] == "2027-01-10T17:00:00"
    assert audit.await_args.kwargs["action"] == "staff.workflow.rescheduled"


@pytest.mark.anyio
async def test_reschedule_moves_queued_onboarding_relative_to_new_start(monkeypatch, audit):
    monkeypatch.setattr(
        workflows.workflow_repo,
        "list_scheduled_executions_for_staff",
        AsyncMock(
            return_value=[
                {
                    "id": 5,
                    "direction": "onboarding",
                    "state": "approved",
                    "scheduled_for_utc": datetime(2027, 1, 4),
                    "requested_timezone": None,
                }
            ]
        ),
    )
    monkeypatch.setattr(
        workflows.staff_repo,
        "get_staff_by_id",
        AsyncMock(return_value={"id": 9, "company_id": 3, "date_onboarded": "2027-03-15"}),
    )
    reschedule = AsyncMock(return_value=True)
    monkeypatch.setattr(workflows.workflow_repo, "reschedule_execution", reschedule)

    await workflows.reschedule_pending_executions(staff_id=9, initiated_by_user_id=1)

    reschedule.assert_awaited_once_with(5, scheduled_for_utc=datetime(2027, 3, 9))


@pytest.mark.anyio
@pytest.mark.parametrize("date_offboarded", [None, "2027-01-10T17:00:00"])
async def test_reschedule_leaves_schedule_when_date_cleared_or_unchanged(
    monkeypatch, audit, date_offboarded
):
    monkeypatch.setattr(
        workflows.workflow_repo,
        "list_scheduled_executions_for_staff",
        AsyncMock(return_value=[_offboarding_execution()]),
    )
    monkeypatch.setattr(
        workflows.staff_repo,
        "get_staff_by_id",
        AsyncMock(return_value={"id": 9, "company_id": 3, "date_offboarded": date_offboarded}),
    )
    reschedule = AsyncMock(return_value=True)
    monkeypatch.setattr(workflows.workflow_repo, "reschedule_execution", reschedule)

    moved = await workflows.reschedule_pending_executions(staff_id=9, initiated_by_user_id=1)

    assert moved == []
    reschedule.assert_not_awaited()
    audit.assert_not_awaited()


@pytest.mark.anyio
async def test_cancel_scheduled_offboarding_cancels_execution_and_clears_date(monkeypatch, audit):
    monkeypatch.setattr(
        workflows.staff_repo,
        "get_staff_by_id",
        AsyncMock(return_value={"id": 9, "company_id": 3}),
    )
    monkeypatch.setattr(
        workflows.workflow_repo,
        "list_scheduled_executions_for_staff",
        AsyncMock(return_value=[_offboarding_execution()]),
    )
    cancel = AsyncMock(return_value=True)
    monkeypatch.setattr(workflows.workflow_repo, "cancel_scheduled_execution", cancel)
    mark_staff = AsyncMock()
    monkeypatch.setattr(workflows.staff_repo, "mark_scheduled_workflow_cancelled", mark_staff)

    result = await workflows.cancel_scheduled_workflow(
        staff_id=9, initiated_by_user_id=1, reason="Leaving date moved"
    )

    cancel.assert_awaited_once_with(71, cancelled_state="offboarding_cancelled")
    mark_staff.assert_awaited_once_with(
        9, onboarding_status="offboarding_cancelled", clear_offboarding=True
    )
    assert result["state"] == "offboarding_cancelled"
    assert result["execution_ids"] == [71]
    assert audit.await_args.kwargs["action"] == "staff.offboarding.workflow.cancelled"
    assert audit.await_args.kwargs["metadata"]["reason"] == "Leaving date moved"


@pytest.mark.anyio
async def test_cancel_scheduled_onboarding_keeps_offboarding_fields(monkeypatch, audit):
    monkeypatch.setattr(
        workflows.staff_repo,
        "get_staff_by_id",
        AsyncMock(return_value={"id": 9, "company_id": 3}),
    )
    monkeypatch.setattr(
        workflows.workflow_repo,
        "list_scheduled_executions_for_staff",
        AsyncMock(return_value=[{"id": 5, "direction": "onboarding", "state": "approved"}]),
    )
    monkeypatch.setattr(
        workflows.workflow_repo, "cancel_scheduled_execution", AsyncMock(return_value=True)
    )
    mark_staff = AsyncMock()
    monkeypatch.setattr(workflows.staff_repo, "mark_scheduled_workflow_cancelled", mark_staff)

    result = await workflows.cancel_scheduled_workflow(staff_id=9, initiated_by_user_id=1)

    mark_staff.assert_awaited_once_with(9, onboarding_status="cancelled", clear_offboarding=False)
    assert result["state"] == "cancelled"


@pytest.mark.anyio
async def test_cancel_without_scheduled_workflow_raises(monkeypatch, audit):
    monkeypatch.setattr(
        workflows.staff_repo,
        "get_staff_by_id",
        AsyncMock(return_value={"id": 9, "company_id": 3}),
    )
    monkeypatch.setattr(
        workflows.workflow_repo,
        "list_scheduled_executions_for_staff",
        AsyncMock(return_value=[]),
    )
    mark_staff = AsyncMock()
    monkeypatch.setattr(workflows.staff_repo, "mark_scheduled_workflow_cancelled", mark_staff)

    with pytest.raises(ValueError, match="no scheduled workflow"):
        await workflows.cancel_scheduled_workflow(staff_id=9, initiated_by_user_id=1)
    mark_staff.assert_not_awaited()


@pytest.mark.anyio
async def test_cancel_when_scheduler_claimed_it_first_raises(monkeypatch, audit):
    monkeypatch.setattr(
        workflows.staff_repo,
        "get_staff_by_id",
        AsyncMock(return_value={"id": 9, "company_id": 3}),
    )
    monkeypatch.setattr(
        workflows.workflow_repo,
        "list_scheduled_executions_for_staff",
        AsyncMock(return_value=[_offboarding_execution()]),
    )
    monkeypatch.setattr(
        workflows.workflow_repo, "cancel_scheduled_execution", AsyncMock(return_value=False)
    )
    mark_staff = AsyncMock()
    monkeypatch.setattr(workflows.staff_repo, "mark_scheduled_workflow_cancelled", mark_staff)

    with pytest.raises(ValueError, match="already started"):
        await workflows.cancel_scheduled_workflow(staff_id=9, initiated_by_user_id=1)
    mark_staff.assert_not_awaited()


def test_cancel_route_is_registered():
    from app.api.routes import staff

    paths = {route.path for route in staff.router.routes}
    assert "/api/staff/{staff_id}/workflow/cancel" in paths


@pytest.mark.anyio
async def test_cancel_route_returns_conflict_when_nothing_scheduled(monkeypatch):
    from app.api.routes import staff

    monkeypatch.setattr(
        staff.staff_repo,
        "get_staff_by_id",
        AsyncMock(return_value={"id": 9, "company_id": 3}),
    )
    monkeypatch.setattr(
        staff.staff_workflow_repo,
        "get_execution_by_staff_id",
        AsyncMock(return_value={"id": 71, "state": "offboarding_in_progress"}),
    )
    monkeypatch.setattr(staff, "_require_staff_approval_access", AsyncMock())
    monkeypatch.setattr(
        staff.staff_onboarding_workflow_service,
        "cancel_scheduled_workflow",
        AsyncMock(side_effect=ValueError("There is no scheduled workflow waiting to run")),
    )

    with pytest.raises(HTTPException) as excinfo:
        await staff.cancel_staff_scheduled_workflow(
            9, payload=None, _=None, current_user={"id": 1, "is_super_admin": True}
        )
    assert excinfo.value.status_code == 409


def _staff_edit_request(payload):
    from types import SimpleNamespace

    class JsonRequest(SimpleNamespace):
        async def json(self):
            return self.payload

    return JsonRequest(payload=payload)


def _patch_staff_edit(monkeypatch, existing):
    from app.features.staff import handlers as staff_handlers

    async def fake_load_context(request, **kwargs):
        return ({"id": 1, "is_super_admin": True}, {}, {"id": 3}, 3, 3, None)

    monkeypatch.setattr(staff_handlers, "_load_staff_context", fake_load_context)
    monkeypatch.setattr(staff_handlers.staff_repo, "get_staff_by_id", AsyncMock(return_value=dict(existing)))
    monkeypatch.setattr(staff_handlers.staff_repo, "update_staff", AsyncMock(return_value=dict(existing)))
    monkeypatch.setattr(staff_handlers.staff_phone_numbers_repo, "list_for_staff", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        staff_handlers.staff_onboarding_workflow_service,
        "get_staff_workflow_status",
        AsyncMock(return_value=None),
    )
    reschedule = AsyncMock(return_value=[])
    monkeypatch.setattr(
        staff_handlers.staff_onboarding_workflow_service,
        "reschedule_pending_executions",
        reschedule,
    )
    return staff_handlers, reschedule


@pytest.mark.anyio
async def test_editing_offboard_date_reschedules_pending_workflow(monkeypatch):
    existing = {
        "id": 9,
        "company_id": 3,
        "first_name": "Sam",
        "last_name": "Lee",
        "email": "sam@example.com",
        "date_offboarded": "2027-01-10T17:00:00",
    }
    staff_handlers, reschedule = _patch_staff_edit(monkeypatch, existing)

    response = await staff_handlers.update_staff_member(
        9, _staff_edit_request({"dateOffboarded": "2027-02-01T09:30"})
    )

    assert response.status_code == 200
    reschedule.assert_awaited_once_with(staff_id=9, initiated_by_user_id=1)


@pytest.mark.anyio
async def test_editing_other_fields_does_not_reschedule(monkeypatch):
    existing = {
        "id": 9,
        "company_id": 3,
        "first_name": "Sam",
        "last_name": "Lee",
        "email": "sam@example.com",
        "date_offboarded": "2027-01-10T17:00:00",
    }
    staff_handlers, reschedule = _patch_staff_edit(monkeypatch, existing)

    await staff_handlers.update_staff_member(
        9, _staff_edit_request({"jobTitle": "Engineer", "dateOffboarded": "2027-01-10T17:00"})
    )

    reschedule.assert_not_awaited()
