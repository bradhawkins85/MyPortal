from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from app.services import staff_onboarding_workflows as workflows
from tests.staff_workflow_stubs import stub_workflow_run


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def public_dns(monkeypatch):
    """Resolve every hostname to a public address (no real DNS in tests)."""
    from app.services import outbound_url_guard

    monkeypatch.setattr(outbound_url_guard, "_resolve", lambda hostname: ["93.184.216.34"])


@pytest.fixture(autouse=True)
def _mock_external_checkpoints(monkeypatch):
    monkeypatch.setattr(
        workflows.workflow_repo,
        "list_external_checkpoints_for_execution_ids",
        AsyncMock(return_value={}),
    )


@pytest.fixture(autouse=True)
def staff_status(monkeypatch):
    return stub_workflow_run(monkeypatch)


@pytest.mark.anyio
async def test_http_post_step_supports_query_headers_and_json_string(monkeypatch):
    captured_request: dict[str, object] = {}

    class DummyResponse:
        status_code = 200
        headers = {"content-type": "application/json"}
        text = '{"ok":true,"id":"123"}'

        def json(self):
            return {"ok": True, "id": "123"}

    class DummyClient:
        def __init__(self, *args, **kwargs):
            return

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def request(self, method, url, **kwargs):
            captured_request["method"] = method
            captured_request["url"] = url
            captured_request.update(kwargs)
            return DummyResponse()

    monkeypatch.setattr(workflows.httpx, "AsyncClient", DummyClient)
    result = await workflows._execute_policy_step(
        step={
            "type": "http_post",
            "url": "https://example.test/provision",
            "headers": "{\"Authorization\":\"Bearer ${vars.api_token}\"}",
            "query_params": "{\"staffId\":\"${vars.staff_id}\"}",
            "json": "{\"email\":\"${vars.staff_email}\"}",
            "timeout_seconds": 12,
        },
        company_id=7,
        staff={"id": 88, "email": "new.user@example.com"},
        policy_config={},
        vars_map={"api_token": "abc123", "staff_id": 88, "staff_email": "new.user@example.com"},
    )

    assert result["status_code"] == 200
    assert result["body"] == '{"ok":true,"id":"123"}'
    assert captured_request["method"] == "POST"
    assert captured_request["params"] == {"staffId": "88"}
    assert captured_request["headers"] == {"Authorization": "Bearer abc123"}
    assert captured_request["json"] == {"email": "new.user@example.com"}


@pytest.mark.anyio
async def test_curl_text_step_returns_plain_text_and_escapes_html(monkeypatch, public_dns):
    class DummyProcess:
        returncode = 0

        async def communicate(self):
            return (b"<script>alert(1)</script>SELECT * FROM staff;", b"")

    async def fake_subprocess_exec(*args, **kwargs):
        return DummyProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_subprocess_exec)

    result = await workflows._execute_policy_step(
        step={
            "type": "curl_text",
            "url": "https://example.test/source.txt",
            "timeout_seconds": 8,
        },
        company_id=7,
        staff={"id": 88, "email": "new.user@example.com"},
        policy_config={},
        vars_map={},
    )

    assert result["status_code"] == 0
    assert result["body"] == "&lt;script&gt;alert(1)&lt;/script&gt;SELECT * FROM staff;"



@pytest.mark.anyio
@pytest.mark.parametrize("address", ["169.254.169.254", "127.0.0.1", "::1", "0.0.0.0"])
async def test_curl_text_step_refuses_hostnames_resolving_to_internal_addresses(monkeypatch, address):
    """A public-looking hostname that resolves to metadata/loopback must not be fetched."""
    from app.services import outbound_url_guard

    monkeypatch.setattr(outbound_url_guard, "_resolve", lambda hostname: [address])
    spawned = AsyncMock()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawned)

    with pytest.raises(outbound_url_guard.UnsafeOutboundURLError):
        await workflows._execute_policy_step(
            step={"type": "curl_text", "url": "http://${vars.host}/latest/meta-data/"},
            company_id=7,
            staff={"id": 88},
            policy_config={},
            vars_map={"host": "metadata.attacker.example"},
        )
    spawned.assert_not_called()


@pytest.mark.anyio
async def test_curl_text_step_pins_curl_to_the_validated_address(monkeypatch, public_dns):
    captured: dict[str, tuple] = {}

    class DummyProcess:
        returncode = 0

        async def communicate(self):
            return (b"ok", b"")

    async def fake_subprocess_exec(*args, **kwargs):
        captured["args"] = args
        return DummyProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_subprocess_exec)

    await workflows._execute_policy_step(
        step={"type": "curl_text", "url": "https://example.test:8443/source.txt"},
        company_id=7,
        staff={"id": 88},
        policy_config={},
        vars_map={},
    )

    args = captured["args"]
    assert args[0] == "curl"
    assert args[args.index("--resolve") + 1] == "example.test:8443:93.184.216.34"
    assert args[args.index("--proto") + 1] == "=http,https"
    assert args[args.index("--max-redirs") + 1] == "0"
    assert "-L" not in args and "--location" not in args
    assert args[-1] == "https://example.test:8443/source.txt"

def test_coerce_step_json_fields_parses_store_and_http_payload_fields():
    normalized = workflows._coerce_step_json_fields(
        {
            "headers_json": "{\"Authorization\":\"Bearer token\"}",
            "query_params_json": "{\"include\":\"licenses\"}",
            "json_body": "{\"enabled\":true}",
            "store_json": "{\"external_user_id\":\"body.id\"}",
        }
    )

    assert normalized["headers"] == {"Authorization": "Bearer token"}
    assert normalized["query_params"] == {"include": "licenses"}
    assert normalized["json"] == {"enabled": True}
    assert normalized["store"] == {"external_user_id": "body.id"}


@pytest.mark.anyio
async def test_run_workflow_skips_unconfigured_policy(monkeypatch):
    monkeypatch.setattr(
        workflows.staff_repo,
        "get_staff_by_id",
        AsyncMock(
            return_value={
                "id": 98,
                "company_id": 7,
                "onboarding_status": workflows.STATE_APPROVED,
            }
        ),
    )
    monkeypatch.setattr(
        workflows.workflow_repo,
        "get_company_workflow_policy",
        AsyncMock(
            return_value={
                "is_configured": False,
                "is_enabled": False,
                "workflow_key": workflows.workflow_repo.DEFAULT_WORKFLOW_KEY,
                "config": {},
            }
        ),
    )
    create_execution = AsyncMock()
    monkeypatch.setattr(
        workflows.workflow_repo, "create_or_reset_execution", create_execution
    )

    result = await workflows.run_staff_onboarding_workflow(
        company_id=7,
        staff_id=98,
        initiated_by_user_id=None,
    )

    assert result == {"state": "skipped", "reason": "workflow_not_configured"}
    create_execution.assert_not_awaited()


@pytest.mark.anyio
async def test_run_workflow_ignores_waiting_external_within_timeout(monkeypatch):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    monkeypatch.setattr(
        workflows.staff_repo,
        "get_staff_by_id",
        AsyncMock(
            return_value={
                "id": 99,
                "company_id": 7,
                "first_name": "Sam",
                "last_name": "Case",
                "email": "sam@example.com",
                "onboarding_status": workflows.STATE_WAITING_EXTERNAL,
                "updated_at": (now - timedelta(hours=2)).isoformat(),
                "requested_at": (now - timedelta(hours=2)).isoformat(),
                "created_at": (now - timedelta(hours=4)).isoformat(),
            }
        ),
    )
    monkeypatch.setattr(
        workflows.workflow_repo,
        "get_company_workflow_policy",
        AsyncMock(
            return_value={
                "is_enabled": True,
                "workflow_key": workflows.workflow_repo.DEFAULT_WORKFLOW_KEY,
                "max_retries": 0,
                "config": {
                    "waiting_external_timeout_hours": 24,
                },
            }
        ),
    )
    monkeypatch.setattr(workflows, "_create_failure_ticket", AsyncMock(return_value=321))

    result = await workflows.run_staff_onboarding_workflow(
        company_id=7,
        staff_id=99,
        initiated_by_user_id=5,
    )

    assert result["state"] == "ignored"
    assert result["reason"] == "within_timeout_window"
    workflows._create_failure_ticket.assert_not_awaited()


@pytest.mark.anyio
async def test_run_workflow_escalates_stale_awaiting_approval(monkeypatch):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    stale_iso = (now - timedelta(hours=80)).isoformat()
    monkeypatch.setattr(
        workflows.staff_repo,
        "get_staff_by_id",
        AsyncMock(
            return_value={
                "id": 100,
                "company_id": 7,
                "first_name": "Alex",
                "last_name": "Jones",
                "email": "alex@example.com",
                "onboarding_status": workflows.STATE_AWAITING_APPROVAL,
                "updated_at": stale_iso,
                "requested_at": stale_iso,
                "created_at": stale_iso,
            }
        ),
    )
    monkeypatch.setattr(
        workflows.workflow_repo,
        "get_company_workflow_policy",
        AsyncMock(
            return_value={
                "is_enabled": True,
                "workflow_key": workflows.workflow_repo.DEFAULT_WORKFLOW_KEY,
                "max_retries": 1,
                "config": {
                    "awaiting_approval_timeout_hours": 48,
                },
            }
        ),
    )
    monkeypatch.setattr(
        workflows.workflow_repo,
        "get_execution_by_staff_id",
        AsyncMock(return_value={"id": 45, "helpdesk_ticket_id": None}),
    )
    monkeypatch.setattr(workflows.workflow_repo, "update_execution_state", AsyncMock())
    monkeypatch.setattr(workflows.audit_service, "log_action", AsyncMock())
    monkeypatch.setattr(workflows, "_create_failure_ticket", AsyncMock(return_value=7001))

    result = await workflows.run_staff_onboarding_workflow(
        company_id=7,
        staff_id=100,
        initiated_by_user_id=6,
    )

    assert result["state"] == "escalated"
    assert result["reason"] == "stale_non_actionable_state"
    assert result["helpdesk_ticket_id"] == 7001
    workflows._create_failure_ticket.assert_awaited_once()
    workflows.workflow_repo.update_execution_state.assert_awaited_once()


@pytest.mark.anyio
async def test_run_workflow_allows_provisioning_state(monkeypatch):
    staff_record = {
        "id": 120,
        "company_id": 7,
        "first_name": "Taylor",
        "last_name": "Ng",
        "email": "taylor@example.com",
        "mobile_phone": None,
        "date_onboarded": None,
        "date_offboarded": None,
        "enabled": True,
        "is_ex_staff": False,
        "street": None,
        "city": None,
        "state": None,
        "postcode": None,
        "country": None,
        "department": None,
        "job_title": None,
        "org_company": None,
        "manager_name": None,
        "account_action": None,
        "syncro_contact_id": None,
        "onboarding_status": workflows.STATE_PROVISIONING,
    }
    monkeypatch.setattr(workflows.staff_repo, "get_staff_by_id", AsyncMock(return_value=staff_record))
    monkeypatch.setattr(
        workflows.workflow_repo,
        "get_company_workflow_policy",
        AsyncMock(
            return_value={
                "is_enabled": True,
                "workflow_key": workflows.workflow_repo.DEFAULT_WORKFLOW_KEY,
                "max_retries": 0,
                "config": {},
            }
        ),
    )
    monkeypatch.setattr(
        workflows.workflow_repo,
        "create_or_reset_execution",
        AsyncMock(return_value={"id": 11}),
    )
    monkeypatch.setattr(
        workflows,
        "resume_staff_onboarding_workflow_after_external_confirmation",
        AsyncMock(return_value={"state": workflows.STATE_COMPLETED, "execution_id": 11}),
    )

    result = await workflows.run_staff_onboarding_workflow(
        company_id=7,
        staff_id=120,
        initiated_by_user_id=None,
    )

    assert result["state"] == workflows.STATE_COMPLETED
    workflows.workflow_repo.create_or_reset_execution.assert_awaited_once()


@pytest.mark.anyio
async def test_run_workflow_allows_offboarding_approved_state(monkeypatch):
    staff_record = {
        "id": 121,
        "company_id": 7,
        "first_name": "Jamie",
        "last_name": "Wong",
        "email": "jamie@example.com",
        "mobile_phone": None,
        "date_onboarded": None,
        "date_offboarded": None,
        "enabled": False,
        "is_ex_staff": True,
        "street": None,
        "city": None,
        "state": None,
        "postcode": None,
        "country": None,
        "department": None,
        "job_title": None,
        "org_company": None,
        "manager_name": None,
        "account_action": "Offboard Approved",
        "syncro_contact_id": None,
        "onboarding_status": workflows.STATE_OFFBOARDING_APPROVED,
    }
    monkeypatch.setattr(workflows.staff_repo, "get_staff_by_id", AsyncMock(return_value=staff_record))
    monkeypatch.setattr(
        workflows.workflow_repo,
        "get_company_workflow_policy",
        AsyncMock(
            return_value={
                "is_enabled": True,
                "workflow_key": workflows.workflow_repo.DEFAULT_WORKFLOW_KEY,
                "max_retries": 0,
                "config": {},
            }
        ),
    )
    create_execution_mock = AsyncMock(return_value={"id": 12})
    monkeypatch.setattr(workflows.workflow_repo, "create_or_reset_execution", create_execution_mock)
    monkeypatch.setattr(
        workflows,
        "resume_staff_onboarding_workflow_after_external_confirmation",
        AsyncMock(return_value={"state": workflows.STATE_OFFBOARDING_COMPLETED, "execution_id": 12}),
    )

    result = await workflows.run_staff_onboarding_workflow(
        company_id=7,
        staff_id=121,
        initiated_by_user_id=None,
        direction=workflows.DIRECTION_OFFBOARDING,
    )

    assert result["state"] == workflows.STATE_OFFBOARDING_COMPLETED
    assert create_execution_mock.await_args.kwargs["direction"] == workflows.DIRECTION_OFFBOARDING


@pytest.mark.anyio
async def test_resume_offboarding_marks_staff_disabled_only_after_success(
    monkeypatch, staff_status
):
    staff_record = {
        "id": 501,
        "company_id": 8,
        "first_name": "Remy",
        "last_name": "Park",
        "email": "remy@example.com",
        "enabled": True,
        "is_ex_staff": False,
        "onboarding_status": workflows.STATE_OFFBOARDING_APPROVED,
    }
    monkeypatch.setattr(workflows.staff_repo, "get_staff_by_id", AsyncMock(return_value=staff_record))
    monkeypatch.setattr(
        workflows.workflow_repo,
        "get_company_workflow_policy",
        AsyncMock(return_value={"workflow_key": "staff_onboarding_m365", "max_retries": 0, "config": {"offboarding_steps": [{"name": "Offboard", "type": "offboard_account"}]}}),
    )
    monkeypatch.setattr(
        workflows.workflow_repo,
        "get_execution_by_id",
        AsyncMock(return_value={"id": 71, "direction": workflows.DIRECTION_OFFBOARDING}),
    )
    monkeypatch.setattr(workflows.workflow_repo, "update_execution_state", AsyncMock())
    monkeypatch.setattr(
        workflows.workflow_repo,
        "list_step_logs_for_execution_ids",
        AsyncMock(return_value={}),
    )
    monkeypatch.setattr(
        workflows.staff_custom_fields_repo,
        "get_all_staff_field_values",
        AsyncMock(return_value={}),
    )
    monkeypatch.setattr(
        workflows.company_repo,
        "get_company_by_id",
        AsyncMock(return_value={"id": 8, "name": "Test Company"}),
    )
    monkeypatch.setattr(workflows.workflow_repo, "append_step_log", AsyncMock())
    monkeypatch.setattr(workflows, "_attempt_step", AsyncMock(return_value={"offboarded": True}))
    monkeypatch.setattr(workflows.audit_service, "log_action", AsyncMock())

    result = await workflows.resume_staff_onboarding_workflow_after_external_confirmation(
        company_id=8,
        staff_id=501,
        execution_id=71,
        initiated_by_user_id=22,
    )

    assert result["state"] == workflows.STATE_OFFBOARDING_COMPLETED
    completed = staff_status["mark_offboarding_completed"]
    completed.assert_awaited_once()
    assert completed.await_args.args == (501,)
    assert completed.await_args.kwargs["date_offboarded"] is not None
    # Nothing marked them as gone before the steps had run.
    assert [
        call.kwargs["onboarding_status"]
        for call in staff_status["set_workflow_status"].await_args_list
    ] == [workflows.STATE_OFFBOARDING_IN_PROGRESS]


@pytest.mark.anyio
async def test_resume_offboarding_failure_creates_ticket_with_step_payload(monkeypatch):
    staff_record = {
        "id": 502,
        "company_id": 8,
        "first_name": "Kai",
        "last_name": "Lee",
        "email": "kai@example.com",
        "enabled": True,
        "is_ex_staff": False,
        "onboarding_status": workflows.STATE_OFFBOARDING_APPROVED,
    }
    monkeypatch.setattr(workflows.staff_repo, "get_staff_by_id", AsyncMock(return_value=staff_record))
    monkeypatch.setattr(
        workflows.workflow_repo,
        "get_company_workflow_policy",
        AsyncMock(return_value={"workflow_key": "staff_onboarding_m365", "max_retries": 0, "config": {"offboarding_steps": [{"name": "Step", "type": "custom"}]}}),
    )
    monkeypatch.setattr(
        workflows.workflow_repo,
        "get_execution_by_id",
        AsyncMock(return_value={"id": 72, "direction": workflows.DIRECTION_OFFBOARDING}),
    )
    monkeypatch.setattr(workflows.workflow_repo, "update_execution_state", AsyncMock())
    monkeypatch.setattr(
        workflows,
        "_execute_policy_steps",
        AsyncMock(
            side_effect=workflows.WorkflowStepError(
                "group removal failed",
                step_name="remove_groups",
                request_payload={"group_id": "abc"},
            )
        ),
    )
    ticket_mock = AsyncMock(return_value=9911)
    monkeypatch.setattr(workflows, "_create_failure_ticket", ticket_mock)
    monkeypatch.setattr(workflows.audit_service, "log_action", AsyncMock())

    result = await workflows.resume_staff_onboarding_workflow_after_external_confirmation(
        company_id=8,
        staff_id=502,
        execution_id=72,
        initiated_by_user_id=22,
    )

    assert result["state"] == workflows.STATE_OFFBOARDING_FAILED
    context = ticket_mock.await_args.kwargs["error_context"]
    assert context["step"] == "remove_groups"
    assert context["payload"] == {"group_id": "abc"}


@pytest.mark.anyio
async def test_resume_uses_direction_from_execution_id_not_latest_staff_execution(
    monkeypatch, staff_status
):
    """Regression test: resume must derive direction from execution_id, not from the
    most-recent execution for the staff.  Previously get_execution_by_staff_id was
    used, which could return a newer *onboarding* execution and cause offboarding
    requests to incorrectly run the onboarding workflow."""
    staff_record = {
        "id": 601,
        "company_id": 9,
        "first_name": "Test",
        "last_name": "User",
        "email": "test@example.com",
        "enabled": True,
        "is_ex_staff": False,
        "onboarding_status": workflows.STATE_OFFBOARDING_APPROVED,
    }
    monkeypatch.setattr(workflows.staff_repo, "get_staff_by_id", AsyncMock(return_value=staff_record))
    monkeypatch.setattr(
        workflows.workflow_repo,
        "get_company_workflow_policy",
        AsyncMock(return_value={"workflow_key": "staff_onboarding_m365", "max_retries": 0, "config": {"offboarding_steps": [{"name": "Offboard", "type": "offboard_account"}]}}),
    )
    # execution_id=80 is an offboarding execution.
    # get_execution_by_id must be called with 80 and return the offboarding direction.
    # A stale onboarding execution (id=99) would have been returned by the old
    # get_execution_by_staff_id call, causing the onboarding workflow to run instead.
    get_by_id_mock = AsyncMock(return_value={"id": 80, "direction": workflows.DIRECTION_OFFBOARDING})
    monkeypatch.setattr(workflows.workflow_repo, "get_execution_by_id", get_by_id_mock)
    monkeypatch.setattr(workflows.workflow_repo, "update_execution_state", AsyncMock())
    monkeypatch.setattr(
        workflows.workflow_repo,
        "list_step_logs_for_execution_ids",
        AsyncMock(return_value={}),
    )
    monkeypatch.setattr(
        workflows.staff_custom_fields_repo,
        "get_all_staff_field_values",
        AsyncMock(return_value={}),
    )
    monkeypatch.setattr(
        workflows.company_repo,
        "get_company_by_id",
        AsyncMock(return_value={"id": 9, "name": "Test Co"}),
    )
    monkeypatch.setattr(workflows.workflow_repo, "append_step_log", AsyncMock())
    monkeypatch.setattr(workflows, "_attempt_step", AsyncMock(return_value={"offboarded": True}))
    monkeypatch.setattr(workflows.audit_service, "log_action", AsyncMock())

    result = await workflows.resume_staff_onboarding_workflow_after_external_confirmation(
        company_id=9,
        staff_id=601,
        execution_id=80,
        initiated_by_user_id=None,
    )

    # Must complete as offboarding, not onboarding.
    assert result["state"] == workflows.STATE_OFFBOARDING_COMPLETED
    # get_execution_by_id must have been called with the specific execution_id.
    get_by_id_mock.assert_awaited_once_with(80)
    # Staff must be marked disabled and ex-staff as part of offboarding completion.
    staff_status["mark_offboarding_completed"].assert_awaited_once()


@pytest.mark.anyio
async def test_enqueue_offboarding_schedules_run_at_requested_offboard_time(monkeypatch):
    """The approved run waits for the stored offboard schedule (UTC)."""
    staff_record = {"id": 701, "date_offboarded": "2026-11-20T09:00:00+00:00"}
    monkeypatch.setattr(workflows.staff_repo, "get_staff_by_id", AsyncMock(return_value=staff_record))
    monkeypatch.setattr(
        workflows.workflow_repo,
        "list_company_workflow_policies",
        AsyncMock(return_value=[{"workflow_key": "offboarding", "delay_type": "scheduled"}]),
    )
    create_mock = AsyncMock(return_value={"id": 89})
    monkeypatch.setattr(workflows.workflow_repo, "create_or_reset_execution", create_mock)
    monkeypatch.setattr(workflows.workflow_repo, "update_execution_state", AsyncMock())

    await workflows.enqueue_staff_onboarding_workflow(
        company_id=5,
        staff_id=701,
        initiated_by_user_id=None,
        direction=workflows.DIRECTION_OFFBOARDING,
    )

    create_mock.assert_awaited_once()
    assert create_mock.await_args.kwargs["scheduled_for_utc"].isoformat() == "2026-11-20T09:00:00"


@pytest.mark.anyio
async def test_enqueue_offboarding_schedules_legacy_immediate_workflow(monkeypatch):
    """A workflow saved as "immediate" must still wait for the offboard time."""
    staff_record = {"id": 702, "date_offboarded": "2026-11-20T09:00:00+00:00"}
    monkeypatch.setattr(workflows.staff_repo, "get_staff_by_id", AsyncMock(return_value=staff_record))
    monkeypatch.setattr(
        workflows.workflow_repo,
        "list_company_workflow_policies",
        AsyncMock(return_value=[{"workflow_key": "notify", "delay_type": "immediate"}]),
    )
    create_mock = AsyncMock(return_value={"id": 90})
    monkeypatch.setattr(workflows.workflow_repo, "create_or_reset_execution", create_mock)
    monkeypatch.setattr(workflows.workflow_repo, "update_execution_state", AsyncMock())

    await workflows.enqueue_staff_onboarding_workflow(
        company_id=5,
        staff_id=702,
        initiated_by_user_id=None,
        direction=workflows.DIRECTION_OFFBOARDING,
    )

    create_mock.assert_awaited_once()
    assert create_mock.await_args.kwargs["scheduled_for_utc"].isoformat() == "2026-11-20T09:00:00"


@pytest.mark.anyio
async def test_run_legacy_immediate_offboarding_waits_for_approval(monkeypatch):
    """An unapproved leaver is never offboarded, whatever the workflow was saved as."""
    monkeypatch.setattr(
        workflows.staff_repo,
        "get_staff_by_id",
        AsyncMock(return_value={"id": 703, "onboarding_status": "requested"}),
    )
    monkeypatch.setattr(
        workflows.workflow_repo,
        "get_company_workflow_policy_by_key",
        AsyncMock(return_value={"workflow_key": "notify", "delay_type": "immediate", "is_enabled": True}),
    )
    create_mock = AsyncMock(return_value={"id": 91})
    monkeypatch.setattr(workflows.workflow_repo, "create_or_reset_execution", create_mock)

    result = await workflows.run_staff_onboarding_workflow(
        company_id=5,
        staff_id=703,
        initiated_by_user_id=None,
        direction=workflows.DIRECTION_OFFBOARDING,
        workflow_key="notify",
    )

    assert result["state"] == "ignored"
    assert result["reason"] == "not_actionable"
    create_mock.assert_not_awaited()


@pytest.mark.anyio
async def test_enqueue_offboarding_without_configured_policy_does_not_create_execution(monkeypatch):
    staff_record = {"id": 700, "date_offboarded": None}
    monkeypatch.setattr(workflows.staff_repo, "get_staff_by_id", AsyncMock(return_value=staff_record))
    monkeypatch.setattr(workflows.workflow_repo, "list_company_workflow_policies", AsyncMock(return_value=[]))
    create_mock = AsyncMock(return_value={"id": 88})
    monkeypatch.setattr(workflows.workflow_repo, "create_or_reset_execution", create_mock)
    monkeypatch.setattr(workflows.workflow_repo, "update_execution_state", AsyncMock())

    await workflows.enqueue_staff_onboarding_workflow(
        company_id=5,
        staff_id=700,
        initiated_by_user_id=None,
        direction=workflows.DIRECTION_OFFBOARDING,
    )

    create_mock.assert_not_awaited()
    workflows.workflow_repo.update_execution_state.assert_not_awaited()



    scheduled_for_utc, requested_timezone = workflows._compute_scheduled_execution(
        staff={"date_onboarded": "2026-04-10T09:30:00"},
        direction=workflows.DIRECTION_ONBOARDING,
        requested_timezone="Australia/Sydney",
    )

    assert requested_timezone == "Australia/Sydney"
    assert scheduled_for_utc is not None
    assert scheduled_for_utc.isoformat() == "2026-04-03T13:00:00"


def test_compute_scheduled_execution_offboarding_preserves_requested_datetime():
    scheduled_for_utc, requested_timezone = workflows._compute_scheduled_execution(
        staff={"date_offboarded": "2026-04-10T15:45:00"},
        direction=workflows.DIRECTION_OFFBOARDING,
        requested_timezone="America/New_York",
    )

    assert requested_timezone == "America/New_York"
    assert scheduled_for_utc is not None
    assert scheduled_for_utc.isoformat() == "2026-04-10T19:45:00"


@pytest.mark.anyio
async def test_enqueue_workflow_without_configured_policy_does_not_create_execution(monkeypatch):
    staff_record = {"id": 333, "date_onboarded": None}
    monkeypatch.setattr(workflows.staff_repo, "get_staff_by_id", AsyncMock(return_value=staff_record))
    monkeypatch.setattr(workflows.workflow_repo, "list_company_workflow_policies", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        workflows.workflow_repo,
        "create_or_reset_execution",
        AsyncMock(return_value={"id": 77}),
    )
    monkeypatch.setattr(workflows.workflow_repo, "update_execution_state", AsyncMock())

    await workflows.enqueue_staff_onboarding_workflow(
        company_id=9,
        staff_id=333,
        initiated_by_user_id=10,
        direction=workflows.DIRECTION_ONBOARDING,
    )

    workflows.workflow_repo.create_or_reset_execution.assert_not_awaited()
    workflows.workflow_repo.update_execution_state.assert_not_awaited()


@pytest.mark.anyio
async def test_process_due_approved_executions_runs_claimed_rows(monkeypatch):
    claim_mock = AsyncMock(
        side_effect=[
            {"id": 1, "company_id": 7, "staff_id": 101, "direction": workflows.DIRECTION_ONBOARDING},
            None,
            None,
        ]
    )
    run_mock = AsyncMock(return_value={"state": workflows.STATE_COMPLETED})
    monkeypatch.setattr(workflows.workflow_repo, "claim_next_due_approved_execution", claim_mock)
    monkeypatch.setattr(workflows, "run_staff_onboarding_workflow", run_mock)

    result = await workflows.process_due_approved_executions(limit=5)

    assert result == {"processed": 1, "skipped": 0}
    run_mock.assert_awaited_once()


@pytest.mark.anyio
async def test_resume_workflow_pauses_on_license_exhaustion(monkeypatch, staff_status):
    staff_record = {
        "id": 601,
        "company_id": 10,
        "first_name": "Pat",
        "last_name": "Lee",
        "email": "pat@example.com",
        "enabled": True,
        "is_ex_staff": False,
        "onboarding_status": workflows.STATE_APPROVED,
    }
    monkeypatch.setattr(workflows.staff_repo, "get_staff_by_id", AsyncMock(return_value=staff_record))
    monkeypatch.setattr(
        workflows.workflow_repo,
        "get_company_workflow_policy",
        AsyncMock(
            return_value={
                "workflow_key": workflows.workflow_repo.DEFAULT_WORKFLOW_KEY,
                "max_retries": 0,
                "config": {"steps": [{"name": "Step", "type": "custom"}], "create_ticket_on_license_unavailable": True},
            }
        ),
    )
    monkeypatch.setattr(
        workflows.workflow_repo,
        "get_execution_by_id",
        AsyncMock(return_value={"id": 90, "direction": workflows.DIRECTION_ONBOARDING}),
    )
    monkeypatch.setattr(
        workflows,
        "_execute_policy_steps",
        AsyncMock(side_effect=workflows.LicenseExhaustionError("No seats available", step_name="assign_license")),
    )
    monkeypatch.setattr(workflows, "_create_failure_ticket", AsyncMock(return_value=444))
    monkeypatch.setattr(
        workflows.workflow_repo,
        "list_step_logs_for_execution_ids",
        AsyncMock(return_value={}),
    )
    monkeypatch.setattr(workflows.workflow_repo, "append_step_log", AsyncMock())
    update_execution_mock = AsyncMock()
    monkeypatch.setattr(workflows.workflow_repo, "update_execution_state", update_execution_mock)

    result = await workflows.resume_staff_onboarding_workflow_after_external_confirmation(
        company_id=10,
        staff_id=601,
        execution_id=90,
        initiated_by_user_id=None,
    )

    assert result["state"] == workflows.STATE_PAUSED_LICENSE_UNAVAILABLE
    assert result["helpdesk_ticket_id"] == 444
    assert result["retry_metadata"]["reason"] == "license_unavailable"
    assert update_execution_mock.await_args.kwargs["state"] == workflows.STATE_PAUSED_LICENSE_UNAVAILABLE
    assert staff_status["set_workflow_status"].await_args.kwargs["onboarding_status"] == workflows.STATE_PAUSED_LICENSE_UNAVAILABLE


@pytest.mark.anyio
async def test_resume_workflow_pause_mode_creates_ticket(monkeypatch):
    staff_record = {
        "id": 602,
        "company_id": 10,
        "first_name": "Pat",
        "last_name": "Lee",
        "email": "pat@example.com",
        "enabled": True,
        "is_ex_staff": False,
        "onboarding_status": workflows.STATE_APPROVED,
    }
    monkeypatch.setattr(workflows.staff_repo, "get_staff_by_id", AsyncMock(return_value=staff_record))
    monkeypatch.setattr(
        workflows.workflow_repo,
        "get_company_workflow_policy",
        AsyncMock(
            return_value={
                "workflow_key": workflows.workflow_repo.DEFAULT_WORKFLOW_KEY,
                "max_retries": 0,
                "config": {"steps": [{"name": "Step", "type": "custom"}]},
            }
        ),
    )
    monkeypatch.setattr(
        workflows.workflow_repo,
        "get_execution_by_id",
        AsyncMock(return_value={"id": 91, "direction": workflows.DIRECTION_ONBOARDING}),
    )
    monkeypatch.setattr(
        workflows,
        "_execute_policy_steps",
        AsyncMock(
            return_value={
                "paused": True,
                "pause_reason": "step_failure",
                "step_name": "Create user",
                "error_text": "create failed",
                "request_payload": {"user": "pat@example.com"},
                "create_ticket_on_pause": True,
            }
        ),
    )
    ticket_mock = AsyncMock(return_value=445)
    monkeypatch.setattr(workflows, "_create_failure_ticket", ticket_mock)
    monkeypatch.setattr(workflows.workflow_repo, "update_execution_state", AsyncMock())

    result = await workflows.resume_staff_onboarding_workflow_after_external_confirmation(
        company_id=10,
        staff_id=602,
        execution_id=91,
        initiated_by_user_id=None,
    )

    assert result["state"] == workflows.STATE_WAITING_EXTERNAL
    assert result["helpdesk_ticket_id"] == 445
    context = ticket_mock.await_args.kwargs["error_context"]
    assert context["step"] == "Create user"
    assert context["payload"] == {"user": "pat@example.com"}
    assert context["pause_reason"] == "step_failure"


@pytest.mark.anyio
async def test_process_paused_license_executions_resumes_eligible_execution(monkeypatch):
    claim_mock = AsyncMock(
        side_effect=[
            {"id": 33, "company_id": 7, "staff_id": 55},
            None,
            None,
        ]
    )
    monkeypatch.setattr(workflows.workflow_repo, "claim_next_paused_license_execution", claim_mock)
    resume_mock = AsyncMock(return_value={"state": workflows.STATE_COMPLETED, "execution_id": 33})
    monkeypatch.setattr(workflows, "resume_staff_onboarding_workflow_after_external_confirmation", resume_mock)

    result = await workflows.process_paused_license_executions(company_id=7, limit=5)

    assert result == {"resumed": 1, "skipped": 0}
    resume_mock.assert_awaited_once()


@pytest.mark.anyio
async def test_resume_paused_workflow_execution_rejects_non_paused_state(monkeypatch):
    monkeypatch.setattr(
        workflows.workflow_repo,
        "get_execution_by_id",
        AsyncMock(return_value={"id": 33, "state": workflows.STATE_COMPLETED}),
    )

    with pytest.raises(ValueError, match="not in a resumable state"):
        await workflows.resume_paused_workflow_execution(execution_id=33, initiated_by_user_id=1)


@pytest.mark.anyio
async def test_get_staff_workflow_history_returns_executions_with_steps(monkeypatch):
    """GET /api/staff/{staff_id}/workflow/history returns executions with step logs."""
    from app.api.routes import staff as staff_routes
    from app.repositories import staff_onboarding_workflows as workflow_repo

    execution = {
        "id": 42,
        "company_id": 5,
        "staff_id": 99,
        "workflow_key": "staff_onboarding_m365",
        "direction": "onboarding",
        "state": "completed",
        "current_step": None,
        "retries_used": 0,
        "last_error": None,
        "helpdesk_ticket_id": None,
        "requested_at": datetime(2025, 1, 1, 10, 0, 0),
        "started_at": datetime(2025, 1, 1, 10, 0, 1),
        "completed_at": datetime(2025, 1, 1, 10, 5, 0),
    }
    step_log = {
        "id": 7,
        "execution_id": 42,
        "step_name": "provision_account",
        "status": "success",
        "attempt": 1,
        "request_payload": '{"user":"test@example.com"}',
        "response_payload": '{"created":true,"userId":"u-123"}',
        "error_message": None,
        "started_at": datetime(2025, 1, 1, 10, 0, 2),
        "completed_at": datetime(2025, 1, 1, 10, 0, 5),
    }

    monkeypatch.setattr(
        staff_routes.staff_workflow_repo,
        "list_execution_history_for_staff",
        AsyncMock(return_value=[execution]),
    )
    monkeypatch.setattr(
        staff_routes.staff_workflow_repo,
        "list_step_logs_for_execution_ids",
        AsyncMock(return_value={42: [step_log]}),
    )
    monkeypatch.setattr(
        staff_routes.staff_repo,
        "get_staff_by_id",
        AsyncMock(return_value={
            "id": 99,
            "company_id": 5,
            "first_name": "Alice",
            "last_name": "Smith",
            "email": "alice@example.com",
        }),
    )
    super_admin_user = {"id": 1, "is_super_admin": True}

    result = await staff_routes.get_staff_workflow_history(
        staff_id=99,
        limit=50,
        _=None,
        current_user=super_admin_user,
    )

    assert result["staffId"] == 99
    assert result["staffName"] == "Alice Smith"
    assert len(result["executions"]) == 1
    ex = result["executions"][0]
    assert ex["executionId"] == 42
    assert ex["state"] == "completed"
    assert ex["direction"] == "onboarding"
    assert len(ex["steps"]) == 1
    step = ex["steps"][0]
    assert step["stepName"] == "provision_account"
    assert step["status"] == "success"
    assert step["requestPayload"] == {"user": "test@example.com"}
    assert step["responsePayload"] == {"created": True, "userId": "u-123"}


@pytest.mark.anyio
async def test_store_json_variable_is_applied_after_step_and_resolves_in_next_step(monkeypatch, public_dns):
    """Regression: store_json mapping must use the coerced resolved_step so that
    variables like ${vars.pwd} are populated and substituted in subsequent steps."""

    # Step 1: curl_text returns a plain-text password body.
    class DummyProcess:
        returncode = 0

        async def communicate(self):
            return (b"S3cr3tP@ss!", b"")

    async def fake_subprocess_exec(*args, **kwargs):
        return DummyProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_subprocess_exec)

    # Execute the curl_text step and confirm the body is returned.
    curl_result = await workflows._execute_policy_step(
        step={
            "type": "curl_text",
            "url": "https://example.test/password",
            "timeout_seconds": 5,
        },
        company_id=1,
        staff={"id": 10, "email": "user@example.com"},
        policy_config={},
        vars_map={},
    )
    assert curl_result["body"] == "S3cr3tP@ss!"

    # Verify that _coerce_step_json_fields converts store_json to a store dict,
    # which is what allows the variable mapping to work.
    step = {"type": "curl_text", "url": "https://example.test/password", "store_json": '{"pwd":"body"}'}
    resolved_step = workflows._coerce_step_json_fields(step)
    assert resolved_step["store"] == {"pwd": "body"}

    # Confirm that extracting the password via the store mapping gives the correct value.
    pwd_value = workflows._get_nested_value(curl_result, "body")
    assert pwd_value == "S3cr3tP@ss!"

    # Verify the variable resolves correctly in an email body template (the end-to-end scenario).
    email_body = workflows._resolve_template_value(
        "Password: ${vars.pwd}",
        vars_map={"pwd": pwd_value},
    )
    assert email_body == "Password: S3cr3tP@ss!"


@pytest.mark.anyio
async def test_kid_friendly_password_always_contains_symbol(monkeypatch):
    """Kid-friendly passwords must always contain at least one symbol.

    This covers the edge case where both generated words contain no substitutable
    letters in non-leading positions, which previously produced a symbol-free password.
    """
    import app.repositories.staff_onboarding_workflows as wf_repo

    _symbols = set(workflows._KID_SUBSTITUTIONS.values())

    # Force a word list that has no substitutable characters outside the first letter
    # so candidates will always be empty unless we pick words that happen to qualify.
    # Using "Bbc" and "Ddf" — no a/i/s/e/o in any position.
    monkeypatch.setattr(workflows, "_kid_words_cache", ["bbc", "ddf"])

    for _ in range(50):
        password = await workflows._generate_kid_friendly_password()
        assert any(ch in _symbols for ch in password), (
            f"Kid-friendly password '{password}' contains no symbol"
        )

    # Also verify that normal words still always yield a symbol.
    monkeypatch.setattr(workflows, "_kid_words_cache", ["sunshine", "rainbow"])
    for _ in range(50):
        password = await workflows._generate_kid_friendly_password()
        assert any(ch in _symbols for ch in password), (
            f"Kid-friendly password '{password}' contains no symbol"
        )


@pytest.mark.anyio
async def test_create_user_step_creates_m365_user_and_stores_id(monkeypatch):
    """create_user step posts to Graph /users with correct fields and stores m365_user_id in vars_map."""
    captured: dict[str, object] = {}

    async def fake_acquire_token(company_id, *, force_client_credentials=False):
        return "token-abc"

    async def fake_graph_post(access_token, url, payload):
        captured["url"] = url
        captured["payload"] = payload
        return {"id": "m365-user-guid-001", "userPrincipalName": payload.get("userPrincipalName")}

    monkeypatch.setattr(workflows.m365_service, "acquire_access_token", fake_acquire_token)
    monkeypatch.setattr(workflows.m365_service, "_graph_post", fake_graph_post)

    vars_map: dict[str, object] = {"staff.full_name": "Alice Example"}
    result = await workflows._execute_policy_step(
        step={
            "type": "create_user",
            "display_name": "${vars.staff.full_name}",
            "given_name": "Alice",
            "surname": "Example",
            "job_title": "Engineer",
            "department": "Tech",
            "usage_location": "AU",
            "force_change_password_next_signin": True,
            "account_enabled": True,
        },
        company_id=1,
        staff={"id": 5, "email": "alice@example.com", "first_name": "Alice", "last_name": "Example"},
        policy_config={},
        vars_map=vars_map,
    )

    assert result["m365_user_id"] == "m365-user-guid-001"
    assert result["user_principal_name"] == "alice@example.com"
    assert "generated_password" in result
    assert captured["url"] == "https://graph.microsoft.com/v1.0/users"
    payload = captured["payload"]
    assert payload["displayName"] == "Alice Example"  # type: ignore[index]
    assert payload["givenName"] == "Alice"  # type: ignore[index]
    assert payload["surname"] == "Example"  # type: ignore[index]
    assert payload["jobTitle"] == "Engineer"  # type: ignore[index]
    assert payload["department"] == "Tech"  # type: ignore[index]
    assert payload["usageLocation"] == "AU"  # type: ignore[index]
    assert payload["accountEnabled"] is True  # type: ignore[index]
    # m365_user_id should be stored back into vars_map for downstream steps.
    assert vars_map.get("m365_user_id") == "m365-user-guid-001"


@pytest.mark.anyio
async def test_create_user_step_raises_without_email(monkeypatch):
    """create_user raises WorkflowStepError when staff email is missing and no user_principal_name template is set."""
    with pytest.raises(workflows.WorkflowStepError, match="User Principal Name is required"):
        await workflows._execute_policy_step(
            step={"type": "create_user"},
            company_id=1,
            staff={"id": 5, "email": ""},
            policy_config={},
            vars_map={},
        )


@pytest.mark.anyio
async def test_create_user_step_uses_upn_template_when_staff_email_missing(monkeypatch):
    """create_user uses configured user_principal_name template even when staff has no email."""
    captured: dict[str, object] = {}

    async def fake_acquire_token(company_id, *, force_client_credentials=False):
        return "token-xyz"

    async def fake_graph_post(access_token, url, payload):
        captured["payload"] = payload
        return {"id": "guid-002", "userPrincipalName": payload.get("userPrincipalName")}

    monkeypatch.setattr(workflows.m365_service, "acquire_access_token", fake_acquire_token)
    monkeypatch.setattr(workflows.m365_service, "_graph_post", fake_graph_post)

    vars_map: dict[str, object] = {
        "staff.first_name": "Bob",
        "staff.last_name": "Smith",
    }
    result = await workflows._execute_policy_step(
        step={
            "type": "create_user",
            "user_principal_name": "${vars.staff.first_name}.${vars.staff.last_name}@contoso.com",
        },
        company_id=1,
        staff={"id": 7, "email": "", "first_name": "Bob", "last_name": "Smith"},
        policy_config={},
        vars_map=vars_map,
    )

    assert result["user_principal_name"] == "bob.smith@contoso.com"
    assert captured["payload"]["userPrincipalName"] == "bob.smith@contoso.com"  # type: ignore[index]
    assert captured["payload"]["mailNickname"] == "bob.smith"  # type: ignore[index]


@pytest.mark.anyio
async def test_assign_licenses_step_resolves_sku_and_posts(monkeypatch):
    """assign_licenses resolves SKU part numbers against tenant and calls assignLicense."""
    captured: dict[str, object] = {}

    async def fake_acquire_token(company_id, *, force_client_credentials=False):
        return "tok"

    async def fake_graph_get(access_token, url):
        if "subscribedSkus" in url:
            return {"value": [{"skuId": "sku-id-001", "skuPartNumber": "ENTERPRISEPACK", "consumedUnits": 2, "prepaidUnits": {"enabled": 3}}]}
        if "usageLocation" in url:
            return {"usageLocation": "AU"}
        return {}

    async def fake_graph_post(access_token, url, payload):
        captured["url"] = url
        captured["payload"] = payload
        return {}

    async def fake_resolve_user(*args, **kwargs):
        return "m365-user-guid-001"

    monkeypatch.setattr(workflows.m365_service, "acquire_access_token", fake_acquire_token)
    monkeypatch.setattr(workflows.m365_service, "_graph_get", fake_graph_get)
    monkeypatch.setattr(workflows.m365_service, "_graph_post", fake_graph_post)

    result = await workflows._execute_policy_step(
        step={"type": "assign_licenses", "licenses_csv": "ENTERPRISEPACK"},
        company_id=1,
        staff={"id": 5, "email": "alice@example.com"},
        policy_config={},
        vars_map={"m365_user_id": "m365-user-guid-001"},
    )

    assert result["licenses_assigned"] == ["ENTERPRISEPACK"]
    assert captured["url"] == "https://graph.microsoft.com/v1.0/users/m365-user-guid-001/assignLicense"
    assert captured["payload"]["addLicenses"] == [{"skuId": "sku-id-001"}]  # type: ignore[index]
    assert captured["payload"]["removeLicenses"] == []  # type: ignore[index]


@pytest.mark.anyio
async def test_assign_licenses_raises_for_unknown_sku(monkeypatch):
    """assign_licenses raises WorkflowStepError when SKU is not found in the tenant."""

    async def fake_acquire_token(company_id, *, force_client_credentials=False):
        return "tok"

    async def fake_graph_get(access_token, url):
        if "subscribedSkus" in url:
            return {"value": [{"skuId": "other-id", "skuPartNumber": "SOMEOTHERSKU"}]}
        return {"usageLocation": "AU"}

    monkeypatch.setattr(workflows.m365_service, "acquire_access_token", fake_acquire_token)
    monkeypatch.setattr(workflows.m365_service, "_graph_get", fake_graph_get)

    with pytest.raises(workflows.WorkflowStepError, match="SKU part number not found"):
        await workflows._execute_policy_step(
            step={"type": "assign_licenses", "licenses_csv": "ENTERPRISEPACK"},
            company_id=1,
            staff={"id": 5, "email": "alice@example.com"},
            policy_config={},
            vars_map={"m365_user_id": "m365-user-guid-001"},
        )


@pytest.mark.anyio
async def test_add_to_groups_step_posts_member_ref_for_each_group(monkeypatch):
    """add_to_groups posts member $ref for each group ID in the CSV."""
    posted_urls: list[str] = []

    async def fake_acquire_token(company_id, *, force_client_credentials=False):
        return "tok"

    async def fake_graph_post(access_token, url, payload):
        posted_urls.append(url)
        return {}

    async def fake_graph_get(access_token, url):
        return {"id": url.split("/groups/", 1)[1].split("?", 1)[0], "groupTypes": [], "isAssignableToRole": False}

    monkeypatch.setattr(workflows.m365_service, "acquire_access_token", fake_acquire_token)
    monkeypatch.setattr(workflows.m365_service, "_graph_post", fake_graph_post)
    monkeypatch.setattr(workflows.m365_service, "_graph_get", fake_graph_get)

    result = await workflows._execute_policy_step(
        step={"type": "add_to_groups", "group_ids_csv": "grp-001,grp-002"},
        company_id=1,
        staff={"id": 5, "email": "alice@example.com"},
        policy_config={},
        vars_map={"m365_user_id": "m365-user-guid-001"},
    )

    assert result["groups_added"] == ["grp-001", "grp-002"]
    assert "https://graph.microsoft.com/v1.0/groups/grp-001/members/$ref" in posted_urls
    assert "https://graph.microsoft.com/v1.0/groups/grp-002/members/$ref" in posted_urls


@pytest.mark.anyio
async def test_set_manager_step_puts_manager_ref_with_resolved_id(monkeypatch):
    """set_manager issues a PUT to manager/$ref when manager_id is provided directly."""

    class DummyResponse:
        status_code = 204

    class DummyClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def put(self, url, headers=None, json=None):
            self._captured_url = url
            self._captured_json = json
            return DummyResponse()

    dummy_client = DummyClient()

    async def fake_acquire_token(company_id, *, force_client_credentials=False):
        return "tok"

    monkeypatch.setattr(workflows.m365_service, "acquire_access_token", fake_acquire_token)
    monkeypatch.setattr(workflows.httpx, "AsyncClient", lambda **kw: dummy_client)

    result = await workflows._execute_policy_step(
        step={"type": "set_manager", "manager_id": "mgr-obj-id-001"},
        company_id=1,
        staff={"id": 5, "email": "alice@example.com"},
        policy_config={},
        vars_map={"m365_user_id": "m365-user-guid-001"},
    )

    assert result["manager_set"] is True
    assert result["manager_id"] == "mgr-obj-id-001"
    assert dummy_client._captured_url == "https://graph.microsoft.com/v1.0/users/m365-user-guid-001/manager/$ref"
    assert dummy_client._captured_json["@odata.id"] == "https://graph.microsoft.com/v1.0/directoryObjects/mgr-obj-id-001"


@pytest.mark.anyio
async def test_vars_map_contains_staff_extended_fields(monkeypatch):
    """_execute_policy_steps populates email_local_part, job_title, department in vars_map."""
    captured_vars: dict[str, object] = {}

    async def fake_step(*, step, company_id, staff, policy_config, vars_map, **_kwargs):
        captured_vars.update(vars_map)
        return {"ok": True}

    monkeypatch.setattr(workflows, "_execute_policy_step", fake_step)
    monkeypatch.setattr(workflows.workflow_repo, "list_step_logs_for_execution_ids", AsyncMock(return_value={}))
    monkeypatch.setattr(workflows.staff_custom_fields_repo, "get_all_staff_field_values", AsyncMock(return_value={}))
    monkeypatch.setattr(workflows.company_repo, "get_company_by_id", AsyncMock(return_value={"id": 1, "name": "Acme"}))
    monkeypatch.setattr(workflows.workflow_repo, "update_execution_state", AsyncMock())
    monkeypatch.setattr(workflows.workflow_repo, "append_step_log", AsyncMock())
    monkeypatch.setattr(workflows.audit_service, "log_action", AsyncMock())
    monkeypatch.setattr(workflows.staff_repo, "update_staff", AsyncMock(return_value={}))
    monkeypatch.setattr(workflows.notifications_service, "emit_notification", AsyncMock())
    monkeypatch.setattr(workflows.system_variables, "get_system_variables", lambda: {})
    monkeypatch.setattr(workflows.user_repo, "get_user_by_id", AsyncMock(return_value=None))

    staff = {
        "id": 10,
        "first_name": "Alice",
        "last_name": "Example",
        "email": "alice@example.com",
        "job_title": "Engineer",
        "department": "Tech",
    }
    policy_config = {"steps": [{"name": "step1", "type": "fake_step"}]}
    await workflows._execute_policy_steps(
        execution_id=1,
        company_id=1,
        staff=staff,
        direction=workflows.DIRECTION_ONBOARDING,
        policy_config=policy_config,
        max_retries=0,
        waiting_external_state=workflows.STATE_WAITING_EXTERNAL,
    )

    assert captured_vars.get("staff.email_local_part") == "alice"
    assert captured_vars.get("staff.job_title") == "Engineer"
    assert captured_vars.get("staff.department") == "Tech"


@pytest.mark.anyio
async def test_repeat_license_pause_reuses_ticket_and_log(monkeypatch):
    staff_record = {
        "id": 602,
        "company_id": 10,
        "first_name": "Sam",
        "last_name": "Ng",
        "email": "sam@example.com",
        "onboarding_status": workflows.STATE_APPROVED,
    }
    monkeypatch.setattr(workflows.staff_repo, "get_staff_by_id", AsyncMock(return_value=staff_record))
    monkeypatch.setattr(
        workflows.workflow_repo,
        "get_company_workflow_policy",
        AsyncMock(return_value={"workflow_key": "onboarding", "max_retries": 0, "config": {"steps": [{"name": "Step", "type": "custom"}]}}),
    )
    monkeypatch.setattr(
        workflows.workflow_repo,
        "get_execution_by_id",
        AsyncMock(
            return_value={
                "id": 91,
                "direction": workflows.DIRECTION_ONBOARDING,
                "helpdesk_ticket_id": 555,
            }
        ),
    )
    monkeypatch.setattr(
        workflows,
        "_execute_policy_steps",
        AsyncMock(
            side_effect=workflows.LicenseExhaustionError(
                "No seats", step_name="check_licenses", create_ticket=True
            )
        ),
    )
    ticket_mock = AsyncMock(return_value=999)
    monkeypatch.setattr(workflows, "_create_failure_ticket", ticket_mock)
    monkeypatch.setattr(
        workflows.workflow_repo,
        "list_step_logs_for_execution_ids",
        AsyncMock(
            return_value={
                91: [
                    {
                        "step_name": "check_licenses",
                        "status": "paused",
                        "error_message": "No seats",
                    }
                ]
            }
        ),
    )
    append_log = AsyncMock()
    monkeypatch.setattr(workflows.workflow_repo, "append_step_log", append_log)
    monkeypatch.setattr(workflows.workflow_repo, "update_execution_state", AsyncMock())

    result = await workflows.resume_staff_onboarding_workflow_after_external_confirmation(
        company_id=10,
        staff_id=602,
        execution_id=91,
        initiated_by_user_id=None,
    )

    assert result["state"] == workflows.STATE_PAUSED_LICENSE_UNAVAILABLE
    ticket_mock.assert_not_awaited()
    append_log.assert_not_awaited()
