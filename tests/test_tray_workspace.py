"""The tray settings workspace (/admin/tray) and its redirects from old URLs."""
from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import jinja2
import pytest
from starlette.datastructures import URL
from starlette.requests import Request
from starlette.responses import HTMLResponse

from app import main

TEMPLATES = Path("app/templates")
STUB_BASE = (
    "{% block header_actions %}{% endblock %}{% block content %}{% endblock %}"
    "{% block scripts %}{% endblock %}"
)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _env() -> jinja2.Environment:
    env = jinja2.Environment(
        loader=jinja2.ChoiceLoader(
            [jinja2.DictLoader({"base.html": STUB_BASE}), jinja2.FileSystemLoader(str(TEMPLATES))]
        ),
        autoescape=True,
    )
    env.globals["static_url"] = lambda path: path
    return env


def _tray(**overrides: Any) -> dict[str, Any]:
    tray: dict[str, Any] = {
        "devices": {
            "devices": [
                {"id": 1, "hostname": "PC-1", "device_uid": "u1", "status": "active",
                 "company_name": "Acme Pty Ltd"},
                {"id": 2, "hostname": "PC-2", "device_uid": "u2", "status": "revoked"},
            ],
            "filters": {"search": "", "status": ""},
            "matrix_enabled": False,
            "tray_release": {"version": "1.2.3", "loaded_assets": []},
            "outdated_device_count": 0,
        },
        "tokens": {
            "tokens": [], "show_revoked": False, "hidden_revoked_count": 2, "companies": [],
            "new_token": None, "now_iso": "", "portal_url": "https://p", "trmm_token_field_name": "F",
        },
        "links": {
            "links": [], "companies": [], "show_revoked": False, "hidden_revoked_count": 0,
            "release_tag": "v1.2.3", "macos_available": True, "expiry_choices": [(30, "30 days")],
            "default_expiry": 30,
        },
        "configurations": {"configurations": [{"id": 4, "name": "Default", "scope": "global",
                                               "enabled": True, "version": 2, "updated_at": ""}]},
        "questions": {"questions": [], "companies": [], "success_message": "Question created.",
                      "error_message": None},
        "versions": {"versions": [], "server_installers": []},
        "diagnostics": {"bundles": []},
        "branding": {"current_path": None, "tooltip_name": "", "default_tooltip_name": "MyPortal Helpdesk"},
    }
    tray.update(overrides)
    return tray


def _render(*, super_admin: bool = True, query: str = "", **overrides: Any) -> str:
    tray = _tray(**overrides)
    if not super_admin:
        tray = {"devices": tray["devices"]}
    return _env().get_template("admin/tray/index.html").render(
        tray=tray,
        current_user={"is_super_admin": super_admin},
        csrf_token="t",
        request=SimpleNamespace(url=URL(f"https://portal.test/admin/tray{query}")),
    )


SECTIONS = (
    "devices", "diagnostics", "deployment-urls", "install-tokens", "versions",
    "menu-configurations", "ticket-questions", "tray-icon", "clean-up",
)


def test_workspace_renders_every_section_with_a_nav_link():
    html = _render()

    assert "data-ae-workspace" in html
    for key in SECTIONS:
        assert f'href="#{key}" data-ae-link="{key}"' in html, key
        assert f'id="{key}" data-ae-section="{key}"' in html, key
    assert "asset_edit_sections.js" in html
    # The old pages' Actions-menu links are now sections, not separate pages.
    assert 'href="/admin/tray/devices"' not in html
    assert 'href="/admin/tray/install-tokens"' not in html
    assert "Question created." in html
    # layout.js confirms forms, so destructive buttons rely on their form's data-confirm.
    assert not re.search(r"<button[^>]*data-confirm", html)
    assert 'action="/admin/tray/devices/bulk-delete-revoked" class="form" data-confirm=' in html


def test_workspace_toggles_keep_the_section_and_drop_one_time_tokens():
    html = _render(query="?new_token=secret&search=pc")

    toggle = re.search(r'href="([^"]+)#install-tokens" aria-pressed="false"', html)
    assert toggle, html
    assert "new_token" not in toggle.group(1)
    assert "search=pc" in toggle.group(1)
    assert "show_revoked_tokens=true" in toggle.group(1)


def test_device_list_shows_each_device_company():
    html = _render()

    assert '<th scope="col" data-sort="string">Company</th>' in html
    assert '<td data-value="acme pty ltd">Acme Pty Ltd</td>' in html
    # PC-2 has no company, so its cell shows a dash.
    assert '<td data-value="">—</td>' in html


def test_deployment_url_list_uses_the_standard_table_sorting_and_filters():
    links = {
        **_tray()["links"],
        "links": [{
            "id": 7, "company_name": "Acme Pty Ltd", "label": "Acme deployment", "url": "https://p/d/x",
            "status": "active", "expires_at": "2026-12-01T00:00:00Z", "download_count": 3,
            "last_downloaded_at": None, "created_at": "2026-10-01T00:00:00Z",
            "build": {"status": "ready", "release_tag": "v1.2.3"}, "provisioning_enabled": False,
        }],
    }
    html = _render(links=links)

    assert 'id="tray-deployment-links" data-table data-table-id="tray-deployment-links"' in html
    assert 'data-table-filter="tray-deployment-links"' in html
    assert '<th scope="col" data-sort="string" data-filter-options="multiple">Status</th>' in html
    assert '<th scope="col" data-sort="number">Downloads</th>' in html
    assert '<th scope="col" data-column-filter-disabled>URL</th>' in html
    assert '<td data-value="acme pty ltd">Acme Pty Ltd</td>' in html
    assert '<td data-value="ready">' in html
    assert '<td data-value="3">3</td>' in html
    assert '<td data-value="2026-10-01T00:00:00Z"><span data-utc=' in html


def test_technicians_see_only_the_device_section():
    html = _render(super_admin=False)

    assert 'data-ae-section="devices"' in html
    for key in SECTIONS[1:]:
        assert f'data-ae-section="{key}"' not in html, key
    # Device actions post to super-admin-only routes, so technicians get none.
    assert "/admin/tray/devices/1/revoke" not in html
    assert "/admin/tray/devices/2/delete" not in html


def test_configuration_editor_is_a_sectioned_workspace_with_a_save_bar():
    html = _env().get_template("admin/tray/configuration_form.html").render(
        heading="Edit configuration: Default",
        form_action="/admin/tray/configurations/4",
        config={"name": "Default", "scope": "global", "enabled": True, "payload_json": "[]"},
        trmm_scripts=[], rmm_scripts=[], companies=[], csrf_token="t",
    )

    assert 'data-ae-form="tray-config-form"' in html
    for key in ("general", "menu-items", "display-text", "environment", "branding"):
        assert f'data-ae-section="{key}"' in html, key
    for name in ("name", "scope", "scope_ref_id", "enabled", "display_text", "env_allowlist",
                 "branding_icon_url", "payload_json"):
        assert re.search(rf'name="{name}" form="tray-config-form"', html), name
    assert "data-ae-savebar" in html and "data-ae-discard" in html
    assert "js/tray_configuration_form.js" in html
    script = Path("app/static/js/tray_configuration_form.js").read_text(encoding="utf-8")
    assert "ae:discarded" in script


@pytest.mark.parametrize(
    ("payload", "enabled", "expected"),
    [
        ([], False, (False, False)),
        ([{"type": "submit_syncro_ticket"}, {"type": "TRMM_Script"}], False, (True, True)),
        ([], True, (True, True)),
    ],
)
def test_configuration_editor_keeps_existing_integration_actions(payload, enabled, expected):
    html = _env().get_template("admin/tray/configuration_form.html").render(
        config={"payload_json": json.dumps(payload)},
        trmm_scripts=[], rmm_scripts=[], companies=[],
        syncro_enabled=enabled, trmm_enabled=enabled,
    )

    config = json.loads(re.search(r'id="tray-config-targeting-config">(.*?)</script>', html, re.S)[1])
    assert (config["allowSyncroTicket"], config["allowTrmmScript"]) == expected


def _request(path: str, query: str = "") -> Request:
    scope = {
        "type": "http", "method": "GET", "path": path, "query_string": query.encode(),
        "headers": [], "scheme": "http", "server": ("testserver", 80),
    }

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    return Request(scope, receive)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("handler", "path", "query", "location"),
    [
        ("admin_tray_devices_page", "/admin/tray/devices", "search=pc&status=active",
         "/admin/tray?search=pc&status=active#devices"),
        ("admin_tray_install_tokens_page", "/admin/tray/install-tokens", "show_revoked=true",
         "/admin/tray?show_revoked_tokens=true#install-tokens"),
        ("admin_tray_deployment_links_page", "/admin/tray/deployment-links", "show_revoked=true",
         "/admin/tray?show_revoked_links=true#deployment-urls"),
        ("admin_tray_configurations_page", "/admin/tray/configurations", "", "/admin/tray#menu-configurations"),
        ("admin_tray_diagnostics_page", "/admin/tray/diagnostics", "", "/admin/tray#diagnostics"),
        ("admin_tray_versions_page", "/admin/tray/versions", "", "/admin/tray#versions"),
        ("admin_tray_branding_page", "/admin/tray/branding", "", "/admin/tray#tray-icon"),
        ("admin_tray_ticket_questions_page", "/admin/tray/ticket-questions", "success=Saved",
         "/admin/tray?success=Saved#ticket-questions"),
    ],
)
async def test_old_tray_pages_redirect_to_their_section(handler, path, query, location):
    response = await getattr(main, handler)(_request(path, query))

    assert response.status_code == 303
    assert response.headers["location"] == location


@pytest.mark.anyio
async def test_workspace_loads_only_devices_for_technicians(monkeypatch):
    monkeypatch.setattr(
        main, "_require_authenticated_user",
        AsyncMock(return_value=({"id": 2, "is_helpdesk_technician": True}, None)),
    )
    monkeypatch.setattr(main, "_tray_devices_context", AsyncMock(return_value={"devices": []}))
    tokens = AsyncMock()
    monkeypatch.setattr(main, "_tray_install_tokens_context", tokens)
    captured: dict[str, Any] = {}

    async def fake_render(template_name, request, user, *, extra):
        captured.update(template=template_name, extra=extra)
        return HTMLResponse("ok")

    monkeypatch.setattr(main, "_render_template", fake_render)

    await main.admin_tray_workspace_page(_request("/admin/tray"))

    assert captured["template"] == "admin/tray/index.html"
    assert set(captured["extra"]["tray"]) == {"devices"}
    tokens.assert_not_called()


@pytest.mark.anyio
async def test_device_search_matches_company_name(monkeypatch):
    from app.repositories import tray as tray_repo
    from app.services import tray_installer as tray_installer_service

    list_mock = AsyncMock(return_value=[
        {"id": 1, "hostname": "PC-1", "device_uid": "u1", "status": "active", "company_name": "Acme"},
        {"id": 2, "hostname": "PC-2", "device_uid": "u2", "status": "active", "company_name": "Globex"},
    ])
    monkeypatch.setattr(tray_repo, "list_devices_with_company", list_mock)
    monkeypatch.setattr(tray_installer_service, "get_cached_latest_release_info", dict)

    context = await main._tray_devices_context({"id": 1}, search="globex", status="active")

    list_mock.assert_awaited_once_with(status="active")
    assert [d["id"] for d in context["devices"]] == [2]


@pytest.mark.anyio
async def test_workspace_redirects_other_users_home(monkeypatch):
    monkeypatch.setattr(
        main, "_require_authenticated_user", AsyncMock(return_value=({"id": 3}, None))
    )

    response = await main.admin_tray_workspace_page(_request("/admin/tray"))

    assert response.status_code == 303
    assert response.headers["location"] == "/"


def test_server_installers_show_whether_they_are_signed():
    installers = [
        {"name": "myportal-tray.msi", "version": "1.2.3", "platform": "windows",
         "download_url": "https://p/static/tray/myportal-tray.msi", "signature": "c2ln"},
        {"name": "myportal-tray.pkg", "version": "1.2.3", "platform": "darwin",
         "download_url": "https://p/static/tray/myportal-tray.pkg", "signature": None},
    ]
    html = _render(versions={"versions": [], "server_installers": installers})

    assert html.count('<span class="status status--success">Signed</span>') == 1
    assert "Not signed yet" in html


def test_rmm_agent_versions_are_published_on_their_own():
    html = _render(versions={
        "versions": [], "server_installers": [],
        "rmm_builds": [{"version": "1.4.0", "platforms": 6, "signed": True},
                       {"version": "1.5.0", "platforms": 6, "signed": False}],
        "rmm_versions": [{"id": 7, "version": "1.4.0", "rollout_percent": 25, "published_at": "2026-01-01"}],
    })

    # An unsigned build is listed but cannot be published.
    assert html.count('action="/admin/tray/rmm-versions"') == 1
    assert 'name="version" value="1.4.0"' in html and 'name="version" value="1.5.0"' not in html
    assert 'action="/admin/tray/rmm-versions/7/rollout"' in html


@pytest.mark.anyio
async def test_publishing_an_rmm_agent_version(monkeypatch):
    from app.services import rmm_agent_deploy

    calls = _FlashCalls(monkeypatch)
    monkeypatch.setattr(main, "_require_super_admin_page", AsyncMock(return_value=({"id": 3}, None)))
    publish = AsyncMock(return_value="1.4.0")
    monkeypatch.setattr(rmm_agent_deploy, "publish_version", publish)
    request = SimpleNamespace(form=AsyncMock(return_value={"version": "1.4.0", "rollout_percent": "500"}))

    response = await main.admin_rmm_agent_version_publish(request)
    assert response.headers["location"] == "/admin/tray#versions"
    publish.assert_awaited_once_with("1.4.0", rollout_percent=100, user_id=3)
    assert calls.flash == ("RMM agent 1.4.0 published.", "success") and len(calls.audit) == 1

    publish.side_effect = rmm_agent_deploy.AgentDeployError("not signed yet")
    await main.admin_rmm_agent_version_publish(request)
    assert calls.flash == ("not signed yet", "error") and len(calls.audit) == 1


def test_header_menu_offers_bulk_installer_rebuilds():
    html = _render()

    menu = html.split('id="tray-workspace-actions"', 1)[1]
    for scope, label in (("failed", "Rebuild failed"), ("outdated", "Rebuild outdated"), ("all", "Rebuild all")):
        assert f'action="/admin/tray/deployment-links/bulk-rebuild/{scope}"' in menu, scope
        assert f"<span>{label}</span>" in menu, label
    assert re.search(r'action="/admin/tray/deployment-links/bulk-rebuild/all"[^>]*data-confirm=', menu)
    assert 'name="_csrf" value="t"' in menu


def test_technicians_do_not_see_bulk_rebuilds():
    assert "bulk-rebuild" not in _render(super_admin=False)


def _update_all_button(html: str) -> str:
    menu = html.split('id="tray-workspace-actions"', 1)[1]
    form = menu.split('action="/admin/tray/devices/bulk-update-outdated"', 1)[1].split("</form>", 1)[0]
    assert "data-confirm=" in form
    assert "<span>Update all outdated agents</span>" in form
    return re.search(r"<button[^>]*>", form).group(0)


def _devices(**overrides: Any) -> dict[str, Any]:
    return {**_tray()["devices"], **overrides}


def test_update_all_outdated_agents_is_in_the_header_menu_only():
    html = _render(devices=_devices(outdated_device_count=3))

    assert "disabled" not in _update_all_button(html)
    assert html.count("bulk-update-outdated") == 1
    for removed in ("Server tray release", "Loaded installers", "Agent updates"):
        assert removed not in html, removed
    assert "bulk-update-outdated" not in _render(super_admin=False)


def test_update_all_outdated_agents_is_disabled_when_there_is_nothing_to_start():
    assert "disabled" in _update_all_button(_render())

    rollout = SimpleNamespace(running=True, processed=2, total=5)
    html = _render(devices=_devices(outdated_device_count=3, update_rollout=rollout))
    assert "disabled" in _update_all_button(html)
    assert "Updating agents: 2 of 5 done" in html

    # A filter can hide the outdated devices, but the update still covers them.
    filtered = _devices(filters={"search": "pc-1", "status": ""})
    assert "disabled" not in _update_all_button(_render(devices=filtered))


class _FlashCalls:
    def __init__(self, monkeypatch):
        self.flash: tuple[str, str] | None = None
        self.audit: list[dict[str, Any]] = []
        real = main.flash_redirect

        def flash(url, message, variant="info", **kwargs):
            self.flash = (message, variant)
            return real(url, message, variant, **kwargs)

        async def audit(**kwargs):
            self.audit.append(kwargs)

        async def admin(request):
            return {"id": 1, "is_super_admin": True}, None

        monkeypatch.setattr(main, "flash_redirect", flash)
        monkeypatch.setattr(main.audit_service, "log_action", audit)
        monkeypatch.setattr(main, "_require_super_admin_page", admin)


@pytest.mark.anyio
@pytest.mark.parametrize("scope, queued, message, variant, audited", [
    ("failed", 2, "Queued Windows installer builds for 2 failed deployment URLs.", "success", True),
    ("outdated", 1, "Queued Windows installer builds for 1 outdated deployment URL.", "success", True),
    ("all", 0, "No active deployment URLs need a rebuild.", "info", False),
])
async def test_bulk_rebuild_route(monkeypatch, scope, queued, message, variant, audited):
    from app.services import tray_deployment_builds

    calls = _FlashCalls(monkeypatch)
    queue = AsyncMock(return_value=queued)
    monkeypatch.setattr(tray_deployment_builds, "queue_rebuilds", queue)
    monkeypatch.setattr(tray_deployment_builds, "current_release_tag", lambda: "v1.2.3")

    response = await main.admin_tray_bulk_rebuild_deployment_links(scope, SimpleNamespace())

    assert response.status_code == 303
    assert response.headers["location"] == "/admin/tray#deployment-urls"
    queue.assert_awaited_once_with(scope)
    assert calls.flash[0].startswith(message) and calls.flash[1] == variant
    assert bool(calls.audit) is audited
    if audited:
        assert calls.audit[0]["new_value"] == {"scope": scope, "queued": queued}


@pytest.mark.anyio
@pytest.mark.parametrize("scope, release, message", [
    ("everything", "v1.2.3", "Unknown rebuild option."),
    ("outdated", None, "No tray release is cached on this server"),
])
async def test_bulk_rebuild_route_rejects_without_queueing(monkeypatch, scope, release, message):
    from app.services import tray_deployment_builds

    calls = _FlashCalls(monkeypatch)
    queue = AsyncMock(return_value=0)
    monkeypatch.setattr(tray_deployment_builds, "queue_rebuilds", queue)
    monkeypatch.setattr(tray_deployment_builds, "current_release_tag", lambda: release)

    await main.admin_tray_bulk_rebuild_deployment_links(scope, SimpleNamespace())

    queue.assert_not_awaited()
    assert calls.flash[0].startswith(message) and calls.flash[1] == "error"
