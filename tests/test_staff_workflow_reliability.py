"""Staff workflows end to end against a real (SQLite) database."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from app.core.database import db
from app.repositories import staff as staff_repo
from app.repositories import staff_onboarding_workflows as workflow_repo
from app.services import staff_onboarding_workflows as workflows
from tests.staff_workflow_database import WorkflowWorld, create_schema, note, step, use_sqlite

pytestmark = pytest.mark.anyio

WAIT = {"resume_mode": "duration", "duration_value": "1", "duration_unit": "hours"}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
async def world(monkeypatch, tmp_path):
    use_sqlite(monkeypatch, tmp_path / "workflows.db")
    monkeypatch.setattr(workflows, "_TRANSIENT_RETRY_DELAYS", (0, 0, 0))
    await db.connect()
    try:
        await create_schema()
        yield WorkflowWorld(monkeypatch)
    finally:
        await db.disconnect()


async def _end_suspension() -> dict[str, int]:
    await db.execute("UPDATE staff_workflow_suspensions SET resume_at = '2020-01-01 00:00:00'")
    return await workflows.process_due_suspended_steps()


async def _cut_off(run: asyncio.Task) -> None:
    """Stop a run the way a restart does, some time ago."""
    await workflows.stop_active_runs()
    run.cancel()
    await asyncio.gather(run, return_exceptions=True)
    await db.execute(
        "UPDATE staff_onboarding_workflow_executions SET heartbeat_at = '2020-01-01 00:00:00'"
    )


async def test_every_enabled_workflow_runs_before_the_staff_member_is_finished(world):
    company = await world.company()
    staff = await world.staff(company)
    await world.policy(company, note("First"), step("Wait", "suspend_until", **WAIT), key="a")
    await world.policy(company, note("Second"), key="b")
    await world.request(company, staff)

    assert await workflows.process_due_approved_executions() == {"processed": 2, "skipped": 0}

    states = {row["workflow_key"]: row["state"] for row in await world.executions(staff)}
    assert states == {"a": "waiting_external", "b": "completed"}
    assert await world.staff_status(staff) == "waiting_external"

    await _end_suspension()
    assert await world.staff_status(staff) == "completed"
    assert {row["state"] for row in await world.executions(staff)} == {"completed"}


async def test_generated_password_survives_a_pause_and_is_then_wiped(world):
    company = await world.company()
    staff = await world.staff(company)
    await world.policy(
        company,
        step("Password", "generate_password", output_var="temp_login"),
        step("Wait", "suspend_until", **WAIT),
        step(
            "Mail",
            "send_custom_email",
            to="hr@example.com",
            subject="Login",
            body="[${vars.temp_login}]",
        ),
    )
    await world.request(company, staff)
    await workflows.process_due_approved_executions()

    stored = await db.fetch_all("SELECT name, value_encrypted FROM staff_workflow_secret_values")
    assert "temp_login" in {row["name"] for row in stored}

    await _end_suspension()

    body = world.emails[0]["html_body"]
    password = body.split("[", 1)[1].split("]", 1)[0]
    assert len(password) >= 8
    assert all(password not in row["value_encrypted"] for row in stored)
    logs = await db.fetch_all("SELECT * FROM staff_onboarding_workflow_step_logs")
    assert password not in repr(logs)
    assert await db.fetch_all("SELECT * FROM staff_workflow_secret_values") == []


async def test_licence_wait_is_tried_once_per_pass(world, monkeypatch):
    company = await world.company()
    staff = await world.staff(company)
    seats = [False]
    attempts = []

    def _licence(_step):
        attempts.append(1)
        if not seats[0]:
            raise workflows.LicenseExhaustionError("No free seat")
        return {"ok": True}

    world.fakes["check_available_licenses"] = _licence
    await world.policy(company, step("Licence", "check_available_licenses"), note("After"))
    await world.request(company, staff)
    await workflows.process_due_approved_executions()
    assert await world.staff_status(staff) == "paused_license_unavailable"
    await asyncio.sleep(1.1)  # stored times hold whole seconds

    result = await asyncio.wait_for(workflows.process_paused_license_executions(), 10)

    assert result == {"resumed": 0, "skipped": 1}
    assert len(attempts) == 2

    seats[0] = True
    await asyncio.sleep(1.1)
    await workflows.process_paused_license_executions()
    assert await world.staff_status(staff) == "completed"


async def test_retry_carries_on_from_the_step_that_failed(world):
    company = await world.company()
    staff = await world.staff(company)
    broken = [True]

    def _assign(_step):
        if broken[0]:
            raise workflows.WorkflowStepError("Not ready")
        return {"ok": True}

    world.fakes.update(create_user=lambda _step: {"m365_user_id": "u1"}, assign_licenses=_assign)
    await world.policy(company, step("Create", "create_user"), step("Licence", "assign_licenses"))
    await world.request(company, staff)
    await workflows.process_due_approved_executions()
    execution = (await world.executions(staff))[0]
    assert execution["state"] == "failed"
    assert len(world.tickets) == 1

    broken[0] = False
    await workflows.retry_failed_workflow_execution(
        execution_id=execution["id"], initiated_by_user_id=None
    )
    await workflows.process_due_approved_executions()

    assert [row["id"] for row in await world.executions(staff)] == [execution["id"]]
    assert world.ran.count("Create") == 1
    assert await world.staff_status(staff) == "completed"


async def test_interrupted_run_carries_on_after_a_restart(world):
    company = await world.company()
    staff = await world.staff(company)
    started = asyncio.Event()

    async def _slow(_step):
        if not started.is_set():
            started.set()
            await asyncio.sleep(60)
        return {"ok": True}

    world.fakes["check_available_licenses"] = _slow
    await world.policy(
        company, note("Before"), step("Slow", "check_available_licenses"), note("After")
    )
    await world.request(company, staff)
    run = asyncio.create_task(workflows.process_due_approved_executions())
    await asyncio.wait_for(started.wait(), 5)
    # Another worker leaves a live run alone.
    assert await workflows.recover_interrupted_executions() == {"resumed": 0, "skipped": 0}
    await _cut_off(run)

    assert (await workflows.recover_interrupted_executions())["resumed"] == 1

    assert world.ran.count("Before") == 1
    assert await world.staff_status(staff) == "completed"


async def test_interrupted_step_that_could_repeat_itself_waits_for_a_person(world):
    company = await world.company()
    staff = await world.staff(company)
    started = asyncio.Event()

    async def _slow(_step):
        if not started.is_set():
            started.set()
            await asyncio.sleep(60)
        return {"m365_user_id": "u1"}

    world.fakes["create_user"] = _slow
    await world.policy(company, step("Create", "create_user"), note("After"))
    await world.request(company, staff)
    run = asyncio.create_task(workflows.process_due_approved_executions())
    await asyncio.wait_for(started.wait(), 5)
    await _cut_off(run)

    await workflows.recover_interrupted_executions()

    execution = (await world.executions(staff))[0]
    assert execution["state"] == "waiting_external"
    assert world.ran.count("Create") == 1
    assert len(world.tickets) == 1

    await workflows.resume_paused_workflow_execution(
        execution_id=execution["id"], initiated_by_user_id=None
    )
    assert world.ran.count("Create") == 2
    assert await world.staff_status(staff) == "completed"


async def test_runs_from_before_the_upgrade_are_not_started_by_themselves(world):
    company = await world.company()
    staff = await world.staff(company, onboarding_status="provisioning")
    await world.policy(company, note("Only"))
    await db.execute(
        "INSERT INTO staff_onboarding_workflow_executions"
        " (company_id, staff_id, workflow_key, state) VALUES (?, ?, 'main', 'provisioning')",
        (company, staff),
    )

    assert await workflows.recover_interrupted_executions() == {"resumed": 0, "skipped": 0}
    assert world.ran == []


async def test_two_resumes_at_once_run_each_step_once(world):
    company = await world.company()
    staff = await world.staff(company)

    async def _slow(_step):
        await asyncio.sleep(0.2)
        return {"ok": True}

    world.fakes["check_available_licenses"] = _slow
    await world.policy(company, step("Slow", "check_available_licenses"))
    await world.request(company, staff)
    execution_id = (await world.executions(staff))[0]["id"]

    results = await asyncio.gather(
        *(
            workflows.resume_staff_onboarding_workflow_after_external_confirmation(
                company_id=company,
                staff_id=staff,
                execution_id=execution_id,
                initiated_by_user_id=None,
            )
            for _ in range(2)
        )
    )

    assert sorted(result["state"] for result in results) == ["already_running", "completed"]
    assert world.ran == ["Slow"]


async def test_approving_twice_queues_the_workflow_once(world):
    company = await world.company()
    staff = await world.staff(company)
    await world.policy(company, note("Only"))
    await world.request(company, staff)
    await world.request(company, staff)

    assert len(await world.executions(staff)) == 1


async def test_newer_request_replaces_a_run_that_is_still_waiting(world):
    company = await world.company()
    staff = await world.staff(company)
    await world.policy(company, step("Wait", "suspend_until", **WAIT))
    await world.request(company, staff)
    await workflows.process_due_approved_executions()
    await world.request(company, staff)

    assert [row["state"] for row in await world.executions(staff)] == ["cancelled", "approved"]
    # The replaced run's wait no longer ends anything.
    assert await _end_suspension() == {"resumed": 0, "skipped": 0}


async def test_delivered_request_does_not_skip_the_webhook_wait_after_it(world):
    company = await world.company()
    staff = await world.staff(company)
    world.fakes["http_post"] = lambda _step: {
        "pause": True,
        "reason": "webhook_delivery_pending",
    }
    await world.policy(
        company,
        step("HTTP POST request", "http_post", url="https://example.com"),
        step("Pause For Webhook", "wait_for_webhook"),
        note("After"),
    )
    await world.request(company, staff)
    await workflows.process_due_approved_executions()
    execution_id = (await world.executions(staff))[0]["id"]

    for _ in range(2):  # the second delivery report is a repeat
        await workflows.resume_paused_workflow_execution(
            execution_id=execution_id,
            initiated_by_user_id=None,
            delivered_step="HTTP POST request",
        )

    execution = (await world.executions(staff))[0]
    assert execution["state"] == "waiting_external"
    assert execution["current_step"] == "1:Pause For Webhook"
    assert "After" not in world.ran


async def test_undeliverable_request_raises_a_ticket_and_resume_sends_it_again(world):
    company = await world.company()
    staff = await world.staff(company)
    results = [{"pause": True, "reason": "webhook_delivery_pending"}, {"status_code": 200}]
    world.fakes["http_post"] = lambda _step: results.pop(0)
    await world.policy(company, step("Notify", "http_post", url="https://example.com"))
    await world.request(company, staff)
    await workflows.process_due_approved_executions()
    execution_id = (await world.executions(staff))[0]["id"]

    await workflows.report_webhook_delivery_failure(
        execution_id=execution_id, step_name="Notify", error_message="HTTP 500"
    )
    execution = (await world.executions(staff))[0]
    assert execution["state"] == "waiting_external"
    assert execution["helpdesk_ticket_id"] == 901
    assert "HTTP 500" in execution["last_error"]

    await workflows.resume_paused_workflow_execution(
        execution_id=execution_id, initiated_by_user_id=None
    )
    assert world.ran.count("Notify") == 2
    assert await world.staff_status(staff) == "completed"


async def test_step_that_failed_and_carried_on_is_not_run_again(world):
    company = await world.company()
    staff = await world.staff(company)

    def _fail(_step):
        raise workflows.WorkflowStepError("partly worked")

    world.fakes["http_post"] = _fail
    await world.policy(
        company,
        step("Post", "http_post", failure_policy={"mode": "continue"}),
        step("Wait", "suspend_until", **WAIT),
    )
    await world.request(company, staff)
    await workflows.process_due_approved_executions()
    await _end_suspension()

    assert world.ran.count("Post") == 1
    assert await world.staff_status(staff) == "completed"


@pytest.mark.parametrize(
    ("change", "wording"),
    [
        ("DELETE FROM company_onboarding_workflow_policies", "deleted"),
        ("UPDATE company_onboarding_workflow_policies SET is_enabled = 0", "switched off"),
    ],
)
async def test_workflow_removed_before_it_runs_fails_visibly(world, change, wording):
    company = await world.company()
    staff = await world.staff(company)
    await world.policy(company, note("Only"))
    await world.request(company, staff)
    await db.execute(change)

    await workflows.process_due_approved_executions()

    execution = (await world.executions(staff))[0]
    assert execution["state"] == "failed"
    assert wording in execution["last_error"]
    assert await world.staff_status(staff) == "failed"
    assert len(world.tickets) == 1
    assert world.ran == []


@pytest.mark.parametrize("direction", ["onboarding", "offboarding"])
async def test_workflow_with_no_steps_fails_instead_of_running_built_in_ones(world, direction):
    company = await world.company()
    status = "approved" if direction == "onboarding" else "offboarding_approved"
    staff = await world.staff(company, onboarding_status=status)
    await world.policy(company, direction=direction)
    await world.request(company, staff, direction=direction)

    await workflows.process_due_approved_executions()

    assert "no steps switched on" in (await world.executions(staff))[0]["last_error"]
    assert world.ran == []


async def test_deleting_the_staff_record_waits_for_every_workflow(world):
    company = await world.company()
    staff = await world.staff(company, onboarding_status="offboarding_approved")
    await world.policy(
        company, step("Delete", "delete_staff_record"), key="a", direction="offboarding"
    )
    await world.policy(
        company, step("Wait", "suspend_until", **WAIT), key="b", direction="offboarding"
    )
    await world.request(company, staff, direction="offboarding")
    await workflows.process_due_approved_executions()
    assert await staff_repo.get_staff_by_id(staff)

    await _end_suspension()

    assert await staff_repo.get_staff_by_id(staff) is None
    assert world.tickets == []


async def test_workflow_leaves_staff_edits_alone_and_keeps_the_new_address(world):
    company = await world.company()
    staff = await world.staff(company, email="", job_title="Clerk")

    async def _create(_step):
        await db.execute("UPDATE staff SET job_title = 'Manager' WHERE id = ?", (staff,))
        return {"m365_user_id": "u1", "staff.email": "jane.doe@example.com"}

    world.fakes["create_user"] = _create
    await world.policy(company, step("Create", "create_user"))
    await world.request(company, staff)
    await workflows.process_due_approved_executions()

    record = await staff_repo.get_staff_by_id(staff)
    assert record["job_title"] == "Manager"
    assert record["email"] == "jane.doe@example.com"


async def test_one_slow_workflow_does_not_hold_up_another_company(world):
    release = asyncio.Event()

    async def _slow(_step):
        await release.wait()
        return {"ok": True}

    world.fakes["check_available_licenses"] = _slow
    slow_company, quick_company = await world.company(), await world.company()
    slow, quick = await world.staff(slow_company), await world.staff(quick_company)
    await world.policy(slow_company, step("Slow", "check_available_licenses"))
    await world.policy(quick_company, note("Quick"))
    await world.request(slow_company, slow)
    await world.request(quick_company, quick)

    run = asyncio.create_task(workflows.process_due_approved_executions())
    for _ in range(100):
        await asyncio.sleep(0.05)
        if await world.staff_status(quick) == "completed":
            break
    assert await world.staff_status(quick) == "completed"
    assert await world.staff_status(slow) == "provisioning"
    release.set()
    assert await run == {"processed": 2, "skipped": 0}


async def test_busy_service_is_tried_again(world):
    company = await world.company()
    staff = await world.staff(company)
    answers = [429, 503, None]

    def _busy(_step):
        status = answers.pop(0)
        if status:
            raise workflows.M365Error("Busy", http_status=status)
        return {"ok": True}

    world.fakes["assign_licenses"] = _busy
    await world.policy(company, step("Licence", "assign_licenses"))
    await world.request(company, staff)
    await workflows.process_due_approved_executions()

    assert await world.staff_status(staff) == "completed"


async def test_unanswered_approval_raises_one_ticket(world):
    company = await world.company()
    await world.policy(company, note("Only"), awaiting_approval_timeout_hours=10)
    now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
    for hours in (2, 12, 24 * 60):
        await world.staff(
            company,
            onboarding_status="awaiting_approval",
            approval_status="pending",
            requested_at=now - timedelta(hours=hours),
        )
        await db.execute(
            "INSERT INTO staff_requests (company_id, first_name, last_name, status, requested_at)"
            " VALUES (?, 'New', 'Starter', 'pending', ?)",
            (company, now - timedelta(hours=hours)),
        )

    first = await workflows.escalate_overdue_workflows()
    second = await workflows.escalate_overdue_workflows()

    # One portal request and one staff record are overdue; the recent ones are
    # not, and those from two months ago are left alone.
    assert first == {"escalated": 2, "failed": 0}
    assert second == {"escalated": 0, "failed": 0}


async def test_overdue_external_wait_raises_one_ticket_and_can_still_resume(world):
    company = await world.company()
    staff = await world.staff(company)
    await world.policy(company, step("Hook", "wait_for_webhook"), note("After"))
    await world.request(company, staff)
    await workflows.process_due_approved_executions()
    await db.execute(
        "UPDATE staff_onboarding_workflow_executions SET heartbeat_at = ?",
        (datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=30),),
    )

    assert (await workflows.escalate_overdue_workflows())["escalated"] == 1
    assert (await workflows.escalate_overdue_workflows())["escalated"] == 0

    execution = (await world.executions(staff))[0]
    assert execution["current_step"] == "0:Hook"
    await workflows.resume_paused_workflow_execution(
        execution_id=execution["id"], initiated_by_user_id=None
    )
    assert await world.staff_status(staff) == "completed"


async def test_status_shown_is_of_the_workflow_needing_attention(world):
    company = await world.company()
    staff = await world.staff(company)

    def _fail(_step):
        raise workflows.WorkflowStepError("No")

    world.fakes["create_user"] = _fail
    await world.policy(company, step("Create", "create_user"), key="a")
    await world.policy(company, note("Fine"), key="b")
    await world.request(company, staff)
    await workflows.process_due_approved_executions()

    assert await world.staff_status(staff) == "failed"
    assert (await workflow_repo.get_execution_by_staff_id(staff))["workflow_key"] == "a"
    listed = await workflow_repo.list_executions_for_staff_ids([staff])
    assert listed[staff]["workflow_key"] == "a"


async def test_secrets_of_abandoned_failures_are_purged(world):
    company = await world.company()
    staff = await world.staff(company)

    def _fail(_step):
        raise workflows.WorkflowStepError("No")

    world.fakes["create_user"] = _fail
    await world.policy(
        company, step("Password", "generate_password"), step("Create", "create_user")
    )
    await world.request(company, staff)
    await workflows.process_due_approved_executions()
    await workflows.recover_interrupted_executions()
    assert await db.fetch_all("SELECT id FROM staff_workflow_secret_values")

    await db.execute(
        "UPDATE staff_onboarding_workflow_executions SET completed_at = '2020-01-01 00:00:00'"
    )
    await workflows.recover_interrupted_executions()
    assert await db.fetch_all("SELECT id FROM staff_workflow_secret_values") == []
