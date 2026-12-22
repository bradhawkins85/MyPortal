from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.features.staff import handlers as staff_handlers
from app.services import staff_onboarding_workflows as workflows
from tests.staff_workflow_stubs import stub_workflow_run


@pytest.fixture(autouse=True)
def _workflow_run(monkeypatch):
    stub_workflow_run(monkeypatch)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def _mock_repos(monkeypatch):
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
    monkeypatch.setattr(workflows.user_repo, "get_user_by_id", AsyncMock(return_value=None))
    monkeypatch.setattr(
        workflows.workflow_repo,
        "list_external_checkpoints_for_execution_ids",
        AsyncMock(return_value={}),
    )
    monkeypatch.setattr(
        workflows.workflow_repo,
        "list_step_logs_for_execution_ids",
        AsyncMock(return_value={}),
    )
    monkeypatch.setattr(workflows.workflow_repo, "update_execution_state", AsyncMock())


def test_build_variable_returns_value_under_chosen_name():
    result = workflows._run_build_variable_step(
        {"type": "build_variable", "output_var": "work_email", "value": "  janec@example.com "}
    )

    assert result == {"work_email": "janec@example.com"}


@pytest.mark.parametrize(
    "name",
    ["", "1abc", "has space", "staff.email", "system.portal_url", "company_id", "a..b", "trail."],
)
def test_build_variable_rejects_invalid_or_reserved_names(name):
    with pytest.raises(workflows.WorkflowStepError):
        workflows._run_build_variable_step({"output_var": name, "value": "x"})


def test_build_variable_fails_on_empty_result_unless_allowed():
    with pytest.raises(workflows.WorkflowStepError, match="empty"):
        workflows._run_build_variable_step({"output_var": "nick", "value": "  "})

    assert workflows._run_build_variable_step(
        {"output_var": "nick", "value": "", "allow_empty": True}
    ) == {"nick": ""}


def test_build_variable_fails_when_a_token_could_not_be_resolved():
    with pytest.raises(workflows.WorkflowStepError, match="could not work out"):
        workflows._run_build_variable_step(
            {"output_var": "nick", "value": "${vars.staff.first_name | nosuchfn}"}
        )


def test_build_variable_secret_detection():
    assert workflows._build_variable_is_secret(
        {"value": "${vars.generated_password}!"}, secret_vars=set()
    )
    assert workflows._build_variable_is_secret(
        {"value": "${vars.share.url}"}, secret_vars={"share"}
    )
    assert workflows._build_variable_is_secret({"value": "abc", "secret": True}, secret_vars=set())
    assert not workflows._build_variable_is_secret(
        {"value": "${vars.staff.first_name}"}, secret_vars=set()
    )


async def _run_steps(monkeypatch, steps: list[dict[str, Any]], *, staff: dict[str, Any]):
    monkeypatch.setattr(workflows, "_normalise_workflow_steps", lambda *_a, **_k: steps)
    logs: list[dict[str, Any]] = []

    async def _append_step_log(**kwargs):
        logs.append(kwargs)

    monkeypatch.setattr(workflows.workflow_repo, "append_step_log", _append_step_log)
    seen: list[dict[str, Any]] = []
    original = workflows._execute_policy_step

    async def _execute(**kwargs):
        if kwargs["step"].get("type") == "build_variable":
            return await original(**kwargs)
        seen.append(kwargs["step"])
        return {}

    monkeypatch.setattr(workflows, "_execute_policy_step", _execute)
    result = await workflows._execute_policy_steps(
        execution_id=55,
        company_id=9,
        staff=staff,
        direction=workflows.DIRECTION_OFFBOARDING,
        policy_config={},
        max_retries=0,
        waiting_external_state=workflows.STATE_OFFBOARDING_WAITING_EXTERNAL,
    )
    return result, seen, logs


@pytest.mark.anyio
async def test_built_variable_is_available_to_later_steps(monkeypatch):
    steps = [
        {
            "name": "Work email",
            "type": "build_variable",
            "output_var": "work_email",
            "value": "${vars.staff.first_name | lower}${vars.staff.last_name | left(1) | lower}@example.com",
        },
        {"name": "Email", "type": "send_custom_email", "to": "${vars.work_email}"},
        {"name": "Ticket", "type": "reply_ticket", "body": "New address: ${vars.work_email}"},
    ]

    result, seen, logs = await _run_steps(
        monkeypatch, steps, staff={"id": 1, "first_name": "Jane", "last_name": "Citizen"}
    )

    assert result == {"paused": False}
    assert seen[0]["to"] == "janec@example.com"
    assert seen[1]["body"] == "New address: janec@example.com"
    context_log = next(log for log in logs if log["step_name"] == "Work email:context")
    assert context_log["response_payload"]["context_patch"]["vars"] == {
        "work_email": "janec@example.com"
    }


@pytest.mark.anyio
async def test_secret_built_variable_is_redacted_in_history(monkeypatch):
    steps = [
        {
            "name": "Door code",
            "type": "build_variable",
            "output_var": "door_code",
            "value": "${vars.staff.first_name}-4821",
            "secret": True,
        },
        {"name": "Email", "type": "send_custom_email", "body": "Code ${vars.door_code}"},
    ]

    _, seen, logs = await _run_steps(
        monkeypatch, steps, staff={"id": 2, "first_name": "Jane", "last_name": "Citizen"}
    )

    assert seen[0]["body"] == "Code Jane-4821"
    serialised = repr(logs)
    assert "Jane-4821" not in serialised
    context_log = next(log for log in logs if log["step_name"] == "Door code:context")
    assert context_log["response_payload"]["context_patch"]["secret_vars"] == ["door_code"]


def test_build_variable_is_in_both_designer_catalogs():
    for catalog in (
        staff_handlers._ONBOARDING_STEP_CATALOG,
        staff_handlers._OFFBOARDING_STEP_CATALOG,
    ):
        entry = next(
            item
            for item in staff_handlers._designer_step_catalog(catalog)
            if item["type"] == "build_variable"
        )
        assert entry["category"] == "variables"
        assert entry["output_fields"][0]["field"] == "output_var"
    schema = staff_handlers._designer_step_form_schema()["build_variable"]
    widgets = {field["name"]: field.get("widget") for field in schema["fields"]}
    assert widgets["output_var"] == "variable_name"
