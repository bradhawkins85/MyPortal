"""The asset page loads with the RMM pack on (NameError regression).

The other asset page tests switch every feature pack off, so nothing ran the
code that builds the RMM sections.
"""
from unittest.mock import AsyncMock, create_autospec

import pytest

from app import main as main_module
from app.features.assets import routes
from app.features.rmm import (
    admin_password_routes,
    backup_routes,
    check_routes,
    event_log_routes,
    inventory_routes,
    maintenance_routes,
    printer_routes,
    recovery_key_routes,
    routes as rmm_routes,
    vulnerability_routes,
    windows_update_routes,
)
from tests.test_asset_logged_on_user import _patch_detail, _request


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _stub(monkeypatch, module, name, result):
    """Replace a context builder, keeping its signature so bad calls still fail."""
    stub = create_autospec(getattr(module, name), return_value=result)
    monkeypatch.setattr(module, name, stub)
    return stub


@pytest.mark.anyio
@pytest.mark.parametrize("agent, os_name, platform", [
    (None, "Ubuntu 24.04 LTS", "linux"),
    (None, "macOS 15.1", "darwin"),
    (None, None, "windows"),
    ({"os": "linux"}, "Windows 11", "linux"),
])
async def test_asset_page_loads_with_the_rmm_pack_on(monkeypatch, agent, os_name, platform):
    renderer, _ = _patch_detail(
        monkeypatch,
        record={"id": 10, "company_id": 3, "os_name": os_name},
        tray_devices={},
    )
    monkeypatch.setattr(routes.asset_column_restrictions_repo, "list_restricted_keys", AsyncMock(return_value=set()))
    monkeypatch.setattr(main_module, "_feature_pack_available", lambda slug: slug == "rmm")
    _stub(monkeypatch, rmm_routes, "asset_rmm_context", {"agent": agent, "can_run": True})
    event_logs = _stub(monkeypatch, event_log_routes, "asset_event_log_context", {"entries": []})
    _stub(monkeypatch, check_routes, "asset_checks_context", {})
    _stub(monkeypatch, maintenance_routes, "asset_maintenance_context", {})
    _stub(monkeypatch, vulnerability_routes, "asset_vulnerability_context", {})
    for module, name in (
        (inventory_routes, "asset_inventory_context"),
        (windows_update_routes, "asset_windows_updates_context"),
        (printer_routes, "asset_printers_context"),
        (backup_routes, "asset_backups_context"),
        (recovery_key_routes, "asset_recovery_keys_context"),
        (admin_password_routes, "asset_admin_password_context"),
    ):
        _stub(monkeypatch, module, name, None)

    await routes.asset_detail_page(_request(), 10, customer_preview=False)

    assert event_logs.await_args.kwargs["platform"] == platform
    assert renderer.await_args.kwargs["extra"]["rmm"]["event_logs"] == {"entries": []}
