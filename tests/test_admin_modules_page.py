import pytest
from fastapi.testclient import TestClient

import app.main as main_module
from app.core.database import db
from app.main import app, modules_service, scheduler_service


@pytest.fixture(autouse=True)
def mock_startup(monkeypatch):
    async def fake_connect():
        return None

    async def fake_disconnect():
        return None

    async def fake_run_migrations():
        return None

    async def fake_start():
        return None

    async def fake_stop():
        return None

    monkeypatch.setattr(db, "connect", fake_connect)
    monkeypatch.setattr(db, "disconnect", fake_disconnect)
    monkeypatch.setattr(db, "run_migrations", fake_run_migrations)
    monkeypatch.setattr(scheduler_service, "start", fake_start)
    monkeypatch.setattr(scheduler_service, "stop", fake_stop)
    monkeypatch.setattr(main_module.settings, "enable_csrf", False)
    async def fake_build_operations_center(modules):
        return {
            "summary": {},
            "module_health": [],
            "credential_alerts": [],
            "setup_steps": [],
            "dependency_graph": {"conflicts": [], "graph": []},
        }

    monkeypatch.setattr(
        main_module.integration_operations_service,
        "build_operations_center",
        fake_build_operations_center,
    )


@pytest.fixture
def super_admin_context(monkeypatch):
    async def fake_require_super_admin_page(request):
        return {"id": 1, "email": "admin@example.com", "is_super_admin": True}, None

    monkeypatch.setattr(main_module, "_require_super_admin_page", fake_require_super_admin_page)
    yield


def test_module_enable_checkbox_sets_true(super_admin_context, monkeypatch):
    calls = []

    async def fake_update_module(slug, *, enabled=None, settings=None):
        calls.append((slug, enabled, settings))
        return {"slug": slug, "enabled": enabled, "settings": settings}

    monkeypatch.setattr(modules_service, "update_module", fake_update_module)

    with TestClient(app, follow_redirects=False) as client:
        response = client.post(
            "/admin/modules/ollama",
            data={"enabled": "1"},
        )

    assert response.status_code == 303
    assert calls == [("ollama", True, None)]


def test_module_enable_checkbox_absent_sets_false(super_admin_context, monkeypatch):
    calls = []

    async def fake_update_module(slug, *, enabled=None, settings=None):
        calls.append((slug, enabled, settings))
        return {"slug": slug, "enabled": enabled, "settings": settings}

    monkeypatch.setattr(modules_service, "update_module", fake_update_module)

    with TestClient(app, follow_redirects=False) as client:
        response = client.post(
            "/admin/modules/smtp",
            data={},
        )

    assert response.status_code == 303
    assert calls == [("smtp", False, None)]


def test_modules_page_renders_manage_button_from_module_manage_url(super_admin_context, monkeypatch):
    async def fake_list_modules():
        return [
            {
                "slug": "matrix-chat-auto-assign",
                "name": "Matrix Chat Auto-Assign",
                "description": "Auto-assign Matrix chat rooms to technicians.",
                "enabled": True,
                "settings": {"manage_url": "/admin/matrix-chat/auto-assign"},
            },
            {
                "slug": "smtp",
                "name": "Send Email",
                "description": "Send email notifications.",
                "enabled": True,
                "settings": {},
            },
            {
                "slug": "external-link-module",
                "name": "External Link Module",
                "description": "Should not render external manage link.",
                "enabled": True,
                "settings": {"manage_url": "https://example.com/manage"},
            },
        ]

    monkeypatch.setattr(modules_service, "list_modules", fake_list_modules)

    with TestClient(app) as client:
        response = client.get("/admin/modules")

    assert response.status_code == 200
    assert 'href="/admin/matrix-chat/auto-assign"' in response.text
    assert ">Manage</a>" in response.text
    assert 'href="https://example.com/manage"' not in response.text


def test_modules_page_renders_module_quick_actions_and_helpers(super_admin_context, monkeypatch):
    async def fake_list_modules():
        return [
            {"slug": "syncro", "name": "Syncro", "description": "", "enabled": True, "settings": {}},
            {"slug": "tacticalrmm", "name": "Tactical RMM", "description": "", "enabled": True, "settings": {}},
            {"slug": "smtp2go", "name": "SMTP2Go", "description": "", "enabled": True, "settings": {}},
            {"slug": "trello", "name": "Trello", "description": "", "enabled": True, "settings": {}},
            {"slug": "uptimekuma", "name": "Uptime Kuma", "description": "", "enabled": True, "settings": {}},
            {"slug": "huntress", "name": "Huntress", "description": "", "enabled": True, "settings": {}},
            {"slug": "xero", "name": "Xero", "description": "", "enabled": True, "settings": {}},
        ]

    monkeypatch.setattr(modules_service, "list_modules", fake_list_modules)

    with TestClient(app) as client:
        response = client.get("/admin/modules")

    assert response.status_code == 200
    assert 'action="/admin/syncro/import-companies"' in response.text
    assert 'action="/admin/modules/tacticalrmm/push-companies"' in response.text
    assert 'action="/admin/modules/tacticalrmm/pull-companies"' in response.text
    assert "/api/webhooks/smtp2go/events" in response.text
    assert "/api/integration-modules/trello/webhook" in response.text
    assert "/api/integration-modules/uptimekuma/alerts" in response.text
    assert "/api/integration-modules/huntress/callback" in response.text
    assert "SAT Callback URL" in response.text
    assert 'data-webhook-url-title="SAT Callback URL"' in response.text
    assert "enter it as the Callback URL in your Huntress SAT configuration" in response.text
    assert "/api/integration-modules/xero/callback" in response.text
    assert "data-webhook-url-open" in response.text
    assert 'id="webhook-url-modal"' in response.text
    assert '>Webhook URL</a>' not in response.text
    assert 'href="/api/integration-modules/xero/tenants"' in response.text


def test_modules_page_renders_operations_center(super_admin_context, monkeypatch):
    async def fake_list_modules():
        return [
            {"slug": "xero", "name": "Xero", "description": "", "enabled": True, "settings": {}},
        ]

    async def fake_build_operations_center(modules):
        assert modules and modules[0]["slug"] == "xero"
        return {
            "summary": {
                "enabled_modules": 1,
                "healthy_modules": 0,
                "warning_modules": 1,
                "setup_modules": 0,
                "degraded_modules": 0,
                "failed_webhooks": 2,
                "task_conflicts": 1,
            },
            "module_health": [
                {
                    "name": "Xero",
                    "status_key": "warning",
                    "status_label": "Credential warning",
                    "slo_achieved_percent": 95.0,
                    "slo_target_percent": 99,
                    "error_budget_total": 1,
                    "error_budget_used": 2,
                    "error_budget_overrun": 1,
                    "error_budget_remaining": 0,
                    "scheduled_task_count": 2,
                    "failed_webhook_count": 2,
                    "missing_fields": [],
                    "warnings": [{"message": "Access token expires in 2 day(s)"}],
                }
            ],
            "credential_alerts": [
                {
                    "module_name": "Xero",
                    "severity": "warning",
                    "message": "Access token expires in 2 day(s)",
                    "expires_at_iso": "2026-09-18T00:00:00+00:00",
                }
            ],
            "setup_steps": [
                {
                    "module_name": "Xero",
                    "issues": ["Create at least one scheduled task"],
                    "action_url": "/admin/modules",
                }
            ],
            "dependency_graph": {
                "conflicts": [
                    {
                        "severity": "warning",
                        "summary": "Near-simultaneous xero jobs",
                        "detail": "Sync invoices and send invoices overlap.",
                    }
                ],
                "graph": [
                    {
                        "name": "Sync invoices",
                        "command": "sync_to_xero",
                        "company_name": "All companies",
                        "module_slugs": ["xero"],
                        "next_run_iso": "2026-09-17T02:00:00+00:00",
                        "conflict_count": 1,
                        "related_tasks": ["Send invoices"],
                    }
                ],
            },
        }

    monkeypatch.setattr(modules_service, "list_modules", fake_list_modules)
    monkeypatch.setattr(
        main_module.integration_operations_service,
        "build_operations_center",
        fake_build_operations_center,
    )

    with TestClient(app) as client:
        response = client.get("/admin/modules")

    assert response.status_code == 200
    html = response.text
    assert "Integration health center" in html
    assert "Open dead-letter queue" in html
    assert "Credential expiry warnings" in html
    assert "Integration setup wizard" in html
    assert "Scheduled task dependency graph" in html
    assert "95.0% / 99%" in html
    assert "Access token expires in 2 day(s)" in html
    assert 'id="modules-actions-menu"' in html
    # The operations views are sections of the settings workspace, after the module list.
    for key in ("modules", "health", "credentials", "setup", "dependencies"):
        assert f'data-ae-section="{key}"' in html and f'data-ae-link="{key}"' in html, key
    assert "data-operations-modal-open" not in html
    assert html.index('id="modules-health"') > html.index('id="modules-table"')


def test_modules_page_shows_env_disable_name(super_admin_context, monkeypatch):
    async def fake_list_modules():
        return [
            {
                "slug": "tacticalrmm",
                "name": "Tactical RMM",
                "description": "Device management.",
                "enabled": True,
                "settings": {},
            }
        ]

    monkeypatch.setattr(modules_service, "list_modules", fake_list_modules)

    with TestClient(app) as client:
        response = client.get("/admin/modules")

    assert response.status_code == 200
    assert ">.env module name</th>" in response.text
    assert '<code>tacticalrmm</code>' in response.text


def test_unifi_talk_contact_actions_render_and_sync_button_queues(super_admin_context, monkeypatch):
    from unittest.mock import AsyncMock

    from app.services import audit as audit_service
    from app.services import unifi_talk_contact_sync

    module = {"slug": "unifi-talk", "name": "Unifi Talk", "description": "", "enabled": True, "settings": {}}

    async def fake_list_modules():
        return [module]

    async def fake_get_module(slug, *, redact=True):
        return module

    requested = []
    monkeypatch.setattr(modules_service, "list_modules", fake_list_modules)
    monkeypatch.setattr(modules_service, "get_module", fake_get_module)
    monkeypatch.setattr(unifi_talk_contact_sync, "request_sync", lambda **kw: requested.append(kw))
    monkeypatch.setattr(audit_service, "record", AsyncMock())

    with TestClient(app, follow_redirects=False) as client:
        page = client.get("/admin/modules")
        response = client.post("/admin/modules/unifi-talk/sync-contacts")

    assert page.status_code == 200
    assert 'href="/api/integration-modules/unifi-talk/contacts"' in page.text
    assert 'href="/api/integration-modules/unifi-talk/contacts/sync-preview"' in page.text
    assert 'action="/admin/modules/unifi-talk/sync-contacts"' in page.text
    assert response.status_code == 303
    assert requested == [{"automatic": False}]
