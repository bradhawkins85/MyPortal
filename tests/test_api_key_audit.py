"""Every change made with an API key leaves an audit entry naming the key."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.dependencies import api_keys as api_key_dependencies
from app.api.dependencies.auth import get_optional_user
from app.api.dependencies.database import require_database
from app.api.routes import bcp as bcp_routes
from app.api.routes import service_status as service_status_routes
from app.api.routes import staff as staff_routes
from app.api.routes import tray as tray_routes
from app.api.routes import tray_deployment as tray_deployment_routes
from app.features.receive_sms import routes as sms_routes
from app.repositories import audit_logs as audit_repo
from app.services import audit as audit_service

KEY = {
    "id": 7,
    "key_prefix": "mp_abc",
    "permissions": [],
    "ip_restrictions": [],
}
STAFF = {
    "id": 42,
    "company_id": 10,
    "first_name": "Jane",
    "last_name": "Doe",
    "email": "jane@example.com",
    "enabled": True,
    "is_ex_staff": False,
    "street": "1 Private Road",
    "onboarding_status": "approved",
    "onboarding_complete": True,
    "approval_status": "approved",
    "verification_code": "998877",
    "custom_fields": {},
    "workflow_status": None,
}


@pytest.fixture
def rows(monkeypatch):
    create = AsyncMock()
    monkeypatch.setattr(audit_repo, "create_audit_log", create)
    return lambda: [call.kwargs for call in create.await_args_list]


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(
        api_key_dependencies.api_key_repo, "get_api_key_record", AsyncMock(return_value=dict(KEY))
    )
    monkeypatch.setattr(api_key_dependencies.api_key_repo, "record_api_key_usage", AsyncMock())
    app = FastAPI()
    for module in (
        bcp_routes,
        service_status_routes,
        staff_routes,
        tray_routes,
        tray_deployment_routes,
        sms_routes,
    ):
        app.include_router(module.router)
    app.dependency_overrides[require_database] = lambda: None
    app.dependency_overrides[get_optional_user] = lambda: None
    return TestClient(app, headers={"x-api-key": "secret-value"})


@pytest.fixture
def staff(monkeypatch):
    repo = staff_routes.staff_repo
    record = dict(STAFF)
    monkeypatch.setattr(repo, "get_staff_by_id", AsyncMock(side_effect=lambda _id: dict(record)))
    monkeypatch.setattr(repo, "create_staff", AsyncMock(return_value=dict(STAFF)))
    monkeypatch.setattr(repo, "delete_staff", AsyncMock())
    monkeypatch.setattr(
        repo,
        "update_staff",
        AsyncMock(side_effect=lambda _id, **fields: record.update(fields) or dict(record)),
    )
    monkeypatch.setattr(
        staff_routes.staff_custom_fields_repo, "set_staff_field_values_by_name", AsyncMock()
    )
    workflow = staff_routes.staff_onboarding_workflow_service
    monkeypatch.setattr(workflow, "enqueue_staff_onboarding_workflow", AsyncMock())
    monkeypatch.setattr(workflow, "get_staff_workflow_status", AsyncMock(return_value=None))
    phones = staff_routes.staff_phone_numbers_repo
    phone = {"id": 3, "staff_id": 42, "label": "Desk", "phone": "0755500000"}
    monkeypatch.setattr(phones, "create", AsyncMock(return_value=phone))
    monkeypatch.setattr(phones, "update", AsyncMock(return_value=phone))
    monkeypatch.setattr(phones, "delete", AsyncMock(return_value=True))


def _only(rows, action):
    matching = [row for row in rows() if row["action"] == action]
    assert len(matching) == 1, [row["action"] for row in rows()]
    row = matching[0]
    assert row["metadata"]["api_key_id"] == 7
    assert row["metadata"]["source"] == "api_key"
    assert row["api_key"] == "mp_abc"
    return row


def test_staff_create_update_and_delete_are_audited(client, staff, rows):
    body = {"companyId": 10, "firstName": "Jane", "lastName": "Doe", "email": "jane@example.com"}
    assert client.post("/api/staff", json=body).status_code == 201
    created = _only(rows, "staff.create")
    assert created["entity_id"] == 42
    assert created["metadata"]["company_id"] == 10
    assert created["new_value"]["email"] == "jane@example.com"

    response = client.put("/api/staff/42", json={"lastName": "Smith", "street": "2 Hidden Lane"})
    assert response.status_code == 200, response.text
    updated = _only(rows, "staff.update")
    assert updated["previous_value"] == {"last_name": "Doe"}
    assert updated["new_value"] == {"last_name": "Smith"}
    assert updated["metadata"]["changed_fields"] == ["last_name", "street"]

    assert client.delete("/api/staff/42").status_code == 204
    deleted = _only(rows, "staff.delete")
    assert deleted["previous_value"]["last_name"] == "Smith"

    # Home addresses and the identity check code stay out of the audit log.
    for secret in ("Private Road", "Hidden Lane", "998877"):
        assert secret not in str(rows())


def test_an_address_only_staff_update_is_still_audited(client, staff, rows):
    assert client.put("/api/staff/42", json={"street": "2 Hidden Lane"}).status_code == 200
    assert _only(rows, "staff.update")["metadata"]["changed_fields"] == ["street"]


def test_staff_phone_number_changes_are_audited(client, staff, rows):
    body = {"label": "Desk", "phone": "0755500000"}
    assert client.post("/api/staff/42/phone-numbers", json=body).status_code == 201
    assert client.put("/api/staff/42/phone-numbers/3", json=body).status_code == 200
    assert client.delete("/api/staff/42/phone-numbers/3").status_code == 204
    for action in ("create", "update", "delete"):
        row = _only(rows, f"staff.phone_number.{action}")
        assert row["entity_id"] == 42
        assert row["metadata"]["phone_number_id"] == 3


def test_trmm_sync_is_audited(client, monkeypatch, rows):
    device = {"id": 5, "company_id": 10, "status": "active"}
    monkeypatch.setattr(tray_routes.tray_repo, "get_device_by_uid", AsyncMock(return_value=device))
    monkeypatch.setattr(
        tray_routes.asset_importer, "sync_tactical_agent", AsyncMock(return_value=88)
    )
    response = client.post(
        "/api/tray/trmm-sync", json={"tray_agent_id": "uid-1", "agent_id": "agent-1"}
    )
    assert response.status_code == 200, response.text
    row = _only(rows, "tray.trmm.link")
    assert row["entity_id"] == 5
    assert row["metadata"]["asset_id"] == 88


def test_inbound_sms_is_audited_without_its_content(client, monkeypatch, rows):
    filed = SimpleNamespace(
        action="created", ticket_id=99, reply_id=None, sms_day=SimpleNamespace(isoformat=lambda: "2026-12-01")
    )
    monkeypatch.setattr(sms_routes, "file_inbound_sms", AsyncMock(return_value=filed))
    monkeypatch.setattr(sms_routes, "_log_tasker_message", AsyncMock())
    monkeypatch.setattr(sms_routes, "_decode_message", lambda value: value)
    monkeypatch.setattr(
        sms_routes, "_parse_sms_datetime", lambda *_: (None, filed.sms_day)
    )
    for dependency in sms_routes.router.dependencies:
        client.app.dependency_overrides[dependency.dependency] = lambda: None
    paths = [route.path for route in sms_routes.router.routes]
    response = client.post(
        next(path for path in paths if path.endswith("/inbound")),
        json={
            "type": "SMSIn", "from": "+61400000000", "name": "Sam",
            "message": "private words", "date": "x", "time": "x",
        },
    )
    assert response.status_code == 201, response.text
    row = _only(rows, "sms.receive")
    assert row["entity_id"] == 99
    assert "private words" not in str(row)
    assert "61400000000" not in str(row)


def test_build_agent_changes_are_audited(client, monkeypatch, rows):
    from app.api.dependencies.api_keys import require_api_key

    def scoped(request: tray_deployment_routes.Request):
        request.state.api_key_id = 7
        request.state.api_key_label = "mp_abc"
        return {**KEY, "permissions": [{"path": "x", "methods": ["POST"]}]}

    client.app.dependency_overrides[require_api_key] = scoped
    builds = tray_deployment_routes.builds
    monkeypatch.setattr(
        builds, "claim_next_build", AsyncMock(return_value={"id": 4, "release_tag": "v1"})
    )
    monkeypatch.setattr(builds, "save_artifact", AsyncMock(return_value="ab" * 32))
    monkeypatch.setattr(builds, "complete_build", AsyncMock())
    monkeypatch.setattr(builds, "fail_build", AsyncMock())
    monkeypatch.setattr(
        tray_deployment_routes.tray_deployment, "resolve_portal_url", lambda _r: "https://p.example"
    )
    base = "/api/tray/build-agent/jobs"
    claim = next(
        r.path for r in tray_deployment_routes.router.routes if r.name == "build_agent_claim"
    )
    assert client.post(claim).status_code == 200
    assert client.put(f"{base}/4/artifacts/msi", content=b"x").status_code == 200
    assert client.post(
        f"{base}/4/complete", json={"provisioning_password": "hunter2hunter2"}
    ).status_code == 200
    assert client.post(f"{base}/4/fail", json={"error": "broke"}).status_code == 200
    for action in ("claim", "upload", "complete", "fail"):
        assert _only(rows, f"tray.build.{action}")["entity_id"] == 4
    assert "hunter2" not in str(rows())


def test_service_status_changes_are_audited(client, monkeypatch, rows):
    service = {"id": 6, "name": "Email", "status": "outage", "status_message": "Down"}
    monkeypatch.setattr(
        service_status_routes.service_status_service,
        "update_service_status",
        AsyncMock(return_value=service),
    )
    response = client.patch(
        "/api/service-status/services/6/status", json={"status": "outage", "statusMessage": "Down"}
    )
    assert response.status_code == 200, response.text
    row = _only(rows, "service_status.status.update")
    assert row["entity_id"] == 6
    assert row["metadata"]["status"] == "outage"


@pytest.mark.parametrize("in_body", [True, False])
def test_incidents_started_by_webhook_are_audited(client, monkeypatch, rows, in_body):
    from app.services import webhook_monitor

    monkeypatch.setattr(webhook_monitor, "log_incoming_webhook", AsyncMock())
    repo = bcp_routes.bcp_repo
    monkeypatch.setattr(repo, "get_plan_by_company", AsyncMock(return_value={"id": 2}))
    monkeypatch.setattr(repo, "get_active_incident", AsyncMock(return_value=None))
    monkeypatch.setattr(
        repo, "create_incident", AsyncMock(return_value={"id": 11, "started_at": None})
    )
    monkeypatch.setattr(repo, "initialize_checklist_ticks", AsyncMock())
    monkeypatch.setattr(repo, "create_event_log_entry", AsyncMock())
    body = {"company_id": 10, "source": "UptimeKuma"}
    if in_body:
        body["api_key"] = "secret-value"
        client.headers.pop("x-api-key")
    response = client.post("/bcp/api/webhook/incident/start", json=body)
    assert response.status_code == 200, response.text
    row = _only(rows, "bcp.incident.start")
    assert row["entity_id"] == 11
    assert row["metadata"]["company_id"] == 10


@pytest.mark.anyio
async def test_the_audit_service_adds_the_key_from_the_request(rows):
    request = SimpleNamespace(
        state=SimpleNamespace(api_key_id=7, api_key_label="mp_abc"), headers={}, client=None
    )
    await audit_service.record(
        action="thing.update", request=request, metadata={"api_key_id": 1, "note": "x"}
    )
    await audit_service.log_action(action="thing.update", user_id=None, request=request)
    for row in rows():
        assert row["metadata"]["api_key_id"] == 7
        assert row["api_key"] == "mp_abc"


@pytest.mark.anyio
async def test_the_audit_service_leaves_other_requests_alone(rows):
    request = SimpleNamespace(state=SimpleNamespace(), headers={}, client=None)
    await audit_service.log_action(action="thing.update", user_id=1, request=request)
    assert rows()[0]["metadata"] is None
    assert rows()[0]["api_key"] is None
