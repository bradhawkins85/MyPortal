"""The chat app is downloaded by devices instead of shipping in the installers."""

from __future__ import annotations

import asyncio
import contextlib
import io
import zipfile
from pathlib import Path

import httpx
import pytest
import yaml
from fastapi import HTTPException

from app.api.routes import tray
from app.services import tray_installer

ASSET = "myportal-tray-chat-windows.zip"
MAC_ASSETS = ["myportal-tray-chat-darwin-amd64.zip", "myportal-tray-chat-darwin-arm64.zip"]
BUILD_ID = "ab" * 32


def _chat_zip(build_id: str | None = BUILD_ID) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("myportal-tray-chat.exe", b"exe")
        if build_id is not None:
            archive.writestr("build-id.txt", build_id + "\r\n")
    return buffer.getvalue()


def _offered(os_name: str = "windows", arch: str = "amd64"):
    return asyncio.run(tray.get_tray_chat_app(os_name, arch, {"id": 1}))


def _fetch(
    monkeypatch, tmp_path, body: bytes, *, signed: bool = True, asset: str = ASSET
) -> None:
    monkeypatch.setattr(tray_installer, "_TRAY_STATIC_DIR", tmp_path)
    names = [asset, f"{asset}.sig"] if signed else [asset]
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

    offered = _offered()

    assert offered.version == "1.2.3"
    assert offered.build_id == BUILD_ID
    assert offered.signature == "c2ln"
    assert offered.sha256 == tray_installer._sha256_file(tmp_path / ASSET)
    assert offered.download_path == f"/static/tray/{ASSET}"


def test_each_mac_is_offered_the_build_for_its_processor(monkeypatch, tmp_path):
    _fetch(monkeypatch, tmp_path, _chat_zip(), asset=MAC_ASSETS[1])

    assert _offered("darwin", "arm64").download_path == f"/static/tray/{MAC_ASSETS[1]}"
    for other in (("darwin", "amd64"), ("windows", "amd64"), ("linux", "amd64"), ("darwin", "../x")):
        with pytest.raises(HTTPException) as error:
            _offered(*other)
        assert error.value.status_code == 404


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
        _offered()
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
    assert {ASSET, *MAC_ASSETS} <= set(signing["env"]["ASSETS"].split())

    mac = yaml.safe_load(Path(".github/workflows/build-macos-installer.yml").read_text(encoding="utf-8"))
    published = mac["jobs"]["build-macos-installer"]["steps"][-1]["with"]["files"]
    makefile = Path("tray/Makefile").read_text(encoding="utf-8")
    for asset in MAC_ASSETS:
        assert asset in published
        assert asset in makefile


def test_macos_package_leaves_the_chat_app_out():
    script = Path("tray/installer/macos/build-pkg.sh").read_text(encoding="utf-8")
    assert "myportal-tray-chat.app" not in script
    # Uninstalling removes the folder the chat app is downloaded into.
    uninstall = Path("tray/installer/macos/uninstall.sh").read_text(encoding="utf-8")
    assert 'BIN_DIR="/Library/MyPortal/Tray"' in uninstall
    assert '/bin/rm -rf "$BIN_DIR"' in uninstall


def test_portal_and_tray_agree_on_the_asset_names():
    client = Path("tray/internal/api/chat_app.go").read_text(encoding="utf-8")
    assert f'return "{ASSET}"' in client
    assert 'return "myportal-tray-chat-darwin-" + goarch + ".zip"' in client
    assert list(tray_installer.CHAT_APP_ASSETS.values()) == [ASSET, *MAC_ASSETS]


def test_build_server_still_bundles_the_chat_app_for_older_releases():
    agent = Path("tray/build-agent/MyPortalBuildAgent.ps1").read_text(encoding="utf-8")
    guard = agent.index("Select-String -LiteralPath $wxs -Pattern 'ChatShellFiles' -Quiet")
    assert guard < agent.index("npm ci --no-audit")
    assert "ChatShellFiles" not in Path("tray/installer/windows/myportal-tray.wxs").read_text(encoding="utf-8")
