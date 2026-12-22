"""Smoke tests for the ``webhooks`` feature pack."""

from __future__ import annotations

from fastapi import FastAPI

import app.main as main_module
from app.core.features import init_registry
from app.features.webhooks import PACK
from app.features.webhooks import routes as webhooks_routes


EXPECTED = {
    ("GET", "/admin/webhooks"),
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


def test_webhooks_pack_manifest_declares_all_routes():
    """Manifest should expose exactly the routes that were migrated."""

    declared = set()
    for router in PACK.routers:
        for route in router.routes:
            for method in route.methods or set():
                declared.add((method, route.path))

    assert PACK.slug == "webhooks"
    assert PACK.version
    assert declared == EXPECTED


def test_app_main_no_longer_owns_webhooks_routes():
    """The routes must have been removed from ``app/main.py`` so that
    the pack is the sole owner — otherwise reloading the pack would
    leave stale handlers behind."""

    in_main_app = _routes_for(main_module.app)
    for method, path in EXPECTED:
        assert (method, path) not in in_main_app, (
            f"{method} {path} still mounted directly on app.main; "
            "feature-pack migration is incomplete."
        )


def test_webhooks_pack_owns_handler_logic():
    assert webhooks_routes.admin_webhooks.__module__ == "app.features.webhooks.routes"
    assert not hasattr(main_module, "admin_webhooks")


def test_webhooks_pack_loads_and_reloads_cleanly():
    """The pack should load via the registry, mount its routes, and
    survive a hot reload without leaking duplicate routes."""

    import asyncio

    async def _run() -> None:
        test_app = FastAPI()
        registry = init_registry(test_app)

        await registry.load("webhooks")
        after_load = _routes_for(test_app)
        assert EXPECTED.issubset(after_load)

        await registry.reload("webhooks")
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


def _stub_page(monkeypatch, *, total=0, events=()):
    from unittest.mock import AsyncMock

    repo = webhooks_routes.webhook_events_repo
    monkeypatch.setattr(main_module, "_require_super_admin_page", AsyncMock(return_value=({"id": 1}, None)))
    listing = AsyncMock(return_value=list(events))
    monkeypatch.setattr(repo, "list_events", listing)
    monkeypatch.setattr(repo, "count_events", AsyncMock(return_value=total))
    monkeypatch.setattr(repo, "count_events_by_status", AsyncMock(return_value=0))
    monkeypatch.setattr(webhooks_routes.deletion_rules_repo, "list_rules", AsyncMock(return_value=[]))
    monkeypatch.setattr(webhooks_routes.deletion_rules_repo, "get_retention", AsyncMock(return_value={}))
    render = AsyncMock(return_value="rendered")
    monkeypatch.setattr(main_module, "_render_template", render)
    return listing, render


def _open_page(**query):
    import asyncio

    return asyncio.run(webhooks_routes.admin_webhooks(object(), **{"page": 1, **query}))


def test_webhook_page_loads_one_page_of_the_filtered_log(monkeypatch):
    listing, render = _stub_page(monkeypatch, total=130)

    _open_page(q="time & out", status="Failed", direction="incoming", page=2, page_size=25, sort="name", order="asc")

    listing.assert_awaited_once_with(
        status="failed", direction="incoming", search="time & out", limit=25, offset=25, sort="name", descending=False
    )
    extra = render.await_args.kwargs["extra"]
    assert (extra["webhook_paging"]["page"], extra["webhook_paging"]["total_pages"]) == (2, 6)
    assert (extra["webhook_paging"]["first"], extra["webhook_paging"]["last"]) == (26, 50)
    # Links keep the filters, encoded.
    query = "q=time+%26+out&status=failed&direction=incoming"
    assert extra["webhook_paging"]["base_url"] == f"/admin/webhooks?{query}&sort=name&order=asc"
    assert extra["webhook_sort"]["urls"]["name"] == f"/admin/webhooks?{query}&sort=name&order=desc&page_size=25"
    assert "sort=status&order=asc" in extra["webhook_sort"]["urls"]["status"]


def test_webhook_page_ignores_choices_it_does_not_offer(monkeypatch):
    listing, render = _stub_page(monkeypatch, total=60)

    _open_page(direction="sideways", page=99, page_size=100000, sort="id; DROP TABLE x", order="up")

    listing.assert_awaited_once_with(
        status=None, direction=None, search="", limit=50, offset=50, sort="updated", descending=True
    )
    assert render.await_args.kwargs["extra"]["webhook_paging"]["page"] == 2
    assert render.await_args.kwargs["extra"]["webhook_paging"]["last"] == 60


def test_webhook_template_leaves_filtering_and_sorting_to_the_server():
    from pathlib import Path

    template = Path("app/templates/admin/webhooks.html").read_text()
    for field in ("q", "status", "direction", "page_size", "sort", "order"):
        assert f'name="{field}"' in template
    assert "data-table-server-side" in template
    assert "data-sort=" not in template and "data-table-column-filter=" not in template
    # Filters saved by the old page must not hide rows on the new one.
    tables = Path("app/static/js/tables.js").read_text()
    assert "this.serverSide ? {} : this.loadPersistedFilterState()" in tables


def test_llm_drilldown_preserves_dates_and_requires_super_admin(monkeypatch):
    import asyncio
    from datetime import datetime
    from unittest.mock import AsyncMock

    async def run():
        require_admin = AsyncMock(return_value=({"id": 1}, None))
        monkeypatch.setattr(main_module, "_require_super_admin_page", require_admin)
        listing = AsyncMock(return_value=[])
        monkeypatch.setattr(webhooks_routes.webhook_events_repo, "list_events", listing)
        monkeypatch.setattr(webhooks_routes.webhook_events_repo, "count_events", AsyncMock(return_value=0))
        monkeypatch.setattr(webhooks_routes.webhook_events_repo, "count_events_by_status", AsyncMock(return_value=0))
        monkeypatch.setattr(webhooks_routes.deletion_rules_repo, "list_rules", AsyncMock(return_value=[]))
        monkeypatch.setattr(webhooks_routes.deletion_rules_repo, "get_retention", AsyncMock(return_value={}))
        render = AsyncMock(return_value="rendered")
        monkeypatch.setattr(main_module, "_render_template", render)
        result = await webhooks_routes.admin_webhooks(
            object(), q="timeout", status="", page=1, llm_feature="rag_relationships",
            llm_start="2026-10-02", llm_end="2026-10-01",
        )
        assert result == "rendered"
        listing.assert_awaited_once_with(
            status=None, direction=None, search="timeout", llm_feature="rag_relationships",
            llm_start=datetime(2026, 10, 1), llm_end=datetime(2026, 10, 3),
            limit=50, offset=0, sort="updated", descending=True,
        )
        context = render.await_args.kwargs["extra"]["llm_context"]
        assert context == {"feature": "rag_relationships", "label": "RAG relationship evaluation",
                           "start": "2026-10-01", "end": "2026-10-02"}
        base_url = render.await_args.kwargs["extra"]["webhook_paging"]["base_url"]
        assert "llm_feature=rag_relationships&llm_start=2026-10-01&llm_end=2026-10-02" in base_url
        listing.reset_mock()
        require_admin.return_value = (None, "login redirect")
        result = await webhooks_routes.admin_webhooks(
            object(), page=1, llm_feature="agent", llm_start="2026-10-01", llm_end="2026-10-02",
        )
        assert result == "login redirect"
        listing.assert_not_awaited()

    asyncio.run(run())
