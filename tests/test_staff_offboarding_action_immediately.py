"""An offboarding request can be actioned immediately: the workflow runs once
approved while the configured offboarding date and time are kept for external
scripts that finish the offboarding at that time."""

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.features.staff import handlers
from app.schemas.staff import StaffOffboardingRequestCreate
from app.services import staff_onboarding_workflows as workflows
from tests.test_staff_offboarding_request_routing import (
    _offboarding_request,
    _patch_offboarding_context,
)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def test_action_immediately_is_stored_and_keeps_offboarding_date(monkeypatch):
    update_mock = _patch_offboarding_context(monkeypatch)

    response = asyncio.run(
        handlers.request_staff_offboarding(
            44,
            _offboarding_request(
                {
                    "requestedAt": "2026-11-20T09:00",
                    "requestedTimezone": "UTC",
                    "actionImmediately": True,
                }
            ),
        )
    )

    assert response.status_code == 200
    kwargs = update_mock.await_args.kwargs
    assert kwargs["date_offboarded"].isoformat() == "2026-11-20T09:00:00+00:00"
    assert "Action immediately: Yes" in kwargs["request_notes"]
    handlers.staff_repo.set_offboarding_action_immediately.assert_awaited_once_with(
        44, True
    )
    metadata = handlers.audit_service.log_action.await_args.kwargs["metadata"]
    assert metadata["action_immediately"] is True


def test_action_immediately_defaults_off(monkeypatch):
    update_mock = _patch_offboarding_context(monkeypatch)

    asyncio.run(handlers.request_staff_offboarding(44, _offboarding_request({})))

    assert "Action immediately" not in update_mock.await_args.kwargs["request_notes"]
    handlers.staff_repo.set_offboarding_action_immediately.assert_awaited_once_with(
        44, False
    )


def test_immediate_offboarding_is_scheduled_now_not_at_offboarding_date():
    staff = {
        "date_offboarded": "2030-06-01T09:00:00",
        "offboarding_action_immediately": True,
    }
    before = datetime.now(timezone.utc).replace(tzinfo=None)

    scheduled, _ = workflows._compute_scheduled_execution(
        staff=staff, direction=workflows.DIRECTION_OFFBOARDING, requested_timezone=None
    )

    assert before <= scheduled <= before + timedelta(minutes=1)


def test_scheduled_offboarding_still_waits_for_offboarding_date():
    scheduled, _ = workflows._compute_scheduled_execution(
        staff={"date_offboarded": "2030-06-01T09:00:00"},
        direction=workflows.DIRECTION_OFFBOARDING,
        requested_timezone=None,
    )

    assert scheduled == datetime(2030, 6, 1, 9, 0)


@pytest.mark.anyio
async def test_reschedule_leaves_immediate_offboarding_alone(monkeypatch):
    monkeypatch.setattr(
        workflows.workflow_repo,
        "list_scheduled_executions_for_staff",
        AsyncMock(
            return_value=[
                {
                    "id": 71,
                    "direction": "offboarding",
                    "state": "offboarding_approved",
                    "scheduled_for_utc": datetime(2026, 11, 1, 9, 0),
                    "requested_timezone": None,
                }
            ]
        ),
    )
    monkeypatch.setattr(
        workflows.staff_repo,
        "get_staff_by_id",
        AsyncMock(
            return_value={
                "id": 9,
                "company_id": 3,
                "date_offboarded": "2030-06-01T09:00:00",
                "offboarding_action_immediately": True,
            }
        ),
    )
    reschedule = AsyncMock(return_value=True)
    monkeypatch.setattr(workflows.workflow_repo, "reschedule_execution", reschedule)

    moved = await workflows.reschedule_pending_executions(
        staff_id=9, initiated_by_user_id=1
    )

    assert moved == []
    reschedule.assert_not_awaited()


def test_api_schema_accepts_action_immediately():
    payload = StaffOffboardingRequestCreate.model_validate(
        {
            "dateOffboarded": "2030-06-01T09:00:00Z",
            "offboardingType": "Resignation",
            "actionImmediately": True,
        }
    )
    assert payload.action_immediately is True
    default = StaffOffboardingRequestCreate.model_validate(
        {"dateOffboarded": "2030-06-01T09:00:00Z", "offboardingType": "Resignation"}
    )
    assert default.action_immediately is False


def test_migration_adds_action_immediately_column():
    sql = Path("migrations/650_staff_offboarding_action_immediately.sql").read_text()
    assert sql.startswith("-- phase: expand")
    assert (
        "ADD COLUMN IF NOT EXISTS offboarding_action_immediately TINYINT(1) NOT NULL DEFAULT 0"
        in sql
    )
