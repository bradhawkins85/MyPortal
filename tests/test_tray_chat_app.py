"""The Windows chat app is downloaded by devices instead of shipping in the MSI."""

from __future__ import annotations

import asyncio
import contextlib
import io
import re
import zipfile
from pathlib import Path

import httpx
import pytest
import yaml
from fastapi import HTTPException

from app.api.routes import tray
from app.services import tray_installer

ASSET = "myportal-tray-chat-windows.zip"
BUILD_ID = "ab" * 32


def _chat_zip(build_id: str | None = BUILD_ID) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("myportal-tray-chat.exe", b"exe")
        if build_id is not None:
            archive.writestr("build-id.txt", build_id + "\r\n")
    return buffer.getvalue()


def _fetch(monkeypatch, tmp_path, body: bytes, *, signed: bool = True) -> None:
    monkeypatch.setattr(tray_installer, "_TRAY_STATIC_DIR", tmp_path)
    names = [ASSET, f"{ASSET}.sig"] if signed else [ASSET]
    release = {
        "id": 1,
        "tag_name": "v1.2.3",
        "assets": [
            {"id": i, "name": name, "browser_download_url": f"https://github.example/{name}"}
            for i, name in enumerate(names, 1)
        ],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/releases/latest"):
            return httpx.Response(200, json=release)
        return httpx.Response(200, content=b"c2ln\n" if request.url.path.endswith(".sig") else body)

    @contextlib.asynccontextmanager
    async def client(_cls, **kwargs):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs) as c:
            yield c

    monkeypatch.setattr(tray_installer, "monitored_client", client)
    asyncio.run(tray_installer.fetch_latest_tray_installers(repo="owner/repo"))


def test_cached_chat_app_is_offered_to_devices(monkeypatch, tmp_path):
    _fetch(monkeypatch, tmp_path, _chat_zip())

    offered = asyncio.run(tray.get_tray_chat_app({"id": 1}))

    assert offered.version == "1.2.3"
    assert offered.build_id == BUILD_ID
    assert offered.signature == "c2ln"
    assert offered.sha256 == tray_installer._sha256_file(tmp_path / ASSET)
    assert offered.download_path == f"/static/tray/{ASSET}"


@pytest.mark.parametrize(
    ("body", "signed"),
    [
        (_chat_zip(), False),
        (_chat_zip(None), True),
        (_chat_zip("../../evil"), True),
        (b"not a zip", True),
    ],
    ids=["unsigned", "no build id", "invalid build id", "not a zip"],
)
def test_unusable_chat_app_is_not_offered(monkeypatch, tmp_path, body, signed):
    _fetch(monkeypatch, tmp_path, body, signed=signed)

    with pytest.raises(HTTPException) as error:
        asyncio.run(tray.get_tray_chat_app({"id": 1}))
    assert error.value.status_code == 404


def test_chat_app_is_not_listed_as_an_installer(monkeypatch, tmp_path):
    _fetch(monkeypatch, tmp_path, _chat_zip())

    assert tray_installer.get_cached_latest_release_info()["loaded_assets"] == []
    assert tray_installer.cached_server_installers("https://portal.example.com") == []


def test_msi_leaves_the_chat_app_out_and_removes_it_on_uninstall():
    wxs = Path("tray/installer/windows/myportal-tray.wxs").read_text(encoding="utf-8")
    assert "<Files " not in wxs
    assert 'ExeCommand="remove-chat-app"' in wxs
    assert "NOT UPGRADINGPRODUCTCODE" in wxs
    service = Path("tray/service/chat_app.go").read_text(encoding="utf-8")
    assert 'removeChatAppCommand = "remove-chat-app"' in service


def test_release_publishes_and_signs_the_chat_app():
    workflow = yaml.safe_load(Path(".github/workflows/build-msi.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["build-msi"]["steps"]
    names = [step["name"] for step in steps]
    # The executables inside the zip must already carry their signatures.
    assert names.index("Sign Windows executables") < names.index("Package Windows chat app")
    assert ASSET in steps[-1]["with"]["files"]

    signing = yaml.safe_load(Path(".github/workflows/sign-release.yml").read_text(encoding="utf-8"))
    assert ASSET in signing["env"]["ASSETS"].split()


def test_portal_and_tray_agree_on_the_asset_name():
    package = Path("tray/internal/chatapp/chatapp.go").read_text(encoding="utf-8")
    assert re.search(r'AssetName = "([^"]+)"', package).group(1) == tray_installer.CHAT_APP_ASSET
    client = Path("tray/internal/api/chat_app.go").read_text(encoding="utf-8")
    assert f'"{tray_installer.server_installer_path(ASSET)}"' in client


def test_build_server_still_bundles_the_chat_app_for_older_releases():
    agent = Path("tray/build-agent/MyPortalBuildAgent.ps1").read_text(encoding="utf-8")
    guard = agent.index("Select-String -LiteralPath $wxs -Pattern 'ChatShellFiles' -Quiet")
    assert guard < agent.index("npm ci --no-audit")
    assert "ChatShellFiles" not in Path("tray/installer/windows/myportal-tray.wxs").read_text(encoding="utf-8")
