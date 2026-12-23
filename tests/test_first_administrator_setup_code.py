"""Only someone with access to the server can create the first administrator."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from app.api.routes import auth as auth_routes
from app.security import setup_code

ROOT = Path(__file__).resolve().parents[1]
SECRET = "xK9-qLw3_ZtR7vBn2MfY8pHd5cJg4sQa6eUo1iXy"


@pytest.fixture
def portal(monkeypatch):
    from app.api.dependencies.database import require_database

    monkeypatch.setattr(setup_code, "get_settings", lambda: SimpleNamespace(secret_key=SECRET))
    created = AsyncMock(return_value=JSONResponse({"ok": True}, status_code=201))
    monkeypatch.setattr(auth_routes, "_register_first_user", created)
    counts = AsyncMock(return_value=0)
    monkeypatch.setattr(auth_routes.user_repo, "count_users", counts)
    audit = AsyncMock()
    monkeypatch.setattr(auth_routes.audit_service, "record", audit)

    class Lock:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *_):
            return None

    monkeypatch.setattr(auth_routes.auth_repo, "first_user_registration_lock", Lock)
    app = FastAPI()
    app.include_router(auth_routes.router)
    app.dependency_overrides[require_database] = lambda: None

    def register(**extra):
        payload = {
            "email": "admin@example.com",
            "password": "a-long-password-123",
            "accept_policies": True,
            **extra,
        }
        return TestClient(app).post("/auth/register", json=payload)

    return SimpleNamespace(register=register, created=created, counts=counts, audit=audit)


@pytest.mark.parametrize("extra", [{}, {"setup_code": ""}, {"setup_code": "AAAA-AAAA-AAAA-AAAA"}])
def test_the_first_account_needs_the_setup_code(portal, extra):
    response = portal.register(**extra)
    assert response.status_code == 403
    assert "setup code" in response.json()["detail"].lower()
    portal.created.assert_not_awaited()
    assert portal.audit.await_args.kwargs["action"] == "auth.register.setup_code_failed"


def test_the_setup_code_is_easy_to_type(portal):
    code = setup_code.get_setup_code()
    assert re.fullmatch(r"(?:[A-Z2-7]{4}-){3}[A-Z2-7]{4}", code)
    for typed in (code, code.lower(), code.replace("-", " "), f" {code} "):
        assert portal.register(setup_code=typed).status_code == 201


def test_each_installation_has_its_own_code(monkeypatch):
    codes = set()
    for secret in (SECRET, SECRET[::-1]):
        monkeypatch.setattr(setup_code, "get_settings", lambda s=secret: SimpleNamespace(secret_key=s))
        codes.add(setup_code.get_setup_code())
    assert len(codes) == 2


def test_later_sign_ups_do_not_need_it(portal, monkeypatch):
    portal.counts.return_value = 3
    monkeypatch.setattr(auth_routes.staff_repo, "list_staff_by_email", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        auth_routes.company_repo, "get_company_by_email_domain", AsyncMock(return_value=None)
    )
    response = portal.register()
    assert response.status_code == 403
    assert "approved company domains" in response.json()["detail"]


def test_the_command_prints_the_code(monkeypatch):
    env = {**os.environ, "SESSION_SECRET": SECRET, "TOTP_ENCRYPTION_KEY": "A" * 64, "ENVIRONMENT": "test"}
    result = subprocess.run(
        [sys.executable, "manage.py", "setup-code"], cwd=ROOT, env=env, capture_output=True, text=True
    )
    monkeypatch.setattr(setup_code, "get_settings", lambda: SimpleNamespace(secret_key=SECRET))
    assert result.stdout.strip() == setup_code.get_setup_code(), result.stderr


@pytest.mark.parametrize("script", ["install_environment.sh", "myportal-docker.sh"])
def test_the_installers_show_the_code(script):
    text = (ROOT / "scripts" / script).read_text(encoding="utf-8")
    assert "manage.py setup-code" in text
