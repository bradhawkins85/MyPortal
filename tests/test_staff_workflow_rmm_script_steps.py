from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.features.staff import handlers as staff_handlers
from app.services import staff_onboarding_workflows as workflows
from app.services import staff_workflow_scripts as scripts
from tests.staff_workflow_stubs import stub_workflow_run

NOW = datetime(2026, 12, 14, 9, 0, 0)
POST_KEY = "secret-post-key-abcdefghijklmnop"


@pytest.fixture(autouse=True)
def _workflow_run(monkeypatch):
    stub_workflow_run(monkeypatch)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _step(**overrides):
    step = {
        "type": "run_rmm_script",
        "script_id": "5",
        "asset_id": "42",
        "success_exit_codes": "0",
        "failure_exit_codes": "1",
        "other_exit_codes": "fail",
        "timeout_minutes": 60,
        "retry_interval_minutes": 5,
    }
    step.update(overrides)
    return step


def _record(**overrides):
    record = {
        "id": 3,
        "execution_id": 88,
        "step_name": "Create AD account",
        "run_id": 700,
        "status": "waiting",
        "deadline_at": NOW + timedelta(minutes=30),
        "next_attempt_at": None,
        "exit_code": None,
    }
    record.update(overrides)
    return record


def _run(**overrides):
    run = {
        "id": 700,
        "status": "completed",
        "exit_code": 0,
        "script_name": "Create AD user",
        "asset_id": 42,
        "asset_name": "DC01",
        "stdout": "created",
        "error_message": None,
    }
    run.update(overrides)
    return run


@pytest.fixture
def script_repo(monkeypatch):
    mocks = {
        "get": AsyncMock(return_value=_record()),
        "create": AsyncMock(return_value=_record(run_id=None)),
        "finish": AsyncMock(),
        "retry": AsyncMock(),
        "restart": AsyncMock(),
        "get_run": AsyncMock(return_value=_run()),
        "cancel_run": AsyncMock(return_value=True),
        "queue": AsyncMock(return_value={"state": "waiting", "run_id": 701, "message": "Waiting"}),
    }
    repo = scripts.workflow_repo
    monkeypatch.setattr(repo, "get_script_step_run", mocks["get"])
    monkeypatch.setattr(repo, "create_script_step_run", mocks["create"])
    monkeypatch.setattr(repo, "finish_script_step_run", mocks["finish"])
    monkeypatch.setattr(repo, "schedule_script_step_retry", mocks["retry"])
    monkeypatch.setattr(repo, "restart_script_step_run", mocks["restart"])
    monkeypatch.setattr(scripts.rmm_repo, "get_run", mocks["get_run"])
    monkeypatch.setattr(scripts.rmm_repo, "cancel_run", mocks["cancel_run"])
    monkeypatch.setattr(scripts, "_queue_run", mocks["queue"])
    return mocks


async def _advance(step=None):
    return await scripts.advance(
        execution_id=88,
        company_id=9,
        staff_id=1001,
        step=step or _step(),
        step_name="Create AD account",
        now=NOW,
    )


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #


def test_parse_config_defaults_success_code_to_zero():
    config = scripts.parse_config(_step(success_exit_codes="", failure_exit_codes=""))

    assert config.success_codes == frozenset({0})
    assert config.failure_codes == frozenset()
    assert config.other_codes == scripts.OTHER_CODES_FAIL
    assert config.script_id == 5 and config.asset_id == 42


def test_parse_config_accepts_tag_lists_and_bounds_minutes():
    config = scripts.parse_config(
        _step(success_exit_codes=["0", "3010"], timeout_minutes=999999, retry_interval_minutes="x")
    )

    assert config.success_codes == frozenset({0, 3010})
    assert config.timeout_minutes == scripts.MAX_TIMEOUT_MINUTES
    assert config.retry_minutes == scripts.DEFAULT_RETRY_MINUTES


@pytest.mark.parametrize(
    "overrides, message",
    [
        ({"script_id": ""}, "Choose the script"),
        ({"asset_id": None}, "Choose the device"),
        ({"success_exit_codes": "0, abc"}, "not an exit code"),
        ({"success_exit_codes": "0,1", "failure_exit_codes": "1"}, "cannot both"),
    ],
)
def test_parse_config_rejects_bad_settings(overrides, message):
    with pytest.raises(scripts.ScriptStepFailed, match=message):
        scripts.parse_config(_step(**overrides))


def test_exit_code_outcome():
    config = scripts.parse_config(_step(success_exit_codes="0,3010", failure_exit_codes="1"))

    assert scripts.exit_code_outcome(config, 3010) == "success"
    assert scripts.exit_code_outcome(config, 1) == "failure"
    assert scripts.exit_code_outcome(config, 2) == "other"
    assert scripts.exit_code_outcome(config, None) == "other"


def test_parse_values_accepts_designer_json():
    assert scripts.parse_values('{"Username": "${vars.staff.email}"}') == {
        "Username": "${vars.staff.email}"
    }
    assert scripts.parse_values("") == {}
    with pytest.raises(scripts.ScriptStepFailed):
        scripts.parse_values("[1, 2]")


# --------------------------------------------------------------------------- #
# Advancing the step
# --------------------------------------------------------------------------- #


@pytest.mark.anyio
async def test_first_advance_queues_the_script_and_waits(script_repo):
    script_repo["get"].return_value = None

    result = await _advance()

    assert result["state"] == "waiting"
    create_kwargs = script_repo["create"].await_args.kwargs
    assert create_kwargs["deadline_at"] == NOW + timedelta(minutes=60)
    assert create_kwargs["script_id"] == 5 and create_kwargs["asset_id"] == 42
    script_repo["queue"].assert_awaited_once()


@pytest.mark.anyio
async def test_running_script_keeps_waiting(script_repo):
    script_repo["get_run"].return_value = _run(status="running", exit_code=None)

    result = await _advance()

    assert result["state"] == "waiting"
    assert "DC01" in result["message"]
    script_repo["finish"].assert_not_awaited()


@pytest.mark.anyio
async def test_success_exit_code_completes_the_step(script_repo):
    result = await _advance()

    assert result["state"] == "succeeded"
    assert result["outputs"]["script_exit_code"] == 0
    assert result["outputs"]["script_output"] == "created"
    assert script_repo["finish"].await_args.kwargs["status"] == "succeeded"


@pytest.mark.anyio
async def test_failure_exit_code_fails_the_step(script_repo):
    script_repo["get_run"].return_value = _run(status="failed", exit_code=1)

    with pytest.raises(scripts.ScriptStepFailed, match="exit code 1"):
        await _advance()

    assert script_repo["finish"].await_args.kwargs["status"] == "failed"


@pytest.mark.anyio
async def test_other_exit_code_fails_by_default(script_repo):
    script_repo["get_run"].return_value = _run(status="failed", exit_code=2)

    with pytest.raises(scripts.ScriptStepFailed, match="continues only on exit code 0"):
        await _advance()


@pytest.mark.anyio
async def test_other_exit_code_runs_the_script_again_when_asked(script_repo):
    script_repo["get_run"].return_value = _run(status="failed", exit_code=2)

    result = await _advance(_step(other_exit_codes="retry"))

    assert result["state"] == "waiting"
    retry_kwargs = script_repo["retry"].await_args.kwargs
    assert retry_kwargs["next_attempt_at"] == NOW + timedelta(minutes=5)
    assert retry_kwargs["exit_code"] == 2
    script_repo["finish"].assert_not_awaited()


@pytest.mark.anyio
async def test_retry_is_not_scheduled_past_the_time_limit(script_repo):
    script_repo["get"].return_value = _record(deadline_at=NOW + timedelta(minutes=2))
    script_repo["get_run"].return_value = _run(status="failed", exit_code=2)

    with pytest.raises(scripts.ScriptStepFailed, match="within 60 minutes"):
        await _advance(_step(other_exit_codes="retry"))

    script_repo["retry"].assert_not_awaited()


@pytest.mark.anyio
async def test_due_retry_queues_the_script_again(script_repo):
    script_repo["get"].return_value = _record(run_id=None, next_attempt_at=NOW - timedelta(seconds=1))

    result = await _advance(_step(other_exit_codes="retry"))

    assert result["state"] == "waiting"
    script_repo["queue"].assert_awaited_once()


@pytest.mark.anyio
async def test_cancelled_run_fails_even_when_retrying(script_repo):
    script_repo["get_run"].return_value = _run(status="cancelled", exit_code=None)

    with pytest.raises(scripts.ScriptStepFailed, match="was cancelled"):
        await _advance(_step(other_exit_codes="retry"))


@pytest.mark.anyio
async def test_time_limit_fails_a_running_script_and_cancels_a_queued_run(script_repo):
    script_repo["get"].return_value = _record(deadline_at=NOW - timedelta(minutes=1))
    script_repo["get_run"].return_value = _run(status="queued", exit_code=None)

    with pytest.raises(scripts.ScriptStepFailed, match="within 60 minutes"):
        await _advance()

    script_repo["cancel_run"].assert_awaited_once_with(700)


# --------------------------------------------------------------------------- #
# Workflow integration
# --------------------------------------------------------------------------- #


@pytest.fixture
def workflow_mocks(monkeypatch):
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
    monkeypatch.setattr(
        workflows.workflow_repo,
        "list_step_logs_for_execution_ids",
        AsyncMock(return_value={88: []}),
    )
    monkeypatch.setattr(
        workflows.workflow_repo,
        "list_external_checkpoints_for_execution_ids",
        AsyncMock(return_value={88: []}),
    )
    mocks = {
        "append_log": AsyncMock(),
        "update_state": AsyncMock(),
        "create_checkpoint": AsyncMock(return_value={"id": 50}),
        "latest_checkpoint": AsyncMock(return_value=None),
        "mark_used": AsyncMock(return_value=True),
        "cancel_checkpoint": AsyncMock(),
        "advance": AsyncMock(return_value={"state": "waiting", "message": "Waiting for Create AD user"}),
    }
    repo = workflows.workflow_repo
    monkeypatch.setattr(repo, "append_step_log", mocks["append_log"])
    monkeypatch.setattr(repo, "update_execution_state", mocks["update_state"])
    monkeypatch.setattr(repo, "create_external_checkpoint", mocks["create_checkpoint"])
    monkeypatch.setattr(repo, "get_latest_external_checkpoint_for_webhook", mocks["latest_checkpoint"])
    monkeypatch.setattr(repo, "mark_external_checkpoint_used", mocks["mark_used"])
    monkeypatch.setattr(repo, "cancel_external_checkpoint", mocks["cancel_checkpoint"])
    monkeypatch.setattr(workflows.staff_workflow_scripts, "advance", mocks["advance"])
    return mocks


def _use_steps(monkeypatch, steps):
    monkeypatch.setattr(workflows, "_normalise_workflow_steps", lambda *_a, **_k: steps)


async def _execute():
    return await workflows._execute_policy_steps(
        execution_id=88,
        company_id=9,
        staff={"id": 1001, "email": "new.user@example.com"},
        direction=workflows.DIRECTION_ONBOARDING,
        policy_config={"workflow_key": "starter"},
        max_retries=0,
        waiting_external_state=workflows.STATE_WAITING_EXTERNAL,
    )


@pytest.mark.anyio
async def test_script_step_pauses_and_opens_following_webhook_checkpoints(
    monkeypatch, workflow_mocks
):
    _use_steps(
        monkeypatch,
        [
            {**_step(), "name": "Create AD account", "_workflow_step_name": "Create AD account"},
            {"type": "send_custom_email", "name": "Email"},
            {"type": "wait_for_webhook", "name": "AD sync done", "_workflow_step_name": "AD sync done"},
        ],
    )

    result = await _execute()

    assert result["paused"] is True
    assert result["pause_reason"] == "rmm_script"
    assert result["current_step"] == "0:Create AD account"
    state_kwargs = workflow_mocks["update_state"].await_args.kwargs
    assert state_kwargs["state"] == workflows.STATE_WAITING_EXTERNAL
    assert state_kwargs["last_error"] == "Waiting for Create AD user"
    checkpoint_kwargs = workflow_mocks["create_checkpoint"].await_args.kwargs
    assert checkpoint_kwargs["step_name"] == "AD sync done"
    expected_id, _ = workflows._build_static_workflow_webhook_credentials(
        company_id=9, direction="onboarding", workflow_key="starter", step_name="AD sync done"
    )
    assert checkpoint_kwargs["webhook_public_id"] == expected_id
    # Still waiting: nothing is logged as done.
    workflow_mocks["append_log"].assert_not_awaited()


@pytest.mark.anyio
async def test_script_values_are_resolved_after_parsing(monkeypatch, workflow_mocks):
    _use_steps(
        monkeypatch,
        [
            {
                **_step(script_values_json='{"Username": "${vars.staff.email}"}'),
                "name": "Create AD account",
                "_workflow_step_name": "Create AD account",
            }
        ],
    )

    await _execute()

    sent_step = workflow_mocks["advance"].await_args.kwargs["step"]
    assert sent_step["script_values_json"] == {"Username": "new.user@example.com"}


@pytest.mark.anyio
async def test_finished_script_logs_outputs_and_continues(monkeypatch, workflow_mocks):
    workflow_mocks["advance"].return_value = {
        "state": "succeeded",
        "outputs": {"script_exit_code": 0, "script_output": "ok"},
    }
    _use_steps(
        monkeypatch,
        [{**_step(), "name": "Create AD account", "_workflow_step_name": "Create AD account"}],
    )

    result = await _execute()

    assert result == {"paused": False}
    statuses = [call.kwargs["status"] for call in workflow_mocks["append_log"].await_args_list]
    assert statuses[0] == "success"
    assert workflow_mocks["append_log"].await_args_list[0].kwargs["response_payload"][
        "script_exit_code"
    ] == 0


@pytest.mark.anyio
async def test_failed_script_follows_the_step_failure_policy(monkeypatch, workflow_mocks):
    workflow_mocks["advance"].side_effect = scripts.ScriptStepFailed(
        "Create AD user finished with exit code 1, which fails this step."
    )
    _use_steps(
        monkeypatch,
        [
            {
                **_step(),
                "name": "Create AD account",
                "_workflow_step_name": "Create AD account",
                "failure_policy": {"mode": "pause"},
            }
        ],
    )

    result = await _execute()

    assert result["pause_reason"] == "step_failure"
    assert "exit code 1" in result["error_text"]
    assert workflow_mocks["append_log"].await_args.kwargs["status"] == "failed"


@pytest.mark.anyio
async def test_webhook_called_during_script_lets_the_webhook_step_continue(
    monkeypatch, workflow_mocks
):
    workflow_mocks["latest_checkpoint"].return_value = {
        "id": 51,
        "status": "confirmed",
        "webhook_public_id": "wh",
        "source": "dc-script",
        "callback_payload_json": '{"outcome": "success", "values": {"sam": "jstarter"}}',
    }
    _use_steps(
        monkeypatch,
        [{"type": "wait_for_webhook", "name": "AD sync done", "_workflow_step_name": "AD sync done"}],
    )

    result = await _execute()

    assert result == {"paused": False}
    workflow_mocks["mark_used"].assert_awaited_once_with(51)
    workflow_mocks["create_checkpoint"].assert_not_awaited()
    log = workflow_mocks["append_log"].await_args.kwargs
    assert log["step_name"] == "AD sync done"
    assert log["status"] == "success"
    assert log["response_payload"]["values"] == {"sam": "jstarter"}


@pytest.mark.anyio
async def test_webhook_step_still_pauses_when_not_called_yet(monkeypatch, workflow_mocks):
    workflow_mocks["latest_checkpoint"].side_effect = [
        {"id": 51, "status": "pending"},
        {"id": 52, "status": "pending"},
    ]
    _use_steps(
        monkeypatch,
        [{"type": "wait_for_webhook", "name": "AD sync done", "_workflow_step_name": "AD sync done"}],
    )

    result = await _execute()

    assert result["paused"] is True
    assert result["current_step"] == "0:AD sync done"
    assert workflow_mocks["create_checkpoint"].await_args.kwargs["step_name"] == "AD sync done"
    workflow_mocks["cancel_checkpoint"].assert_awaited_once_with(51)


@pytest.mark.anyio
async def test_held_failed_webhook_fails_the_webhook_step(monkeypatch, workflow_mocks):
    workflow_mocks["latest_checkpoint"].return_value = {
        "id": 51,
        "status": "confirmed",
        "callback_payload_json": '{"outcome": "failed", "error": "No AD connectivity"}',
    }
    _use_steps(
        monkeypatch,
        [{"type": "wait_for_webhook", "name": "AD sync done", "_workflow_step_name": "AD sync done"}],
    )

    with pytest.raises(workflows.WorkflowStepError, match="No AD connectivity"):
        await _execute()


# --------------------------------------------------------------------------- #
# Webhook calls while the script runs
# --------------------------------------------------------------------------- #


@pytest.fixture
def confirm_mocks(monkeypatch):
    checkpoint = {
        "id": 51,
        "company_id": 9,
        "staff_id": 1001,
        "execution_id": 88,
        "step_name": "AD sync done",
        "webhook_post_key_hash": workflows.hash_api_key(POST_KEY),
    }
    monkeypatch.setattr(
        workflows.workflow_repo,
        "get_pending_external_checkpoint_by_webhook_id",
        AsyncMock(return_value=checkpoint),
    )
    mocks = {
        "confirm": AsyncMock(),
        "execution": AsyncMock(),
        "mark_used": AsyncMock(return_value=True),
        "resume": AsyncMock(return_value={"state": workflows.STATE_COMPLETED, "execution_id": 88}),
        "append_log": AsyncMock(),
    }
    monkeypatch.setattr(workflows.workflow_repo, "confirm_external_checkpoint", mocks["confirm"])
    monkeypatch.setattr(workflows.workflow_repo, "get_execution_by_id", mocks["execution"])
    monkeypatch.setattr(workflows.workflow_repo, "mark_external_checkpoint_used", mocks["mark_used"])
    monkeypatch.setattr(workflows.workflow_repo, "append_step_log", mocks["append_log"])
    monkeypatch.setattr(
        workflows.workflow_repo,
        "list_step_logs_for_execution_ids",
        AsyncMock(return_value={88: []}),
    )
    monkeypatch.setattr(workflows.audit_service, "log_action", AsyncMock())
    monkeypatch.setattr(
        workflows, "resume_staff_onboarding_workflow_after_external_confirmation", mocks["resume"]
    )
    return mocks


async def _call_webhook():
    return await workflows.confirm_webhook_checkpoint_and_resume(
        webhook_public_id="wh",
        post_key=POST_KEY,
        source="dc-script",
        callback_payload=None,
        staff_id=1001,
    )


@pytest.mark.anyio
async def test_webhook_called_while_script_runs_is_held(confirm_mocks):
    confirm_mocks["execution"].return_value = {
        "id": 88,
        "state": workflows.STATE_WAITING_EXTERNAL,
        "current_step": "0:Create AD account",
    }

    result = await _call_webhook()

    assert result["state"] == "held"
    confirm_mocks["confirm"].assert_awaited_once()
    confirm_mocks["mark_used"].assert_not_awaited()
    confirm_mocks["resume"].assert_not_awaited()
    confirm_mocks["append_log"].assert_not_awaited()


@pytest.mark.anyio
async def test_webhook_called_while_workflow_is_running_other_steps_is_held(confirm_mocks):
    confirm_mocks["execution"].return_value = {
        "id": 88,
        "state": workflows.STATE_PROVISIONING,
        "current_step": "1:Email",
    }

    result = await _call_webhook()

    assert result["state"] == "held"
    confirm_mocks["resume"].assert_not_awaited()


@pytest.mark.anyio
async def test_webhook_resumes_when_paused_on_its_step(confirm_mocks):
    confirm_mocks["execution"].return_value = {
        "id": 88,
        "state": workflows.STATE_WAITING_EXTERNAL,
        "current_step": "2:AD sync done",
    }

    result = await _call_webhook()

    assert result["state"] == workflows.STATE_COMPLETED
    confirm_mocks["mark_used"].assert_awaited_once_with(51)
    assert confirm_mocks["append_log"].await_args.kwargs["step_name"] == "AD sync done"
    confirm_mocks["resume"].assert_awaited_once()


@pytest.mark.anyio
async def test_webhook_does_not_resume_twice_when_already_claimed(confirm_mocks):
    confirm_mocks["execution"].return_value = {
        "id": 88,
        "state": workflows.STATE_WAITING_EXTERNAL,
        "current_step": "2:AD sync done",
    }
    confirm_mocks["mark_used"].return_value = False

    result = await _call_webhook()

    assert result["state"] == "held"
    confirm_mocks["resume"].assert_not_awaited()


# --------------------------------------------------------------------------- #
# Scheduler runner
# --------------------------------------------------------------------------- #


@pytest.mark.anyio
async def test_runner_resumes_only_workflows_still_paused_on_the_script(monkeypatch):
    monkeypatch.setattr(
        workflows.workflow_repo,
        "list_due_script_step_runs",
        AsyncMock(
            return_value=[
                {"execution_id": 88, "company_id": 9, "staff_id": 1001, "step_name": "Create AD account",
                 "execution_current_step": "0:Create AD account"},
                {"execution_id": 89, "company_id": 9, "staff_id": 1002, "step_name": "Create AD account",
                 "execution_current_step": "2:AD sync done"},
            ]
        ),
    )
    resume = AsyncMock(return_value={"state": workflows.STATE_COMPLETED})
    monkeypatch.setattr(
        workflows, "resume_staff_onboarding_workflow_after_external_confirmation", resume
    )

    result = await workflows.process_waiting_script_steps()

    assert result == {"resumed": 1, "skipped": 0}
    assert resume.await_args.kwargs["execution_id"] == 88


# --------------------------------------------------------------------------- #
# Designer and migration
# --------------------------------------------------------------------------- #


def test_catalogs_offer_run_script_in_rmm_category():
    for catalog in (staff_handlers._ONBOARDING_STEP_CATALOG, staff_handlers._OFFBOARDING_STEP_CATALOG):
        entry = {step["type"]: step for step in staff_handlers._designer_step_catalog(catalog)}[
            "run_rmm_script"
        ]
        assert entry["name"] == "Run Script"
        assert entry["category"] == "rmm"
    schema = staff_handlers._designer_step_form_schema()["run_rmm_script"]
    widgets = {field["name"]: field.get("widget") for field in schema["fields"]}
    assert widgets["success_exit_codes"] == "tags"
    assert widgets["script_values_json"] == "mapping"


@pytest.mark.anyio
async def test_designer_lists_company_scripts_and_devices(monkeypatch):
    monkeypatch.setattr(
        scripts.rmm_repo,
        "list_scripts",
        AsyncMock(return_value=[
            {"id": 5, "name": "Create AD user", "company_id": None, "folder": "Common"},
            {"id": 6, "name": "Map drives", "company_id": 9, "folder": "Acme"},
        ]),
    )
    monkeypatch.setattr(
        scripts.rmm_repo,
        "list_company_agents",
        AsyncMock(return_value=[
            {"asset_id": 42, "asset_name": "DC01", "os": "windows"},
            {"asset_id": 42, "asset_name": "DC01", "os": "windows"},
            {"asset_id": None, "hostname": "orphan"},
        ]),
    )
    schema = staff_handlers._designer_step_form_schema()

    await staff_handlers._add_rmm_script_step_choices(schema, 9)

    fields = {field["name"]: field for field in schema["run_rmm_script"]["fields"]}
    assert [option["value"] for option in fields["script_id"]["options"]] == ["", "5", "6"]
    assert fields["script_id"]["options"][1]["label"] == "Create AD user (Common)"
    assert fields["asset_id"]["options"] == [
        {"value": "", "label": "Choose a device…"},
        {"value": "42", "label": "DC01 (windows)"},
    ]


def test_migration_creates_script_wait_table_and_checkpoint_step_name():
    sql = (Path(__file__).resolve().parents[1] / "migrations" / "647_staff_workflow_rmm_script_steps.sql").read_text()

    assert sql.startswith("-- phase: expand")
    assert "CREATE TABLE IF NOT EXISTS staff_workflow_script_runs" in sql
    assert "uq_staff_workflow_script_runs_step" in sql
    assert "ADD COLUMN IF NOT EXISTS step_name" in sql


# --------------------------------------------------------------------------- #
# Queueing the RMM run
# --------------------------------------------------------------------------- #


@pytest.fixture
def queue_mocks(monkeypatch):
    from app.services import rmm_scripts, rmm_ticket_scripts

    script = {"id": 5, "name": "Create AD user", "default_timeout_seconds": 300}
    mocks = {
        "find": AsyncMock(return_value=script),
        "asset": AsyncMock(return_value={"id": 42, "company_id": 9, "name": "DC01"}),
        "agent": AsyncMock(return_value={"id": 77, "os": "windows"}),
        "queue": AsyncMock(return_value=701),
        "attempt": AsyncMock(),
    }
    monkeypatch.setattr(rmm_ticket_scripts, "find_script", mocks["find"])
    monkeypatch.setattr(rmm_ticket_scripts, "submitted_values", lambda _s, values: dict(values))
    monkeypatch.setattr(rmm_scripts, "validate_entries", lambda _s, values: dict(values))
    monkeypatch.setattr(rmm_scripts, "stored_inputs", lambda _s, _e: [])
    monkeypatch.setattr(rmm_scripts, "queue_for_agent", mocks["queue"])
    monkeypatch.setattr(scripts.assets_repo, "get_asset_by_id", mocks["asset"])
    monkeypatch.setattr(scripts.rmm_repo, "get_asset_agent", mocks["agent"])
    monkeypatch.setattr(scripts.workflow_repo, "record_script_step_attempt", mocks["attempt"])
    return mocks


@pytest.mark.anyio
async def test_queue_run_queues_on_the_chosen_device_as_a_workflow_run(queue_mocks):
    config = scripts.parse_config(_step(script_values_json={"Username": "jstarter"}))

    result = await scripts._queue_run(record=_record(), config=config, company_id=9)

    assert result == {"state": "waiting", "run_id": 701, "message": "Waiting for Create AD user to finish on DC01"}
    kwargs = queue_mocks["queue"].await_args.kwargs
    assert kwargs["run_source"] == "staff_workflow"
    assert kwargs["agent"]["asset_id"] == 42 and kwargs["agent"]["company_id"] == 9
    assert kwargs["entries"] == {"Username": "jstarter"}
    queue_mocks["attempt"].assert_awaited_once_with(3, run_id=701)


@pytest.mark.anyio
async def test_queue_run_refuses_another_companys_device(queue_mocks):
    queue_mocks["asset"].return_value = {"id": 42, "company_id": 10, "name": "DC01"}

    with pytest.raises(scripts.ScriptStepFailed, match="not found for this company"):
        await scripts._queue_run(record=_record(), config=scripts.parse_config(_step()), company_id=9)

    queue_mocks["queue"].assert_not_awaited()


@pytest.mark.anyio
async def test_queue_run_needs_the_rmm_agent(queue_mocks):
    queue_mocks["agent"].return_value = None

    with pytest.raises(scripts.ScriptStepFailed, match="RMM agent"):
        await scripts._queue_run(record=_record(), config=scripts.parse_config(_step()), company_id=9)


@pytest.mark.anyio
async def test_queue_run_reports_a_missing_script(queue_mocks):
    queue_mocks["find"].return_value = None

    with pytest.raises(scripts.ScriptStepFailed, match="Sync scripts"):
        await scripts._queue_run(record=_record(), config=scripts.parse_config(_step()), company_id=9)
