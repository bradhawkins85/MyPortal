"""Tray installers cached outside an immutable blue/green release."""

from __future__ import annotations

import contextlib

import httpx
import pytest
from starlette.applications import Starlette
from starlette.routing import Mount
from starlette.staticfiles import StaticFiles
from starlette.testclient import TestClient

from app.services import tray_installer

RELEASE = {
    "id": 1,
    "tag_name": "v0.8.1",
    "assets": [
        {
            "id": 7,
            "name": "myportal-tray.msi",
            "updated_at": "2026-10-07T10:56:34Z",
            "size": 3,
            "browser_download_url": "https://github.example/myportal-tray.msi",
        }
    ],
}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _patch_client(monkeypatch, handler) -> None:
    @contextlib.asynccontextmanager
    async def client(_cls, **kwargs):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs) as c:
            yield c

    monkeypatch.setattr(tray_installer, "monitored_client", client)


@pytest.mark.anyio
async def test_failed_download_raises_instead_of_reporting_success(monkeypatch, tmp_path):
    monkeypatch.setattr(tray_installer, "_TRAY_STATIC_DIR", tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/releases"):
            return httpx.Response(200, json=[RELEASE])
        return httpx.Response(500)

    _patch_client(monkeypatch, handler)
    with pytest.raises(tray_installer.TrayInstallerDownloadError, match="myportal-tray.msi: HTTP 500"):
        await tray_installer.fetch_latest_tray_installers(repo="owner/repo")
    assert not (tmp_path / "myportal-tray.msi").exists()


@pytest.mark.anyio
async def test_successful_download_is_cached(monkeypatch, tmp_path):
    monkeypatch.setattr(tray_installer, "_TRAY_STATIC_DIR", tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/releases"):
            return httpx.Response(200, json=[RELEASE])
        return httpx.Response(200, content=b"msi")

    _patch_client(monkeypatch, handler)
    results = await tray_installer.fetch_latest_tray_installers(repo="owner/repo")

    assert results["myportal-tray.msi"] is True
    assert tray_installer.get_cached_latest_release_info()["release_tag"] == "v0.8.1"


def _cache_previous_msi(tmp_path) -> None:
    (tmp_path / "myportal-tray.msi").write_bytes(b"old")
    (tmp_path / "myportal-tray.msi.json").write_text(
        '{"release_id": 0, "release_tag": "v0.8.0", "asset_id": 6}', encoding="utf-8"
    )


@pytest.mark.anyio
async def test_failed_download_keeps_previous_installer(monkeypatch, tmp_path):
    monkeypatch.setattr(tray_installer, "_TRAY_STATIC_DIR", tmp_path)
    _cache_previous_msi(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/releases"):
            return httpx.Response(200, json=[RELEASE])
        return httpx.Response(500)

    _patch_client(monkeypatch, handler)
    with pytest.raises(tray_installer.TrayInstallerDownloadError):
        await tray_installer.fetch_latest_tray_installers(repo="owner/repo")
    assert (tmp_path / "myportal-tray.msi").read_bytes() == b"old"
    assert not (tmp_path / "myportal-tray.msi.tmp").exists()


@pytest.mark.anyio
async def test_release_without_msi_yet_keeps_previous_installer(monkeypatch, tmp_path):
    # A new release is listed before its Windows build has uploaded the MSI.
    monkeypatch.setattr(tray_installer, "_TRAY_STATIC_DIR", tmp_path)
    _cache_previous_msi(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[{"id": 2, "tag_name": "v0.9.0", "assets": []}])

    _patch_client(monkeypatch, handler)
    results = await tray_installer.fetch_latest_tray_installers(repo="owner/repo")
    assert results["myportal-tray.msi"] is False
    assert (tmp_path / "myportal-tray.msi").read_bytes() == b"old"


def _portal_only(number: int) -> dict:
    return {"id": 100 + number, "tag_name": f"v0.9.{number}", "assets": [{"id": number, "name": "myportal-docker.sh"}]}


@pytest.mark.anyio
async def test_releases_that_only_update_the_portal_offer_no_new_tray_version(monkeypatch, tmp_path):
    monkeypatch.setattr(tray_installer, "_TRAY_STATIC_DIR", tmp_path)
    # More portal releases than fit on one page, plus releases nobody should get.
    listing = [
        {**RELEASE, "id": 90, "tag_name": "v1.0.0", "draft": True},
        {**RELEASE, "id": 91, "tag_name": "v1.0.0-rc1", "prerelease": True},
        *(_portal_only(n) for n in range(40, 0, -1)),
        RELEASE,
    ]
    downloads = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/releases"):
            size, page = int(request.url.params["per_page"]), int(request.url.params["page"])
            return httpx.Response(200, json=listing[(page - 1) * size : page * size])
        downloads.append(request.url.path)
        return httpx.Response(200, content=b"msi")

    _patch_client(monkeypatch, handler)
    await tray_installer.fetch_latest_tray_installers(repo="owner/repo")
    assert tray_installer.get_cached_latest_release_info()["version"] == "0.8.1"

    # Another portal release changes nothing for devices.
    listing.insert(2, _portal_only(41))
    results = await tray_installer.fetch_latest_tray_installers(repo="owner/repo")
    assert not any(results.values())
    assert tray_installer.get_cached_latest_release_info()["version"] == "0.8.1"
    assert downloads == ["/myportal-tray.msi"]


@pytest.mark.anyio
async def test_a_refused_release_list_keeps_previous_installer(monkeypatch, tmp_path):
    monkeypatch.setattr(tray_installer, "_TRAY_STATIC_DIR", tmp_path)
    _cache_previous_msi(tmp_path)
    _patch_client(monkeypatch, lambda request: httpx.Response(403))
    results = await tray_installer.fetch_latest_tray_installers(repo="owner/repo")
    assert not any(results.values())
    assert (tmp_path / "myportal-tray.msi").read_bytes() == b"old"


def test_tray_mount_serves_installers_linked_outside_the_release(tmp_path):
    shared = tmp_path / "shared" / "tray-installers"
    shared.mkdir(parents=True)
    (shared / "myportal-tray.msi").write_bytes(b"msi")
    static = tmp_path / "release" / "app" / "static"
    static.mkdir(parents=True)
    (static / "tray").symlink_to(shared)

    generic = Starlette(routes=[Mount("/static", StaticFiles(directory=str(static)))])
    with TestClient(generic) as client:
        # The reason the dedicated mount exists.
        assert client.get("/static/tray/myportal-tray.msi").status_code == 404

    app = Starlette(
        routes=[
            Mount("/static/tray", StaticFiles(directory=str(static / "tray"), check_dir=False)),
            Mount("/static", StaticFiles(directory=str(static))),
        ]
    )
    with TestClient(app) as client:
        response = client.get("/static/tray/myportal-tray.msi")
    assert response.status_code == 200
    assert response.content == b"msi"


def test_app_mounts_tray_before_generic_static():
    from app.main import app

    paths = [getattr(route, "path", None) for route in app.routes]
    assert paths.index("/static/tray") < paths.index("/static")
