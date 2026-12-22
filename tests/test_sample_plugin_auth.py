"""The bundled sample plugins load by default, so their routes must not leak data."""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.dependencies.auth import get_current_user
from app.security.session import session_manager


def _client(monkeypatch):
    from plugins.custom_dashboard_widget import router

    async def no_session(request, *args, **kwargs):
        return None

    monkeypatch.setattr(session_manager, "load_session", no_session)
    app = FastAPI()
    app.include_router(router)
    return app


def test_dashboard_widget_rejects_anonymous_callers(monkeypatch):
    import plugins.custom_dashboard_widget as plugin

    called = []

    async def fake_count():
        called.append(True)
        return 42

    monkeypatch.setattr(plugin.companies_repo, "count_companies", fake_count)
    app = _client(monkeypatch)

    response = TestClient(app).get("/api/plugins/dashboard-widget")

    assert response.status_code == 401
    assert called == []


def test_dashboard_widget_serves_signed_in_users(monkeypatch):
    import plugins.custom_dashboard_widget as plugin

    async def fake_count():
        return 42

    monkeypatch.setattr(plugin.companies_repo, "count_companies", fake_count)
    app = _client(monkeypatch)
    app.dependency_overrides[get_current_user] = lambda: {"id": 1}

    response = TestClient(app).get("/api/plugins/dashboard-widget")

    assert response.status_code == 200
    assert response.json()["stats"] == {"companies": 42}
