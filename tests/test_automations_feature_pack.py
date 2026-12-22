"""Smoke tests for the ``automations`` feature pack."""

from __future__ import annotations

from fastapi import FastAPI

import app.main as main_module
from app.core.features import init_registry
from app.features.automations import PACK
from app.features.automations import handlers as automation_handlers
from app.features.automations import routes as automation_routes


EXPECTED = {
    ("GET", "/admin/automations"),
    ("GET", "/admin/automations/create/scheduled"),
    ("GET", "/admin/automations/create/event"),
    ("POST", "/admin/automations"),
    ("POST", "/admin/automations/reorder"),
    ("GET", "/admin/automations/{automation_id}/preview"),
    ("GET", "/admin/automations/{automation_id}/simulate"),
    ("POST", "/admin/automations/{automation_id}/simulate/process"),
    ("GET", "/admin/automations/{automation_id}/edit"),
    ("POST", "/admin/automations/{automation_id}"),
    ("POST", "/admin/automations/{automation_id}/status"),
    ("GET", "/admin/automations/{automation_id}/history"),
    ("POST", "/admin/automations/{automation_id}/execute"),
    ("POST", "/admin/automations/{automation_id}/clone"),
    ("POST", "/admin/automations/{automation_id}/test"),
    ("GET", "/admin/automations/{automation_id}/export"),
    ("POST", "/admin/automations/import"),
    ("POST", "/admin/automations/draft"),
    ("POST", "/admin/automations/{automation_id}/delete"),
}


def _routes_for(app: FastAPI) -> set[tuple[str, str]]:
    routes: set[tuple[str, str]] = set()
    for route in app.router.routes:
        path = getattr(route, "path", None)
        methods = getattr(route, "methods", None) or set()
        if not path:
            continue
        for method in methods:
            routes.add((method, path))
    return routes


def test_automations_pack_manifest_declares_all_routes():
    """Manifest should expose exactly the routes that were migrated."""

    declared = set()
    for router in PACK.routers:
        for route in router.routes:
            for method in route.methods or set():
                declared.add((method, route.path))

    assert PACK.slug == "automations"
    assert PACK.version
    assert declared == EXPECTED


def test_app_main_no_longer_owns_automations_routes():
    """The routes must have been removed from ``app/main.py`` so that
    the pack is the sole owner — otherwise reloading the pack would
    leave stale handlers behind."""

    in_main_app = _routes_for(main_module.app)
    for method, path in EXPECTED:
        assert (method, path) not in in_main_app, (
            f"{method} {path} still mounted directly on app.main; "
            "feature-pack migration is incomplete."
        )


def test_automations_pack_owns_handlers():
    endpoints = {
        (method, route.path): route.endpoint
        for route in automation_routes.router.routes
        for method in route.methods or set()
    }
    h = automation_handlers
    assert endpoints[("GET", "/admin/automations")] == h.admin_automations_page
    assert endpoints[("GET", "/admin/automations/create/scheduled")] == h.admin_create_scheduled_automation_page
    assert endpoints[("GET", "/admin/automations/create/event")] == h.admin_create_event_automation_page
    assert endpoints[("POST", "/admin/automations")] == h.admin_create_automation
    assert endpoints[("GET", "/admin/automations/{automation_id}/edit")] == h.admin_edit_automation_page
    assert endpoints[("POST", "/admin/automations/{automation_id}")] == h.admin_update_automation
    assert endpoints[("POST", "/admin/automations/{automation_id}/clone")] == h.admin_clone_automation
    assert endpoints[("POST", "/admin/automations/{automation_id}/delete")] == h.admin_delete_automation
    assert endpoints[("GET", "/admin/automations/{automation_id}/export")] == h.admin_export_automation
    assert endpoints[("POST", "/admin/automations/import")] == h.admin_import_automation


def test_import_route_is_matched_before_automation_id_routes():
    paths = [route.path for route in automation_routes.router.routes]
    assert paths.index("/admin/automations/import") < paths.index("/admin/automations/{automation_id}")


def test_automations_pack_loads_and_reloads_cleanly():
    """The pack should load via the registry, mount its routes, and
    survive a hot reload without leaking duplicate routes."""

    import asyncio

    async def _run() -> None:
        test_app = FastAPI()
        registry = init_registry(test_app)

        await registry.load("automations")
        after_load = _routes_for(test_app)
        assert EXPECTED.issubset(after_load)

        await registry.reload("automations")
        after_reload = _routes_for(test_app)
        assert EXPECTED.issubset(after_reload)

        counts: dict[tuple[str, str], int] = {}
        for route in test_app.router.routes:
            path = getattr(route, "path", None)
            for method in getattr(route, "methods", None) or set():
                if path:
                    counts[(method, path)] = counts.get((method, path), 0) + 1
        for key in EXPECTED:
            assert counts.get(key, 0) == 1, (
                f"Route {key} duplicated after reload (count={counts.get(key)})"
            )

        await registry.unload_all()

    asyncio.new_event_loop().run_until_complete(_run())
