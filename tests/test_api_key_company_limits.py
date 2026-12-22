"""An API key limited to some companies must not reach another company's data."""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.dependencies import api_keys as api_key_deps
from app.api.dependencies.auth import get_optional_user
from app.api.dependencies.database import require_database
from app.api.routes import bcp, service_status, staff, tray
from app.services import webhook_monitor

OWN, OTHER = 1, 2
LIMITED = {"id": 7, "allowed_company_ids": [OWN]}
UNLIMITED = {"id": 8, "allowed_company_ids": []}
NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _staff(staff_id: int, company_id: int) -> dict:
    return {
        "id": staff_id, "company_id": company_id, "first_name": "Sam", "last_name": "Lee",
        "email": f"s{staff_id}@example.com", "enabled": True, "created_at": NOW, "updated_at": NOW,
        "onboarding_status": "approved", "onboarding_complete": False, "approval_status": "approved",
    }


STAFF = {10: _staff(10, OWN), 20: _staff(20, OTHER)}


def _client(router, record) -> TestClient:
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_database] = lambda: None
    app.dependency_overrides[get_optional_user] = lambda: None
    app.dependency_overrides[api_key_deps.get_optional_api_key] = lambda: record
    app.dependency_overrides[api_key_deps.require_api_key] = lambda: record
    return TestClient(app)


@pytest.fixture
def staff_repos(monkeypatch):
    async def get_staff_by_id(staff_id):
        return dict(STAFF[staff_id]) if staff_id in STAFF else None

    async def update_staff(staff_id, **values):
        return {**STAFF[staff_id], **values}

    async def create_staff(**values):
        return {**_staff(30, values["company_id"])}

    mocks = {
        "update": AsyncMock(side_effect=update_staff),
        "create": AsyncMock(side_effect=create_staff),
        "delete": AsyncMock(),
        "list": AsyncMock(return_value=[]),
    }
    monkeypatch.setattr(staff.staff_repo, "get_staff_by_id", get_staff_by_id)
    monkeypatch.setattr(staff.staff_repo, "update_staff", mocks["update"])
    monkeypatch.setattr(staff.staff_repo, "create_staff", mocks["create"])
    monkeypatch.setattr(staff.staff_repo, "delete_staff", mocks["delete"])
    monkeypatch.setattr(staff.staff_repo, "list_staff", mocks["list"])
    monkeypatch.setattr(
        staff.staff_repo, "list_all_staff", AsyncMock(side_effect=lambda **_: [dict(r) for r in STAFF.values()])
    )
    monkeypatch.setattr(staff.staff_custom_fields_repo, "set_staff_field_values_by_name", AsyncMock())
    monkeypatch.setattr(staff.staff_workflow_repo, "list_executions_for_staff_ids", AsyncMock(return_value={}))
    workflows = staff.staff_onboarding_workflow_service
    monkeypatch.setattr(workflows, "get_staff_workflow_status", AsyncMock(return_value=None))
    monkeypatch.setattr(workflows, "enqueue_staff_onboarding_workflow", AsyncMock())
    phone = {"id": 3, "staff_id": 20, "label": "Desk", "phone": "0400000000"}
    for name, value in (("list_for_staff", []), ("create", phone), ("update", phone), ("delete", True)):
        mocks[f"phone_{name}"] = AsyncMock(return_value=value)
        monkeypatch.setattr(staff.staff_phone_numbers_repo, name, mocks[f"phone_{name}"])
    return mocks


PHONE = {"label": "Desk", "phone": "0400000000"}


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", "/api/staff?companyId=2", None),
        ("GET", "/api/staff/20", None),
        ("PUT", "/api/staff/20", {"firstName": "Changed"}),
        ("DELETE", "/api/staff/20", None),
        ("GET", "/api/staff/20/phone-numbers", None),
        ("POST", "/api/staff/20/phone-numbers", PHONE),
        ("PUT", "/api/staff/20/phone-numbers/3", PHONE),
        ("DELETE", "/api/staff/20/phone-numbers/3", None),
        ("POST", "/api/staff", {"companyId": OTHER, "firstName": "Sam", "lastName": "Lee", "email": "x@example.com"}),
    ],
)
def test_limited_key_is_refused_other_companys_staff(staff_repos, method, path, body):
    response = _client(staff.router, LIMITED).request(method, path, json=body)

    assert response.status_code == 403, response.text
    for name, mock in staff_repos.items():
        assert not mock.await_count, name


def test_limited_key_lists_only_its_own_companies(staff_repos):
    response = _client(staff.router, LIMITED).get("/api/staff")
    assert response.status_code == 200
    assert [row["id"] for row in response.json()] == [10]


def test_limited_key_still_works_for_its_own_company(staff_repos):
    client = _client(staff.router, LIMITED)
    assert client.get("/api/staff/10").status_code == 200
    assert client.put("/api/staff/10", json={"firstName": "Changed"}).status_code == 200
    assert client.get("/api/staff?companyId=1").status_code == 200


def test_key_without_company_limit_keeps_access_to_every_company(staff_repos):
    client = _client(staff.router, UNLIMITED)
    assert [row["id"] for row in client.get("/api/staff").json()] == [10, 20]
    assert client.get("/api/staff/20").status_code == 200
    assert client.delete("/api/staff/20").status_code == 204


def test_limited_key_cannot_confirm_other_companys_checkpoint(monkeypatch):
    policy = AsyncMock(return_value={"config": {}})
    monkeypatch.setattr(staff.staff_workflow_repo, "get_company_workflow_policy", policy)
    monkeypatch.setattr(
        staff.staff_workflow_repo, "try_create_external_confirmation_idempotency", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(staff.staff_workflow_repo, "finalize_external_confirmation_idempotency", AsyncMock())
    confirm = AsyncMock(return_value={"state": "approved", "execution_id": 4})
    monkeypatch.setattr(
        staff.staff_onboarding_workflow_service, "confirm_external_checkpoint_and_resume", confirm
    )
    response = _client(staff.router, LIMITED).post(
        "/api/staff/20/onboarding/external-confirm",
        headers={"Idempotency-Key": "abcdefgh1"},
        json={"companyId": OTHER, "staffId": 20, "confirmationToken": "t" * 40, "source": "test"},
    )
    assert response.status_code == 403, response.text
    confirm.assert_not_awaited()


@pytest.fixture
def bcp_env(monkeypatch):
    monkeypatch.setattr(webhook_monitor, "log_incoming_webhook", AsyncMock())
    create = AsyncMock(return_value={"id": 5, "started_at": NOW})
    monkeypatch.setattr(bcp.bcp_repo, "get_plan_by_company", AsyncMock(return_value={"id": 9}))
    monkeypatch.setattr(bcp.bcp_repo, "get_active_incident", AsyncMock(return_value=None))
    monkeypatch.setattr(bcp.bcp_repo, "create_incident", create)
    monkeypatch.setattr(bcp.bcp_repo, "initialize_checklist_ticks", AsyncMock())
    monkeypatch.setattr(bcp.bcp_repo, "create_event_log_entry", AsyncMock())

    def post(record, company_id):
        monkeypatch.setattr(api_key_deps, "_lookup_api_key", AsyncMock(return_value=record))
        response = _client(bcp.router, record).post(
            "/bcp/api/webhook/incident/start", json={"company_id": company_id, "api_key": "k"}
        )
        return response, create

    return post


@pytest.mark.parametrize("company_id", [OTHER, str(OTHER), "2abc", [OTHER]])
def test_limited_key_cannot_start_other_companys_incident(bcp_env, company_id):
    response, create = bcp_env(LIMITED, company_id)
    assert response.status_code in {400, 403}, response.text
    create.assert_not_awaited()


@pytest.mark.parametrize(("record", "company_id"), [(LIMITED, OWN), (LIMITED, "1"), (UNLIMITED, OTHER)])
def test_permitted_key_starts_incident(bcp_env, record, company_id):
    response, create = bcp_env(record, company_id)
    assert response.status_code == 200, response.text
    create.assert_awaited_once()


@pytest.mark.parametrize(
    ("record", "service_companies", "expected"),
    [
        (LIMITED, [OWN], 200),
        (LIMITED, [OTHER], 403),
        (LIMITED, [OWN, OTHER], 403),
        (LIMITED, [], 403),  # no companies means every company sees the service
        (UNLIMITED, [OTHER], 200),
        (UNLIMITED, [], 200),
    ],
)
def test_service_status_update_respects_key_companies(monkeypatch, record, service_companies, expected):
    service = {
        "id": 4, "name": "Mail", "status": "operational", "company_ids": service_companies,
        "is_active": True, "display_order": 0, "created_at": NOW, "updated_at": NOW,
    }
    update = AsyncMock(return_value=service)
    monkeypatch.setattr(service_status.service_status_service, "get_service", AsyncMock(return_value=service))
    monkeypatch.setattr(service_status.service_status_service, "update_service_status", update)

    path = f"{service_status.router.prefix}/services/4/status"
    response = _client(service_status.router, record).patch(path, json={"status": "outage"})

    assert response.status_code == expected, response.text
    assert update.await_count == (1 if expected == 200 else 0)


@pytest.mark.parametrize(("record", "expected"), [(LIMITED, 403), (UNLIMITED, 200)])
def test_trmm_sync_respects_key_companies(monkeypatch, record, expected):
    device = {"id": 6, "company_id": OTHER, "status": "active"}
    sync = AsyncMock(return_value=11)
    monkeypatch.setattr(tray.tray_repo, "get_device_by_uid", AsyncMock(return_value=device))
    monkeypatch.setattr(tray.asset_importer, "sync_tactical_agent", sync)

    response = _client(tray.router, record).post(
        "/api/tray/trmm-sync", json={"tray_agent_id": "tray-device-1", "agent_id": "agent-1"}
    )
    assert response.status_code == expected, response.text
    assert sync.await_count == (1 if expected == 200 else 0)
