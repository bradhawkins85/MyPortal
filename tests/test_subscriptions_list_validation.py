"""Listing subscriptions without a company is a clear 400, not a server error."""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.dependencies.auth import get_current_user
from app.api.dependencies.database import require_database
from app.api.routes import subscriptions as subscription_routes


@pytest.fixture
def listed(monkeypatch):
    rows = AsyncMock(return_value=[])
    monkeypatch.setattr(subscription_routes.subscriptions_repo, "list_subscriptions", rows)
    return rows


def _client(user):
    app = FastAPI()
    app.include_router(subscription_routes.router)
    app.dependency_overrides[require_database] = lambda: None
    app.dependency_overrides[get_current_user] = lambda: user
    return TestClient(app)


@pytest.mark.parametrize("query", ["", "?status=active"])
def test_a_customer_must_name_the_company(listed, query):
    client = _client({"id": 5, "is_super_admin": False})
    response = client.get(f"{subscription_routes.router.prefix}{query}")
    assert response.status_code == 400
    assert response.json() == {"detail": "customerId is required"}
    listed.assert_not_awaited()


def test_the_status_filter_still_works(listed):
    client = _client({"id": 1, "is_super_admin": True})
    response = client.get(f"{subscription_routes.router.prefix}?status=active")
    assert response.status_code == 200
    assert listed.await_args.kwargs["status"] == "active"
