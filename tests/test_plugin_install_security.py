"""Installing a plugin runs its code, so it needs a password, a limit, a trail and a signature check."""

from __future__ import annotations

import base64
import hashlib
import io
import subprocess
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.api.dependencies.auth import require_super_admin
from app.api.routes import plugins as plugins_api
from app.core import plugin_loader
from app.core.config import Settings
from app.core.plugin_signing import parse_trusted_keys

ROOT = Path(__file__).resolve().parents[1]


def _zip() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("demo/__init__.py", "PACK = None\n")
    return buffer.getvalue()


@pytest.fixture
def env(monkeypatch):
    settings = SimpleNamespace(plugin_trusted_keys="")
    monkeypatch.setattr(plugins_api, "get_settings", lambda: settings)
    loader = SimpleNamespace(
        install_from_zip=AsyncMock(return_value=["plugin.demo"]),
        install_from_directory=AsyncMock(return_value=["plugin.demo"]),
        load_all=AsyncMock(return_value=["plugin.demo"]),
    )
    monkeypatch.setattr(plugins_api, "get_plugin_loader", lambda: loader)
    registry = SimpleNamespace(load=AsyncMock(), unload=AsyncMock())
    monkeypatch.setattr(plugins_api, "get_registry", lambda: registry)
    monkeypatch.setattr(plugins_api.plugin_registry_repo, "set_enabled", AsyncMock())
    audit = AsyncMock()
    monkeypatch.setattr(plugins_api.audit_service, "record", audit)

    async def check(request, user, password):
        if password != "right":
            raise HTTPException(status_code=400, detail="Current password is incorrect")

    monkeypatch.setattr(plugins_api, "require_password_reauthentication", check)
    app = FastAPI()
    app.include_router(plugins_api.router)
    app.dependency_overrides[require_super_admin] = lambda: {"id": 1, "is_super_admin": True}
    return SimpleNamespace(settings=settings, loader=loader, audit=audit, client=TestClient(app))


def _install(env, content=None, *, password="right", signature=None, path=None):
    data = {"current_password": password}
    files = {}
    if path:
        data["plugin_path"] = path
    else:
        files["plugin_zip"] = ("demo.zip", _zip() if content is None else content, "application/zip")
    if signature is not None:
        data["plugin_signature"] = signature
    return env.client.post("/api/plugins/install", data=data, files=files or None)


@pytest.mark.parametrize("password", ["", "wrong"])
@pytest.mark.parametrize("path", [None, "/srv/plugins/x/demo"])
def test_install_needs_the_current_password(env, password, path):
    assert _install(env, password=password, path=path).status_code == 400
    env.loader.install_from_zip.assert_not_awaited()
    env.loader.install_from_directory.assert_not_awaited()


def test_install_is_audited_with_the_file_hash(env):
    content = _zip()
    assert _install(env, content).status_code == 200
    entry = env.audit.await_args.kwargs
    assert entry["action"] == "plugin.install"
    assert entry["user_id"] == 1
    assert entry["metadata"] == {
        "plugins": ["plugin.demo"],
        "origin": "zip",
        "sha256": hashlib.sha256(content).hexdigest(),
        "signed": False,
        "outcome": "success",
    }
    assert "right" not in str(entry)


def test_failed_installs_are_audited(env):
    env.loader.install_from_zip.side_effect = ValueError("Zip contains unsafe path: ../x")
    assert _install(env).status_code == 400
    assert env.audit.await_args.kwargs["metadata"]["outcome"] == "failure"


def test_enable_and_disable_are_audited(env):
    assert env.client.post("/api/plugins/plugin.demo/enable").status_code == 200
    assert env.client.post("/api/plugins/plugin.demo/disable").status_code == 200
    calls = [call.kwargs for call in env.audit.await_args_list]
    assert [call["action"] for call in calls] == ["plugin.enable", "plugin.disable"]
    assert all(call["metadata"] == {"plugin": "plugin.demo"} for call in calls)


def test_large_uploads_are_refused_without_being_opened(env, monkeypatch):
    monkeypatch.setattr(plugins_api, "MAX_PLUGIN_ZIP_BYTES", 1000)
    assert _install(env, b"x" * 1000).status_code == 200
    env.loader.install_from_zip.reset_mock()
    response = _install(env, b"x" * 1001)
    assert response.status_code == 413
    env.loader.install_from_zip.assert_not_awaited()


@pytest.fixture
def signed(tmp_path):
    """A key pair and signature made with the script administrators are given."""
    script = str(ROOT / "scripts" / "sign_plugin.py")
    key = tmp_path / "plugin.key"
    made = subprocess.run(
        [sys.executable, script, "new-key", str(key)], capture_output=True, text=True, check=True
    )
    assert key.stat().st_mode & 0o077 == 0
    package = tmp_path / "demo.zip"
    package.write_bytes(_zip())
    subprocess.run([sys.executable, script, "sign", str(key), str(package)], check=True)
    signature = (tmp_path / "demo.zip.sig").read_text().strip()
    return SimpleNamespace(
        public=made.stdout.strip().splitlines()[-1], content=package.read_bytes(), signature=signature
    )


def test_a_trusted_signature_is_required_once_keys_are_set(env, signed):
    other = base64.b64encode(b"\x01" * 32).decode()
    env.settings.plugin_trusted_keys = f"{other}, {signed.public}"
    assert _install(env, signed.content).status_code == 400
    assert _install(env, signed.content, signature="nonsense").status_code == 400
    assert _install(env, signed.content + b"x", signature=signed.signature).status_code == 400
    assert _install(env, path="/srv/plugins/x/demo").status_code == 400
    env.loader.install_from_zip.assert_not_awaited()
    env.loader.install_from_directory.assert_not_awaited()

    assert _install(env, signed.content, signature=f" {signed.signature}\n").status_code == 200
    assert env.audit.await_args.kwargs["metadata"]["signed"] is True

    env.settings.plugin_trusted_keys = other
    assert _install(env, signed.content, signature=signed.signature).status_code == 400


def test_a_mistyped_key_blocks_installs_instead_of_allowing_them(env, signed):
    env.settings.plugin_trusted_keys = "not-a-key"
    response = _install(env, signed.content, signature=signed.signature)
    assert response.status_code == 500
    assert "PLUGIN_TRUSTED_KEYS" in response.json()["detail"]
    env.loader.install_from_zip.assert_not_awaited()


def test_trusted_keys_setting():
    assert parse_trusted_keys("") == []
    assert parse_trusted_keys(" , ") == []
    with pytest.raises(ValueError):
        parse_trusted_keys("c2hvcnQ=")
    assert "plugin_trusted_keys" in Settings.model_fields


def test_the_default_zip_limit_matches_the_extracted_limit():
    assert plugins_api.MAX_PLUGIN_ZIP_BYTES <= plugin_loader._MAX_ZIP_TOTAL_UNCOMPRESSED_BYTES
