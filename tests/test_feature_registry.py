"""Tests for the feature-pack registry/loader.

These exercise the contract documented in ``app/core/features.py``:

* load is idempotent
* reload swaps routers atomically; failed imports leave the previous
  pack mounted
* unload cancels background jobs and removes routes from the app
* in-flight request tracking blocks unload until requests drain (best
  effort; we assert the counter behaviour directly to avoid
  test flakiness)
"""

from __future__ import annotations

import asyncio
import importlib
import shutil
import sys
import textwrap
import shutil
from pathlib import Path

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from app.core.features import FeaturePack, FeatureRegistry, _parse_semver, init_registry
from app.services.component_availability import configure_component_availability


@pytest.fixture
def app() -> FastAPI:
    return FastAPI()


@pytest.fixture
def registry(app: FastAPI) -> FeatureRegistry:
    return init_registry(app)


def _write_pack(tmp_path: Path, slug: str, version: str, response: str) -> None:
    """Write a tiny feature pack to ``app/features/<slug>/__init__.py``.

    The pack is written into the live ``app/features`` directory because
    that's where ``importlib.import_module('app.features.<slug>')``
    looks.  Each test cleans up after itself by deleting the slug's
    directory in a finaliser.
    """

    pkg_dir = Path(__file__).resolve().parent.parent / "app" / "features" / slug
    pkg_dir.mkdir(parents=True, exist_ok=True)
    (pkg_dir / "__init__.py").write_text(textwrap.dedent(f"""
            from fastapi import APIRouter
            from app.core.features import FeaturePack

            router = APIRouter(prefix="/_t_{slug}", tags=["test"])

            @router.get("/ping")
            async def ping() -> dict[str, str]:
                return {{"v": "{response}"}}

            PACK = FeaturePack(
                slug="{slug}",
                version="{version}",
                routers=(router,),
            )
            """).lstrip())
    # Bytecode caches are keyed on whole-second mtime and size, so a rewrite
    # of the same length within a second would otherwise import the old pack.
    shutil.rmtree(pkg_dir / "__pycache__", ignore_errors=True)


@pytest.fixture
def temp_pack_slug(tmp_path):
    slug = "_pytest_pack_demo"
    yield slug
    pkg_dir = Path(__file__).resolve().parent.parent / "app" / "features" / slug
    if pkg_dir.exists():
        shutil.rmtree(pkg_dir)
    # Drop cached modules so the next test doesn't see this one's code.
    for name in [n for n in list(sys.modules) if n.startswith(f"app.features.{slug}")]:
        sys.modules.pop(name, None)


def test_load_is_idempotent(tmp_path, app, registry, temp_pack_slug):
    _write_pack(tmp_path, temp_pack_slug, "1.0.0", "first")

    async def run() -> None:
        s1 = await registry.load(temp_pack_slug)
        s2 = await registry.load(temp_pack_slug)
        assert s1 is s2
        assert s1.pack.version == "1.0.0"

    asyncio.run(run())

    with TestClient(app) as client:
        resp = client.get(f"/_t_{temp_pack_slug}/ping")
        assert resp.status_code == 200
        assert resp.json() == {"v": "first"}


def test_reloading_a_pack_does_not_nest_the_app_lifespan(
    tmp_path, app, registry, temp_pack_slug
):
    """Each load used to wrap the app's lifespan in another merged_lifespan,
    so an app restarted or reloaded often enough overflowed the stack."""
    _write_pack(tmp_path, temp_pack_slug, "1.0.0", "first")
    lifespan = app.router.lifespan_context

    async def run() -> None:
        for _ in range(3):
            await registry.load(temp_pack_slug)
            await registry.unload(temp_pack_slug)
        await registry.load(temp_pack_slug)

    asyncio.run(run())

    assert app.router.lifespan_context is lifespan
    with TestClient(app) as client:
        assert client.get(f"/_t_{temp_pack_slug}/ping").json() == {"v": "first"}


def test_loading_a_pack_leaves_its_own_router_untouched(
    tmp_path, app, registry, temp_pack_slug
):
    """Mounting wraps copies of the pack's routes for in-flight tracking; the
    pack module's router keeps its plain endpoints, so loading the same
    module again does not stack one tracking wrapper on another."""
    _write_pack(tmp_path, temp_pack_slug, "1.0.0", "first")
    module = importlib.import_module(f"app.features.{temp_pack_slug}")
    pack_route = module.router.routes[0]
    endpoint = pack_route.endpoint

    async def run() -> None:
        for _ in range(2):
            await registry.load(temp_pack_slug)
            await registry.unload(temp_pack_slug)
        await registry.load(temp_pack_slug)

    asyncio.run(run())

    assert pack_route.endpoint is endpoint
    assert pack_route.dependant.call is endpoint
    mounted = [r for r in app.router.routes if getattr(r, "path", "") == f"/_t_{temp_pack_slug}/ping"]
    assert len(mounted) == 1
    # Exactly one tracking layer around a plain endpoint.
    assert hasattr(mounted[0].endpoint, "__wrapped__")
    assert not hasattr(mounted[0].endpoint.__wrapped__, "__wrapped__")
    with TestClient(app) as client:
        assert client.get(f"/_t_{temp_pack_slug}/ping").json() == {"v": "first"}


def test_disabled_pack_is_never_imported_or_mounted(
    tmp_path, app, registry, temp_pack_slug
):
    _write_pack(tmp_path, temp_pack_slug, "1.0.0", "disabled")
    FeatureRegistry._purge_sys_modules(temp_pack_slug)
    configure_component_availability(
        disabled_feature_packs=(temp_pack_slug,),
        known_feature_packs=(temp_pack_slug,),
        known_modules=(),
    )

    async def run() -> None:
        await registry.load_many((temp_pack_slug,))
        assert registry.get(temp_pack_slug) is None

    try:
        asyncio.run(run())
        assert f"app.features.{temp_pack_slug}" not in sys.modules
        with TestClient(app) as client:
            assert client.get(f"/_t_{temp_pack_slug}/ping").status_code == 404
    finally:
        configure_component_availability(
            known_feature_packs=(), known_modules=()
        )


def test_reload_swaps_router_in_place(tmp_path, app, registry, temp_pack_slug):
    _write_pack(tmp_path, temp_pack_slug, "1.0.0", "v1")

    async def run() -> None:
        await registry.load(temp_pack_slug)
        # Rewrite the pack on disk and reload.
        _write_pack(tmp_path, temp_pack_slug, "2.0.0", "v2")
        state = await registry.reload(temp_pack_slug)
        assert state.pack.version == "2.0.0"
        assert state.last_error is None

    asyncio.run(run())

    with TestClient(app) as client:
        resp = client.get(f"/_t_{temp_pack_slug}/ping")
        assert resp.json() == {"v": "v2"}
        # And only one matching route exists – the old one was removed.
        matches = [
            r
            for r in app.routes
            if getattr(r, "path", "") == f"/_t_{temp_pack_slug}/ping"
        ]
        assert len(matches) == 1


def test_reload_failure_keeps_previous_version(tmp_path, app, registry, temp_pack_slug):
    _write_pack(tmp_path, temp_pack_slug, "1.0.0", "good")

    async def run() -> None:
        await registry.load(temp_pack_slug)

        # Now corrupt the pack: a syntax error means import fails.
        pkg_init = (
            Path(__file__).resolve().parent.parent
            / "app"
            / "features"
            / temp_pack_slug
            / "__init__.py"
        )
        pkg_init.write_text("this is not valid python )(")

        state = await registry.reload(temp_pack_slug)
        # Previous instance kept; last_error populated.
        assert state.pack.version == "1.0.0"
        assert state.last_error is not None

    asyncio.run(run())

    with TestClient(app) as client:
        resp = client.get(f"/_t_{temp_pack_slug}/ping")
        assert resp.status_code == 200
        assert resp.json() == {"v": "good"}


def test_unload_removes_routes(tmp_path, app, registry, temp_pack_slug):
    _write_pack(tmp_path, temp_pack_slug, "1.0.0", "x")

    async def run() -> None:
        await registry.load(temp_pack_slug)
        await registry.unload(temp_pack_slug)
        assert registry.get(temp_pack_slug) is None

    asyncio.run(run())

    with TestClient(app) as client:
        resp = client.get(f"/_t_{temp_pack_slug}/ping")
        assert resp.status_code == 404


def test_in_flight_counter_increments(tmp_path, app, registry, temp_pack_slug):
    """The counter must rise while an endpoint is executing."""

    pkg_dir = (
        Path(__file__).resolve().parent.parent / "app" / "features" / temp_pack_slug
    )
    pkg_dir.mkdir(parents=True, exist_ok=True)
    (pkg_dir / "__init__.py").write_text(textwrap.dedent(f"""
            import asyncio
            from fastapi import APIRouter
            from app.core.features import FeaturePack

            router = APIRouter(prefix="/_t_{temp_pack_slug}", tags=["test"])

            @router.get("/slow")
            async def slow() -> dict[str, str]:
                await asyncio.sleep(0.1)
                return {{"ok": "1"}}

            PACK = FeaturePack(slug="{temp_pack_slug}", version="1.0.0", routers=(router,))
            """).lstrip())

    async def run() -> None:
        state = await registry.load(temp_pack_slug)
        assert state.in_flight == 0
        # Find the wrapped endpoint and call it directly.
        from fastapi.routing import APIRoute

        wrapped = None
        for route in state.mounted_routes:
            if isinstance(route, APIRoute) and route.path.endswith("/slow"):
                wrapped = route.endpoint
        assert wrapped is not None
        task = asyncio.create_task(wrapped())
        await asyncio.sleep(0.02)
        assert state.in_flight == 1
        await task
        assert state.in_flight == 0

    asyncio.run(run())


def test_load_external_plugin_slug(tmp_path, app, registry):
    plugin_root = tmp_path / "plugins"
    package_dir = plugin_root / "demo_external"
    package_dir.mkdir(parents=True, exist_ok=True)
    (package_dir / "__init__.py").write_text(textwrap.dedent("""
            from fastapi import APIRouter
            from app.core.features import FeaturePack

            router = APIRouter(prefix="/_plugin_demo", tags=["plugin-test"])

            @router.get("/ping")
            async def ping() -> dict[str, str]:
                return {"ok": "plugin"}

            PACK = FeaturePack(
                slug="plugin.demo_external",
                version="1.0.0",
                routers=(router,),
            )
            """).lstrip())

    sys.path.append(str(plugin_root))
    try:
        asyncio.run(registry.load("plugin.demo_external"))
        with TestClient(app) as client:
            resp = client.get("/_plugin_demo/ping")
            assert resp.status_code == 200
            assert resp.json() == {"ok": "plugin"}
    finally:
        if str(plugin_root) in sys.path:
            sys.path.remove(str(plugin_root))
        for name in [n for n in list(sys.modules) if n.startswith("demo_external")]:
            sys.modules.pop(name, None)


def test_parse_semver_handles_short_and_suffix_versions():
    assert _parse_semver("") == (0, 0, 0)
    assert _parse_semver("1") == (1, 0, 0)
    assert _parse_semver("1.2") == (1, 2, 0)
    assert _parse_semver("1.2.3-rc1") == (1, 2, 3)
    assert _parse_semver("v2.5.9+build.7") == (2, 5, 9)


@pytest.mark.parametrize(
    "failed_slug",
    ["_pytest_batch_first", "_pytest_batch_middle", "_pytest_batch_final"],
)
def test_batch_reload_rolls_back_when_pack_activation_fails(tmp_path, app, failed_slug):
    """No routes change when any candidate startup hook fails."""

    registry = FeatureRegistry(app)
    live_root = Path(__file__).resolve().parent.parent / "app" / "features"
    slugs = ["_pytest_batch_first", "_pytest_batch_middle", "_pytest_batch_final"]
    release = tmp_path / "release"

    def write(root: Path, slug: str, version: str, *, fail: bool = False) -> None:
        target = root / "app" / "features" / slug if root == release else root / slug
        target.mkdir(parents=True, exist_ok=True)
        startup = (
            "raise RuntimeError('injected activation failure')"
            if fail
            else "return None"
        )
        (target / "__init__.py").write_text(
            textwrap.dedent(f"""
            from fastapi import APIRouter
            from app.core.features import FeaturePack
            router = APIRouter()
            @router.get('/batch/{slug}')
            async def endpoint(): return {{'version': '{version}'}}
            async def startup():
                {startup}
            PACK = FeaturePack(slug='{slug}', version='{version}', routers=(router,), startup=startup)
        """),
            encoding="utf-8",
        )

    try:
        for slug in slugs:
            write(live_root, slug, "old")
            write(release, slug, "new", fail=slug == failed_slug)

        async def run() -> None:
            for slug in slugs:
                await registry.load(slug)
            before = list(app.router.routes)
            with pytest.raises(RuntimeError, match="injected activation failure"):
                await registry.reload_many_from_release(
                    slugs, release, revision="candidate"
                )
            assert app.router.routes == before
            assert [registry.get(slug).pack.version for slug in slugs] == ["old"] * 3

        asyncio.run(run())
    finally:
        for slug in slugs:
            shutil.rmtree(live_root / slug, ignore_errors=True)
            for name in [
                n for n in list(sys.modules) if n.startswith(f"app.features.{slug}")
            ]:
                sys.modules.pop(name, None)


def test_batch_reload_prepare_failure_never_changes_live_routes(tmp_path, app):
    registry = FeatureRegistry(app)
    slug = "_pytest_batch_prepare"
    live_root = Path(__file__).resolve().parent.parent / "app" / "features"
    release_pack = tmp_path / "release" / "app" / "features" / slug
    try:
        _write_pack(tmp_path, slug, "1.0.0", "old")
        release_pack.mkdir(parents=True)
        (release_pack / "__init__.py").write_text("invalid python )(", encoding="utf-8")

        async def run() -> None:
            await registry.load(slug)
            before = list(app.router.routes)
            with pytest.raises(SyntaxError):
                await registry.reload_many_from_release(
                    [slug], tmp_path / "release", revision="candidate"
                )
            assert app.router.routes == before
            assert registry.get(slug).pack.version == "1.0.0"

        asyncio.run(run())
    finally:
        shutil.rmtree(live_root / slug, ignore_errors=True)
        for name in [
            n for n in list(sys.modules) if n.startswith(f"app.features.{slug}")
        ]:
            sys.modules.pop(name, None)
