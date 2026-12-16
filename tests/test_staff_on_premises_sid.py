"""The M365 on-premises SID is collected for staff and shown at offboarding webhook pauses."""
from __future__ import annotations

from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from app.api.routes import staff as staff_routes
from app.services import m365 as m365_service
from app.services import staff_importer
from app.services import staff_onboarding_workflows as workflows

SID = "S-1-5-21-1004336348-1177238915-682003330-1105"
POST_KEY = "secret-post-key-abcdefghijklmnop"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


# ---------------------------------------------------------------------------
# Collecting the SID from Microsoft 365
# ---------------------------------------------------------------------------


def test_graph_user_selects_request_on_premises_sid():
    import inspect

    assert inspect.getsource(m365_service.get_all_users).count(
        "onPremisesSecurityIdentifier"
    ) == 2
    assert inspect.getsource(m365_service._sync_staff_assignments).count(
        "onPremisesSecurityIdentifier"
    ) == 2


async def _run_licence_sync(staff: dict[str, Any], user: dict[str, Any]) -> AsyncMock:
    update_sid = AsyncMock()
    with (
        patch.object(m365_service, "_graph_get", AsyncMock(return_value={"value": [user]})),
        patch.object(m365_service.staff_repo, "get_staff_by_company_and_email", AsyncMock(return_value=staff)),
        patch.object(m365_service.staff_repo, "update_m365_last_sign_in", AsyncMock()),
        patch.object(m365_service.staff_repo, "update_m365_on_premises_sid", update_sid),
        patch.object(m365_service.license_repo, "link_staff_to_license", AsyncMock()),
        patch.object(m365_service.license_repo, "list_staff_for_license", AsyncMock(return_value=[])),
        patch.object(m365_service.license_repo, "bulk_unlink_staff", AsyncMock()),
    ):
        await m365_service._sync_staff_assignments(
            company_id=1, license_id=10, access_token="t", sku_id="sku"
        )
    return update_sid


@pytest.mark.anyio
async def test_licence_sync_stores_on_premises_sid():
    update_sid = await _run_licence_sync(
        {"id": 7, "email": "jane@example.com"},
        {"id": "u1", "mail": "jane@example.com", "onPremisesSecurityIdentifier": SID},
    )
    update_sid.assert_awaited_once_with(7, SID)


@pytest.mark.anyio
async def test_licence_sync_skips_unchanged_sid():
    update_sid = await _run_licence_sync(
        {"id": 7, "email": "jane@example.com", "m365_on_premises_sid": SID},
        {"id": "u1", "mail": "jane@example.com", "onPremisesSecurityIdentifier": SID},
    )
    update_sid.assert_not_awaited()


@pytest.mark.anyio
async def test_licence_sync_clears_sid_when_account_is_cloud_only():
    update_sid = await _run_licence_sync(
        {"id": 7, "email": "jane@example.com", "m365_on_premises_sid": SID},
        {"id": "u1", "mail": "jane@example.com", "onPremisesSecurityIdentifier": None},
    )
    update_sid.assert_awaited_once_with(7, None)


@pytest.mark.anyio
async def test_directory_import_stores_on_premises_sid(monkeypatch):
    users = [
        {
            "givenName": "Jane",
            "surname": "Citizen",
            "mail": "jane@example.com",
            "accountEnabled": True,
            "onPremisesSecurityIdentifier": SID,
        },
        {
            "givenName": "New",
            "surname": "Starter",
            "mail": "new@example.com",
            "accountEnabled": True,
            "onPremisesSecurityIdentifier": "S-1-5-21-1-2-3-4",
        },
    ]
    existing = [{"id": 3, "first_name": "Jane", "last_name": "Citizen", "email": "jane@example.com"}]
    update_sid = AsyncMock()
    monkeypatch.setattr(m365_service, "get_all_users", AsyncMock(return_value=users))
    monkeypatch.setattr(staff_importer.staff_repo, "list_all_staff_for_import", AsyncMock(return_value=existing))
    monkeypatch.setattr(staff_importer.staff_repo, "update_staff", AsyncMock(return_value={"id": 3}))
    monkeypatch.setattr(staff_importer.staff_repo, "create_staff", AsyncMock(return_value={"id": 4}))
    monkeypatch.setattr(staff_importer.staff_repo, "update_m365_on_premises_sid", update_sid)
    monkeypatch.setattr(staff_importer.staff_repo, "delete_m365_staff_not_in", AsyncMock(return_value=0))
    monkeypatch.setattr(
        staff_importer, "_merge_m365_duplicate_into_request", AsyncMock(side_effect=lambda _s, e, **_k: e)
    )

    await staff_importer._import_from_m365(1)

    assert update_sid.await_args_list[0].args == (3, SID)
    assert update_sid.await_args_list[1].args == (4, "S-1-5-21-1-2-3-4")


# ---------------------------------------------------------------------------
# Presenting the SID and termination time at the Pause For Webhook step
# ---------------------------------------------------------------------------


def test_termination_at_is_utc_iso():
    assert workflows._termination_at_utc({"date_offboarded": datetime(2026, 12, 18, 7, 0, 0)}) == (
        "2026-12-18T07:00:00Z"
    )
    assert workflows._termination_at_utc({"date_offboarded": "2026-12-18T17:00:00+10:00"}) == (
        "2026-12-18T07:00:00Z"
    )
    assert workflows._termination_at_utc({}) is None


@pytest.fixture
def pause_mocks(monkeypatch):
    monkeypatch.setattr(
        workflows,
        "_normalise_workflow_steps",
        lambda *_args, **_kwargs: [{"name": "Disable AD account", "type": "wait_for_webhook"}],
    )
    monkeypatch.setattr(workflows.staff_custom_fields_repo, "get_all_staff_field_values", AsyncMock(return_value={}))
    monkeypatch.setattr(workflows.company_repo, "get_company_by_id", AsyncMock(return_value={"id": 9, "name": "Co"}))
    monkeypatch.setattr(workflows.user_repo, "get_user_by_id", AsyncMock(return_value=None))
    monkeypatch.setattr(workflows.tickets_repo, "get_ticket", AsyncMock(return_value=None))
    monkeypatch.setattr(
        workflows.workflow_repo, "list_external_checkpoints_for_execution_ids", AsyncMock(return_value={})
    )
    monkeypatch.setattr(workflows.workflow_repo, "list_step_logs_for_execution_ids", AsyncMock(return_value={88: []}))
    monkeypatch.setattr(workflows.workflow_repo, "create_external_checkpoint", AsyncMock())
    monkeypatch.setattr(
        workflows.workflow_repo, "get_latest_external_checkpoint_for_webhook", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(workflows.workflow_repo, "update_execution_state", AsyncMock())
    step_log = AsyncMock()
    monkeypatch.setattr(workflows.workflow_repo, "append_step_log", step_log)
    return step_log


async def _pause(staff: dict[str, Any], direction: str = workflows.DIRECTION_OFFBOARDING) -> dict[str, Any]:
    return await workflows._execute_policy_steps(
        execution_id=88,
        company_id=9,
        staff=staff,
        direction=direction,
        policy_config={},
        max_retries=0,
        waiting_external_state=workflows.STATE_OFFBOARDING_WAITING_EXTERNAL,
    )


@pytest.mark.anyio
async def test_offboarding_pause_presents_sid_and_termination(pause_mocks, monkeypatch):
    graph_get = AsyncMock()
    monkeypatch.setattr(workflows.m365_service, "_graph_get", graph_get)

    result = await _pause(
        {
            "id": 1001,
            "email": "jane@example.com",
            "m365_on_premises_sid": SID,
            "date_offboarded": datetime(2026, 12, 18, 7, 0, 0),
        }
    )

    assert result["paused"] is True
    assert result["on_premises_sid"] == SID
    assert result["termination_at"] == "2026-12-18T07:00:00Z"
    graph_get.assert_not_awaited()
    pause_mocks.assert_awaited_once()
    logged = pause_mocks.await_args.kwargs
    assert logged["status"] == "paused"
    assert logged["step_name"] == "Disable AD account"
    assert logged["request_payload"] == {
        "pause_reason": "waiting_for_webhook",
        "on_premises_sid": SID,
        "termination_at": "2026-12-18T07:00:00Z",
    }


@pytest.mark.anyio
async def test_offboarding_pause_looks_up_missing_sid(pause_mocks, monkeypatch):
    monkeypatch.setattr(workflows.m365_service, "acquire_access_token", AsyncMock(return_value="tok"))
    graph_get = AsyncMock(return_value={"id": "u1", "onPremisesSecurityIdentifier": SID})
    monkeypatch.setattr(workflows.m365_service, "_graph_get", graph_get)
    update_sid = AsyncMock()
    monkeypatch.setattr(workflows.staff_repo, "update_m365_on_premises_sid", update_sid)

    result = await _pause({"id": 1001, "email": "Jane@Example.com"})

    assert result["on_premises_sid"] == SID
    assert "/users/jane%40example.com?$select=id,onPremisesSecurityIdentifier" in graph_get.await_args.args[1]
    update_sid.assert_awaited_once_with(1001, SID)


@pytest.mark.anyio
async def test_offboarding_pause_continues_when_sid_lookup_fails(pause_mocks, monkeypatch):
    monkeypatch.setattr(
        workflows.m365_service, "acquire_access_token", AsyncMock(side_effect=RuntimeError("no creds"))
    )

    result = await _pause({"id": 1001, "email": "jane@example.com"})

    assert result["paused"] is True
    assert result["on_premises_sid"] is None
    assert result["termination_at"] is None


@pytest.mark.anyio
async def test_onboarding_pause_is_unchanged(pause_mocks, monkeypatch):
    acquire = AsyncMock()
    monkeypatch.setattr(workflows.m365_service, "acquire_access_token", acquire)

    result = await _pause({"id": 1001, "email": "jane@example.com"}, workflows.DIRECTION_ONBOARDING)

    assert result["paused"] is True
    assert "on_premises_sid" not in result
    acquire.assert_not_awaited()
    pause_mocks.assert_not_awaited()


@pytest.mark.anyio
async def test_pending_webhook_list_includes_sid_and_termination(monkeypatch):
    monkeypatch.setattr(
        workflows.workflow_repo,
        "list_pending_external_checkpoints_by_webhook_id",
        AsyncMock(
            return_value=[
                {
                    "id": 12,
                    "company_id": 9,
                    "staff_id": 1001,
                    "execution_id": 88,
                    "webhook_post_key_hash": workflows.hash_api_key(POST_KEY),
                    "created_at": datetime(2026, 12, 18, 7, 1, 0),
                    "execution_direction": workflows.DIRECTION_OFFBOARDING,
                    "execution_state": workflows.STATE_OFFBOARDING_WAITING_EXTERNAL,
                    "execution_current_step": "0:Disable AD account",
                }
            ]
        ),
    )
    monkeypatch.setattr(workflows.staff_custom_fields_repo, "get_all_staff_field_values", AsyncMock(return_value={}))
    monkeypatch.setattr(workflows.company_repo, "get_company_by_id", AsyncMock(return_value={"id": 9, "name": "Co"}))
    monkeypatch.setattr(
        workflows.staff_repo,
        "get_staff_by_id",
        AsyncMock(
            return_value={
                "id": 1001,
                "company_id": 9,
                "first_name": "Jane",
                "last_name": "Citizen",
                "requested_by_name": "Sam",
                "requested_by_email": "sam@example.com",
                "m365_on_premises_sid": SID,
                "date_offboarded": datetime(2026, 12, 18, 7, 0, 0),
            }
        ),
    )

    items = await staff_routes.list_pending_workflow_webhooks(
        webhook_public_id="public-id", post_key=POST_KEY, limit=100, _=None
    )
    dumped = items[0].model_dump(by_alias=True)

    assert dumped["onPremisesSid"] == SID
    assert dumped["terminationAt"] == "2026-12-18T07:00:00Z"
    assert dumped["staff"]["onPremisesSid"] == SID
