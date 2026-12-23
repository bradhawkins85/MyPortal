"""Bulk actions on the Assets list: a selection column and a header Bulk actions menu."""

from __future__ import annotations

import re
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from jinja2 import Environment, FileSystemLoader

from app.core.list_page import ListPage
from app.features.rmm import routes as rmm_routes
from app.repositories import rmm as rmm_repo, tray as tray_repo
from app.services import tray
from tests.test_rmm_scripts import _enrol, anyio_backend, sqlite_db  # noqa: F401

LISTING = ListPage("/assets", filters={}, sorts=["name"], sort="name", order="asc", default_sort="name",
                   page=1, page_size=50, total=2)
ROOT = Path(__file__).resolve().parents[1] / "app/templates"
STATIC = Path(__file__).resolve().parents[1] / "app/static/js"
IMPORTS = (
    '{% import "rmm/_macros.html" as rmm_ui %}'
    '{% from "macros/header.html" import page_header_overflow with context %}'
    '{% from "macros/tables.html" import pagination, sort_header, sort_state %}'
    '{% import "assets/_action_icons.html" as action_icons %}'
    '{% from "tags/_picker.html" import tag_list %}'
)

AGENT = {
    "id": 10, "company_id": 1, "name": "PC", "rmm_actions": True, "rmm_agent_id": 7, "can_push_rmm_agent": True,
    "rmm_windows": True, "rmm_command_languages": "powershell,cmd", "rmm_uninstall": True,
    "can_health_check": True, "health_check_ready": True,
}
PLAIN = {"id": 11, "company_id": 1, "name": "Printer"}


def _block(name: str):
    source = (ROOT / "assets/index.html").read_text()
    body = source.split("{% block " + name + " %}", 1)[1].split("{% endblock %}", 1)[0]
    env = Environment(loader=FileSystemLoader(ROOT), autoescape=True)
    env.globals["static_url"] = lambda path: path
    return env.from_string(IMPORTS + body)


def _values(**extra):
    assets = extra.pop("assets", [AGENT, PLAIN])
    return {
        "assets": assets,
        "has_assets": True,
        "asset_paging": LISTING.paging,
        "asset_sort": LISTING.sorting,
        "asset_filters": {},
        "asset_filter_options": {},
        "columns": [{"key": "name", "label": "Name", "sort": "string"}],
        "stats": {},
        "is_super_admin": True,
        "can_write_assets": True,
        "can_bulk_actions": True,
        "can_push_rmm_agent": True,
        "rmm_actions": True,
        "rmm_remote_providers": [],
        "rmm_command_languages": [{"value": "powershell", "label": "PowerShell"}],
        "csrf_token": "token",
        **extra,
    }


def _bulk_labels(html: str) -> list[str]:
    menu = html.split('id="asset-bulk-actions"', 1)[1].split("</div>\n", 1)[0]
    return re.findall(r"<span>([^<]+)</span>", menu)


def test_rows_get_a_selection_checkbox_first_with_what_each_device_supports():
    html = _block("content").render(**_values())
    header = html.split("<thead>", 1)[1].split("</thead>", 1)[0]
    assert header.index("data-asset-select-all") < header.index('data-column="name"')
    row = html.split('id="asset-10"', 1)[1].split("</tr>", 1)[0]
    assert row.index('data-asset-select') < row.index('data-column="name"')
    assert 'value="10"' in row and 'aria-label="Select PC"' in row
    for attribute in ('data-bulk-rmm="1"', 'data-bulk-agent-id="7"', 'data-bulk-languages="powershell,cmd"',
                      'data-bulk-windows="1"', 'data-bulk-push="1"', 'data-bulk-upgrade="1"',
                      'data-bulk-health="1"', 'data-bulk-uninstall="1"'):
        assert attribute in row
    plain = html.split('id="asset-11"', 1)[1].split("</tr>", 1)[0]
    assert "data-asset-select" in plain and "data-bulk-rmm" not in plain and "data-bulk-push" not in plain


def test_no_selection_column_without_bulk_access():
    html = _block("content").render(**_values(can_bulk_actions=False))
    assert "data-asset-select" not in html and "data-bulk-" not in html
    source = (ROOT / "assets/index.html").read_text()
    assert "{% if can_bulk_actions %}<script src=\"{{ static_url('/static/js/asset_bulk_actions.js') }}\"" in source


def test_super_admins_get_every_bulk_action():
    html = _block("header_title").render(**_values())
    assert _bulk_labels(html) == [
        "Run script", "Execute command", "Install package", "Check in now", "Run health check",
        "Upgrade agents", "Repair RMM agent", "Wake on LAN", "Uninstall agents", "Delete assets",
    ]
    # Every item starts disabled until devices are selected.
    menu = html.split('id="asset-bulk-actions"', 1)[1]
    assert menu.count('data-asset-bulk="') == menu.count(" disabled") == 10
    assert 'data-rmm-run-assets=""' in menu and 'data-choco-modal-agents=""' in menu
    assert 'data-asset-uninstall=""' in menu and 'data-rmm-command-asset=""' in menu


def test_technicians_cannot_bulk_delete_or_uninstall():
    labels = _bulk_labels(_block("header_title").render(**_values(is_super_admin=False)))
    assert "Delete assets" not in labels and "Uninstall agents" not in labels
    assert {"Run script", "Execute command", "Install package", "Check in now", "Run health check",
            "Upgrade agents", "Repair RMM agent", "Wake on LAN"} <= set(labels)


def test_without_rmm_agents_only_the_general_actions_remain():
    labels = _bulk_labels(_block("header_title").render(**_values(rmm_actions=False, can_push_rmm_agent=False)))
    assert labels == ["Wake on LAN", "Delete assets"]
    assert "Bulk actions" not in _block("header_title").render(**_values(can_bulk_actions=False))


def test_shared_modals_accept_several_devices():
    command = (STATIC / "rmm_command.js").read_text()
    assert "data-rmm-command-shells" in command and "bulk.runEach" in command
    uninstall = (STATIC / "asset_uninstall.js").read_text()
    assert "MyPortalAssetBulk.runEach" in uninstall
    choco = (STATIC / "rmm_choco_install.js").read_text()
    assert "data-choco-modal-agents" in choco and "/api/rmm/chocolatey/push" in choco
    scripts = (STATIC / "rmm_scripts.js").read_text()
    assert "data-rmm-run-assets" in scripts and "state.preselect" in scripts
    bulk = (STATIC / "asset_bulk_actions.js").read_text()
    for endpoint in ("/checkin", "/health-checks", "/agent-upgrade", "/agent-repair", "/api/wol/assets/", "'DELETE', '/assets/'"):
        assert endpoint in bulk


@pytest.mark.anyio
async def test_checkin_api_queues_the_same_audited_job_as_json(sqlite_db, monkeypatch):
    await _enrol(sqlite_db)
    context = AsyncMock(return_value=({"id": None}, {}, 1, True))
    audit = AsyncMock()
    monkeypatch.setattr(rmm_routes, "_context", context)
    monkeypatch.setattr(rmm_routes.audit_service, "record", audit)
    monkeypatch.setattr(tray_repo, "list_active_devices_by_asset_ids", AsyncMock(return_value={}))
    monkeypatch.setattr(tray, "dispatch_device_event", AsyncMock())
    result = await rmm_routes.checkin_now_api(10, None)
    assert isinstance(result["run_id"], int)
    context.assert_awaited_once_with(None, write=True, api=True, asset_id=10)
    assert audit.await_args.kwargs["action"] == "rmm.checkin.queued"
    run = await rmm_repo.get_run(result["run_id"])
    assert run["script_path"] == "agent/checkin"


@pytest.mark.anyio
async def test_company_agent_details_name_each_agent(sqlite_db):
    _, agent = await _enrol(sqlite_db)
    details = await rmm_routes.company_agent_details(1)
    assert details[10]["agent_id"] == agent["id"]


def test_page_actions_sit_beside_bulk_actions_and_hold_create_asset():
    html = _block("header_title").render(**_values())
    group = html.split('class="header-actions asset-header-actions"', 1)[1]
    assert group.index('id="asset-bulk-actions"') < group.index('id="asset-page-actions"')
    menu = group.split('id="asset-page-actions"', 1)[1]
    assert 'href="/assets/new"' in menu and "Create asset" in menu
    assert 'button--primary' not in html.split('id="asset-page-actions"', 1)[0].split('asset-header-actions', 1)[1].split('asset-bulk-actions', 1)[0]


def test_page_actions_without_write_access_omit_create_asset():
    html = _block("header_title").render(**_values(can_write_assets=False, can_bulk_actions=False))
    assert 'id="asset-page-actions"' in html
    assert "/assets/new" not in html
