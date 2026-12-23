"""Staff created without a status are approved, instead of failing on a null."""
from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.dependencies.api_keys import get_optional_api_key
from app.api.dependencies.auth import get_optional_user
from app.api.dependencies.database import require_database
from app.api.routes import staff as staff_routes

BODY = {"companyId": 10, "firstName": "Jane", "lastName": "Doe", "email": "jane@example.com"}


@pytest.fixture
def create(monkeypatch):
    """Post a body to the endpoint and return the fields that would be saved."""
    saved = AsyncMock(
        side_effect=lambda **fields: {"id": 42, "is_ex_staff": False, "custom_fields": {}, **fields}
    )
    monkeypatch.setattr(staff_routes.staff_repo, "create_staff", saved)
    monkeypatch.setattr(staff_routes.staff_repo, "get_staff_by_id", AsyncMock(return_value=None))
    monkeypatch.setattr(
        staff_routes.staff_custom_fields_repo, "set_staff_field_values_by_name", AsyncMock()
    )
    monkeypatch.setattr(staff_routes.audit_service, "record_create", AsyncMock())
    workflow = staff_routes.staff_onboarding_workflow_service
    monkeypatch.setattr(workflow, "enqueue_staff_onboarding_workflow", AsyncMock())
    monkeypatch.setattr(workflow, "get_staff_workflow_status", AsyncMock(return_value=None))
    app = FastAPI()
    app.include_router(staff_routes.router)
    app.dependency_overrides[require_database] = lambda: None
    app.dependency_overrides[get_optional_user] = lambda: None
    app.dependency_overrides[get_optional_api_key] = lambda: {"id": 7}
    client = TestClient(app)

    def post(**extra):
        response = client.post("/api/staff", json={**BODY, **extra})
        assert response.status_code == 201, response.text
        return saved.await_args.kwargs

    return post


@pytest.mark.parametrize(
    "extra",
    [{}, {"onboardingStatus": None, "onboardingComplete": None, "approvalStatus": None}],
    ids=["left out", "sent as null"],
)
def test_missing_statuses_become_approved(create, extra):
    fields = create(**extra)
    assert fields["onboarding_status"] == "approved"
    assert fields["approval_status"] == "approved"
    assert fields["onboarding_complete"] is False
    assert fields["onboarding_completed_at"] is None


def test_statuses_that_are_sent_are_kept(create):
    fields = create(
        onboardingStatus="completed",
        onboardingComplete=True,
        onboardingCompletedAt="2026-12-01T00:00:00Z",
        approvalStatus="pending",
    )
    assert fields["onboarding_status"] == "completed"
    assert fields["approval_status"] == "pending"
    assert fields["onboarding_complete"] is True
    assert fields["onboarding_completed_at"] == datetime(2026, 12, 1, tzinfo=timezone.utc)
