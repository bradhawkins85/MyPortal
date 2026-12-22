"""Stand-ins for the database calls every staff workflow run makes."""

from __future__ import annotations

from unittest.mock import AsyncMock

from app.services import staff_onboarding_workflows as workflows


def stub_workflow_run(monkeypatch) -> dict[str, AsyncMock]:
    """Let a run be claimed and finished without a database.

    Returns the staff status mocks so tests can check what was recorded."""
    repo = workflows.workflow_repo
    for name, result in {
        "claim_execution_run": True,
        "touch_execution_run": None,
        "release_execution_run": None,
        "list_unfinished_executions": [],
        "list_batch_executions": [],
        "store_secret_value": None,
        "list_secret_values": {},
        "delete_secret_values": None,
        "cancel_pending_external_checkpoints": None,
        "cancel_waiting_script_step_runs": None,
        "cancel_waiting_workflow_suspensions": None,
    }.items():
        assert hasattr(repo, name), name
        monkeypatch.setattr(repo, name, AsyncMock(return_value=result))
    staff_mocks = {
        "set_workflow_status": AsyncMock(),
        "mark_offboarding_completed": AsyncMock(),
        "set_email_if_blank": AsyncMock(),
    }
    for name, mock in staff_mocks.items():
        monkeypatch.setattr(workflows.staff_repo, name, mock)
    return staff_mocks
