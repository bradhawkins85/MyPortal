"""Tests for the Check available licenses onboarding workflow step."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from app.features.staff import handlers
from app.services import staff_onboarding_workflows as workflows


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def _reset_refresh_throttle():
    workflows._license_refreshed_at.clear()
    yield
    workflows._license_refreshed_at.clear()


def _licenses(*rows: tuple[str, str, int, int]) -> list[dict]:
    return [
        {
            "id": index + 1,
            "platform": sku,
            "name": name,
            "display_name": name,
            "count": count,
            "allocated": allocated,
        }
        for index, (sku, name, count, allocated) in enumerate(rows)
    ]


def _patch_licenses(monkeypatch, rows):
    sync = AsyncMock()
    monkeypatch.setattr(workflows.m365_service, "sync_company_licenses", sync)
    monkeypatch.setattr(
        workflows.license_repo, "list_company_licenses", AsyncMock(return_value=rows)
    )
    return sync


async def _run(step: dict) -> dict:
    return await workflows._run_check_available_licenses_step(
        company_id=7, step={"type": "check_available_licenses", **step}, vars_map={}
    )


@pytest.mark.anyio
async def test_all_licenses_available_returns_outputs(monkeypatch):
    sync = _patch_licenses(
        monkeypatch,
        _licenses(("SPB", "Business Premium", 10, 9), ("VISIO", "Visio", 2, 0)),
    )

    result = await _run({"licenses_csv": "spb, Visio"})

    sync.assert_awaited_once_with(7)
    assert result["licenses_available"] is True
    assert result["available_licenses"] == ["spb", "Visio"]
    assert result["unavailable_licenses"] == []
    assert result["license_availability"][0]["available"] == 1


@pytest.mark.anyio
async def test_unavailable_license_pauses_by_default(monkeypatch):
    _patch_licenses(monkeypatch, _licenses(("SPB", "Business Premium", 5, 5)))

    with pytest.raises(workflows.LicenseExhaustionError) as exc_info:
        await _run({"licenses_csv": "SPB,MISSING", "create_ticket_when_paused": True})

    message = str(exc_info.value)
    assert "SPB (0 of 5 free)" in message
    assert "MISSING (not found for this company)" in message
    assert exc_info.value.create_ticket is True


@pytest.mark.anyio
async def test_any_match_passes_when_one_license_has_a_seat(monkeypatch):
    _patch_licenses(
        monkeypatch,
        _licenses(("SPB", "Business Premium", 5, 5), ("E3", "Office E3", 3, 1)),
    )

    result = await _run({"licenses_csv": "SPB,E3", "match": "any"})

    assert result["licenses_available"] is True
    assert result["unavailable_licenses"] == ["SPB"]


@pytest.mark.anyio
async def test_seats_required_is_respected(monkeypatch):
    _patch_licenses(monkeypatch, _licenses(("E3", "Office E3", 3, 1)))

    with pytest.raises(workflows.LicenseExhaustionError):
        await _run({"licenses_csv": "E3", "seats_required": 3})


@pytest.mark.anyio
async def test_continue_mode_records_result_without_pausing(monkeypatch):
    _patch_licenses(monkeypatch, _licenses(("SPB", "Business Premium", 1, 1)))

    result = await _run({"licenses_csv": "SPB", "when_unavailable": "continue"})

    assert result["licenses_available"] is False
    assert result["unavailable_licenses"] == ["SPB"]


@pytest.mark.anyio
async def test_fail_mode_raises_plain_step_error(monkeypatch):
    _patch_licenses(monkeypatch, _licenses(("SPB", "Business Premium", 1, 1)))

    with pytest.raises(workflows.WorkflowStepError) as exc_info:
        await _run({"licenses_csv": "SPB", "when_unavailable": "fail"})

    assert not isinstance(exc_info.value, workflows.LicenseExhaustionError)


@pytest.mark.anyio
async def test_requires_at_least_one_license(monkeypatch):
    _patch_licenses(monkeypatch, [])

    with pytest.raises(workflows.WorkflowStepError, match="at least one license"):
        await _run({"licenses_csv": " , "})


@pytest.mark.anyio
async def test_refresh_failure_falls_back_to_stored_counts(monkeypatch):
    _patch_licenses(monkeypatch, _licenses(("SPB", "Business Premium", 2, 0)))
    monkeypatch.setattr(
        workflows.m365_service,
        "sync_company_licenses",
        AsyncMock(side_effect=RuntimeError("M365 not configured")),
    )

    result = await _run({"licenses_csv": "SPB"})

    assert result["licenses_available"] is True
    assert result["license_refresh_error"] == "M365 not configured"


@pytest.mark.anyio
async def test_refresh_is_throttled_and_can_be_disabled(monkeypatch):
    sync = _patch_licenses(monkeypatch, _licenses(("SPB", "Business Premium", 2, 0)))

    await _run({"licenses_csv": "SPB"})
    await _run({"licenses_csv": "SPB"})
    assert sync.await_count == 1

    workflows._license_refreshed_at.clear()
    await _run({"licenses_csv": "SPB", "refresh_m365": False})
    assert sync.await_count == 1


@pytest.mark.anyio
async def test_attempt_step_does_not_retry_license_exhaustion(monkeypatch):
    append_log = AsyncMock()
    monkeypatch.setattr(workflows.workflow_repo, "append_step_log", append_log)
    callback = AsyncMock(side_effect=workflows.LicenseExhaustionError("none free"))

    with pytest.raises(workflows.LicenseExhaustionError) as exc_info:
        await workflows._attempt_step(
            execution_id=1,
            step_name="check_licenses",
            max_retries=3,
            request_payload={"licenses": ["SPB"]},
            callback=callback,
        )

    assert callback.await_count == 1
    assert exc_info.value.step_name == "check_licenses"
    append_log.assert_not_awaited()


@pytest.mark.anyio
async def test_policy_steps_pause_even_when_failure_policy_continues(monkeypatch):
    monkeypatch.setattr(
        workflows.workflow_repo,
        "list_step_logs_for_execution_ids",
        AsyncMock(return_value={}),
    )
    monkeypatch.setattr(workflows.workflow_repo, "append_step_log", AsyncMock())
    monkeypatch.setattr(workflows.workflow_repo, "update_execution_state", AsyncMock())
    monkeypatch.setattr(
        workflows.staff_custom_fields_repo,
        "get_all_staff_field_values",
        AsyncMock(return_value={}),
    )
    monkeypatch.setattr(workflows, "_apply_webhook_callback_values", AsyncMock())
    monkeypatch.setattr(workflows, "_resolve_requestor_email", AsyncMock(return_value=None))
    monkeypatch.setattr(
        workflows.company_repo, "get_company_by_id", AsyncMock(return_value=None)
    )
    _patch_licenses(monkeypatch, _licenses(("SPB", "Business Premium", 1, 1)))

    with pytest.raises(workflows.LicenseExhaustionError):
        await workflows._execute_policy_steps(
            execution_id=5,
            company_id=7,
            staff={"id": 3, "first_name": "Ada", "last_name": "Lovelace"},
            direction=workflows.DIRECTION_ONBOARDING,
            policy_config={
                "steps": [
                    {
                        "name": "check_licenses",
                        "type": "check_available_licenses",
                        "licenses_csv": "SPB",
                        "failure_policy": {"mode": "continue"},
                    }
                ]
            },
            max_retries=0,
            waiting_external_state=workflows.STATE_WAITING_EXTERNAL,
        )


def test_step_is_offered_in_onboarding_designer():
    catalog = {
        item["type"]: item
        for item in handlers._designer_step_catalog(handlers._ONBOARDING_STEP_CATALOG)
    }
    step = catalog["check_available_licenses"]
    assert step["name"] == "Check available licenses"
    assert step["category"] == "m365"
    assert "licenses_available" in {output["name"] for output in step["outputs"]}

    fields = {
        field["name"]: field
        for field in handlers._WORKFLOW_STEP_FORM_SCHEMA["check_available_licenses"]["fields"]
    }
    assert fields["when_unavailable"]["default"] == "pause"
    assert {option["value"] for option in fields["when_unavailable"]["options"]} == {
        "pause",
        "continue",
        "fail",
    }
