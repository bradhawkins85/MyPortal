"""Workflow settings survive the designer, and routes refuse duplicate work."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.api.routes import staff as routes
from app.features.staff import handlers
from app.schemas.staff import StaffApprovalDecision, StaffUpdate
from app.services import staff_onboarding_workflows as workflows

pytestmark = pytest.mark.anyio

STEP = {"key": "create_ticket", "name": "Ticket", "config": {"type": "create_ticket"}}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def test_designer_save_keeps_settings_it_does_not_show():
    saved = {"config": {"approver_user_ids": [4], "required_license_sku": "E3", "steps": []}}
    config = handlers._normalise_workflow_config({"steps": [STEP]})

    merged = handlers._config_with_saved_settings(config, saved)

    assert merged["approver_user_ids"] == [4]
    assert merged["required_license_sku"] == "E3"
    assert [item["name"] for item in merged["steps"]] == ["Ticket"]


def test_settings_can_be_changed_and_cleared():
    saved = {"config": {"approver_user_ids": [4], "waiting_external_timeout_hours": 12}}
    config = handlers._normalise_workflow_config(
        {"approver_user_ids": None, "waiting_external_timeout_hours": "48"}
    )

    merged = handlers._config_with_saved_settings(config, saved)

    assert "approver_user_ids" not in merged
    assert merged["waiting_external_timeout_hours"] == 48


@pytest.mark.parametrize("names", [("Ticket", "Ticket"), ("T" * 101,)])
async def test_step_names_must_be_short_and_different(names):
    class Request:
        headers = {"content-type": "application/json", "accept": "application/json"}

        async def json(self):
            return {"config": {"steps": [{**STEP, "name": name} for name in names]}}

    with pytest.raises(HTTPException) as refused:
        await handlers._extract_workflow_policy_payload(Request())
    assert refused.value.status_code == 400
    assert "name" in refused.value.detail["errors"][0].lower()


def test_saved_steps_sharing_a_name_are_told_apart():
    steps = workflows._normalise_workflow_steps(
        {"steps": [STEP, STEP, STEP]}, direction=workflows.DIRECTION_ONBOARDING
    )
    names = [item.get("_workflow_step_name") or item["name"] for item in steps]
    assert names == ["Ticket", "Ticket (2)", "Ticket (3)"]


async def test_approving_a_request_already_under_way_is_refused(monkeypatch):
    monkeypatch.setattr(
        routes.staff_repo,
        "get_staff_by_id",
        AsyncMock(
            return_value={"id": 3, "company_id": 1, "onboarding_status": "waiting_external"}
        ),
    )
    update = AsyncMock()
    monkeypatch.setattr(routes.staff_repo, "update_staff", update)

    with pytest.raises(HTTPException) as refused:
        await routes.approve_staff_request(
            staff_id=3,
            payload=StaffApprovalDecision(),
            _=None,
            current_user={"id": 1, "is_super_admin": True},
        )
    assert refused.value.status_code == 409
    update.assert_not_awaited()


async def test_rerun_says_why_nothing_ran(monkeypatch):
    monkeypatch.setattr(
        routes,
        "_get_staff_execution_or_404",
        AsyncMock(
            return_value=(
                {"id": 3, "company_id": 1},
                {"id": 8, "workflow_key": "contractors", "direction": "onboarding"},
            )
        ),
    )
    run = AsyncMock(return_value={"state": "ignored", "reason": "not_actionable"})
    monkeypatch.setattr(
        routes.staff_onboarding_workflow_service, "run_staff_onboarding_workflow", run
    )
    with pytest.raises(HTTPException) as refused:
        await routes.rerun_staff_workflow_execution(
            staff_id=3,
            payload=None,
            idempotency_key=None,
            _=None,
            current_user={"id": 1, "is_super_admin": True},
        )
    assert refused.value.status_code == 409
    assert "not approved" in refused.value.detail
    assert run.await_args.kwargs["workflow_key"] == "contractors"


@pytest.mark.parametrize(
    ("before", "changes", "queued"),
    [
        ("approved", {"jobTitle": "Manager"}, False),
        ("approved", {"onboardingStatus": "approved"}, False),
        ("awaiting_approval", {"onboardingStatus": "approved"}, True),
    ],
)
async def test_editing_approved_staff_does_not_queue_again(monkeypatch, before, changes, queued):
    record = {
        "id": 3,
        "company_id": 1,
        "first_name": "Jane",
        "last_name": "Doe",
        "email": "jane@example.com",
        "enabled": True,
        "is_ex_staff": False,
        "onboarding_status": before,
    }
    repo = SimpleNamespace(
        get_staff_by_id=AsyncMock(return_value=record),
        update_staff=AsyncMock(return_value=dict(record)),
    )
    monkeypatch.setattr(routes, "staff_repo", repo)
    enqueue = AsyncMock()
    monkeypatch.setattr(
        routes.staff_onboarding_workflow_service, "enqueue_staff_onboarding_workflow", enqueue
    )
    monkeypatch.setattr(
        routes.staff_onboarding_workflow_service,
        "get_staff_workflow_status",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(routes.audit_service, "log_action", AsyncMock())

    await routes.update_staff(
        staff_id=3,
        payload=StaffUpdate(**changes),
        request=None,
        _=None,
        current_user={"id": 1, "is_super_admin": True},
        api_key_record=None,
    )
    assert enqueue.await_count == int(queued)


async def test_json_answers_can_be_stored(monkeypatch):
    class Client:
        def __init__(self, *_args, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def request(self, *_args, **_kwargs):
            return SimpleNamespace(
                status_code=200,
                headers={"content-type": "application/json"},
                text='{"id": 77, "user": {"name": "jane"}}',
            )

    monkeypatch.setattr(workflows.httpx, "AsyncClient", Client)
    output = await workflows._execute_policy_step(
        step={"type": "http_get", "url": "https://example.com/user"},
        company_id=1,
        staff={"id": 3},
        policy_config={},
        vars_map={},
    )
    assert workflows._stored_output_value(output, "body.id") == 77
    assert workflows._stored_output_value(output, "body.user.name") == "jane"


async def test_request_the_workflow_waits_on_is_sent_properly(monkeypatch):
    enqueue = AsyncMock(return_value={"id": 5, "status": "pending"})
    monkeypatch.setattr(workflows.webhook_monitor, "enqueue_event", enqueue)
    result = await workflows._execute_policy_step(
        step={
            "type": "http_post",
            "url": "https://example.com/hook?v=1",
            "query_params": '{"staff": "3 a"}',
            "failure_policy": {"mode": "pause"},
            "retry_policy": {"max_retries": 0},
        },
        company_id=1,
        staff={"id": 3},
        policy_config={},
        vars_map={},
        execution_id=9,
        step_name="Notify",
    )
    assert result["pause"] is True
    sent = enqueue.await_args.kwargs
    assert sent["max_attempts"] == 3
    assert sent["target_url"] in {
        "https://example.com/hook?v=1&staff=3+a",
        "https://example.com/hook?v=1&staff=3%20a",
    }
