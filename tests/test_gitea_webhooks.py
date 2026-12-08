"""Gitea push webhooks refresh scripts and the Private-Files list on their own."""
import asyncio
import hashlib
import hmac
import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.features.rmm import routes as rmm_routes
from app.services import gitea
from app.services import gitea_webhooks


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def settings():
    return gitea.GiteaSettings("https://git.example.com", "https://git.example.com", "token", "msp", "scripts", "main", "", True)


@pytest.fixture(autouse=True)
def app_settings(monkeypatch):
    fake = SimpleNamespace(secret_key="test-secret", portal_url="https://portal.example.com/", gitea_webhook_url=None)
    monkeypatch.setattr(gitea_webhooks, "get_settings", lambda: fake)
    gitea_webhooks._pending.clear()
    return fake


def _sign(body: bytes) -> str:
    return hmac.new(gitea_webhooks.webhook_secret().encode(), body, hashlib.sha256).hexdigest()


def test_webhook_url_uses_override_and_tracks_secret(app_settings):
    url = gitea_webhooks.webhook_url()
    assert url.startswith("https://portal.example.com/api/webhooks/gitea?k=")
    app_settings.gitea_webhook_url = "http://proxy:8080"
    assert gitea_webhooks.webhook_url().startswith("http://proxy:8080/api/webhooks/gitea?k=")
    app_settings.secret_key = "rotated"
    assert gitea_webhooks.webhook_url().split("?k=")[1] != url.split("?k=")[1]
    app_settings.gitea_webhook_url = app_settings.portal_url = None
    assert gitea_webhooks.webhook_url() is None


def test_signature_must_match_body():
    body = b'{"ref": "refs/heads/main"}'
    assert gitea_webhooks.signature_valid(body, _sign(body))
    assert not gitea_webhooks.signature_valid(body + b" ", _sign(body))
    assert not gitea_webhooks.signature_valid(body, None)
    assert not gitea_webhooks.signature_valid(body, "")


@pytest.mark.parametrize(
    ("full_name", "ref", "expected"),
    [
        ("msp/scripts", "refs/heads/main", gitea_webhooks.SCRIPTS),
        ("MSP/Scripts", "refs/heads/main", gitea_webhooks.SCRIPTS),
        ("msp/scripts", "refs/heads/feature", None),
        ("msp/Private-Files", "refs/heads/main", gitea_webhooks.FILES),
        ("msp/Public-Files", "refs/heads/main", None),
        ("other/scripts", "refs/heads/main", None),
    ],
)
def test_push_target(settings, full_name, ref, expected):
    payload = {"ref": ref, "repository": {"full_name": full_name}}
    assert gitea_webhooks.push_target(payload, settings) == expected


def test_push_target_ignores_malformed(settings):
    assert gitea_webhooks.push_target({"ref": "refs/heads/main"}, settings) is None
    assert gitea_webhooks.push_target({"repository": "msp/scripts"}, settings) is None


@pytest.fixture
def client(monkeypatch, settings):
    queued = []

    async def load_settings():
        return settings

    monkeypatch.setattr(gitea, "load_settings", load_settings)
    monkeypatch.setattr(gitea_webhooks, "request_sync", queued.append)
    app = FastAPI()
    app.include_router(rmm_routes.router)
    test_client = TestClient(app)
    test_client.queued = queued
    return test_client


def _post(client, payload, signature=None):
    body = json.dumps(payload).encode()
    headers = {"Content-Type": "application/json", "X-Gitea-Event": "push",
               "X-Gitea-Signature": _sign(body) if signature is None else signature}
    return client.post("/api/webhooks/gitea?k=abc", content=body, headers=headers)


def test_route_queues_signed_script_push(client):
    response = _post(client, {"ref": "refs/heads/main", "repository": {"full_name": "msp/scripts"}})
    assert response.status_code == 202
    assert response.json() == {"status": "queued", "target": "scripts"}
    assert client.queued == ["scripts"]


def test_route_queues_private_files_push(client):
    response = _post(client, {"ref": "refs/heads/main", "repository": {"full_name": "msp/Private-Files"}})
    assert response.status_code == 202
    assert client.queued == ["files"]


def test_route_rejects_bad_signature(client):
    response = _post(client, {"ref": "refs/heads/main", "repository": {"full_name": "msp/scripts"}}, signature="0" * 64)
    assert response.status_code == 401
    assert client.queued == []


def test_route_ignores_other_repositories(client):
    response = _post(client, {"ref": "refs/heads/main", "repository": {"full_name": "msp/Public-Files"}})
    assert response.status_code == 202
    assert response.json()["status"] == "ignored"
    assert client.queued == []


def test_route_rejects_invalid_json(client):
    body = b"not json"
    response = client.post("/api/webhooks/gitea", content=body, headers={"X-Gitea-Signature": _sign(body)})
    assert response.status_code == 400


@pytest.mark.anyio
async def test_pushes_close_together_share_one_sync(monkeypatch):
    from app.services import rmm_script_files, rmm_scripts

    calls = []

    async def sync_from_gitea():
        calls.append("scripts")
        return rmm_scripts.SyncSummary()

    async def sync_file_list(_settings):
        calls.append("files")
        return 0, 0, None

    async def load_settings():
        return None

    monkeypatch.setattr(gitea_webhooks, "DEBOUNCE_SECONDS", 0.01)
    monkeypatch.setattr(rmm_scripts, "sync_from_gitea", sync_from_gitea)
    monkeypatch.setattr(rmm_script_files, "sync_file_list", sync_file_list)
    monkeypatch.setattr(gitea, "load_settings", load_settings)
    gitea_webhooks.request_sync(gitea_webhooks.SCRIPTS)
    gitea_webhooks.request_sync(gitea_webhooks.FILES)
    gitea_webhooks.request_sync(gitea_webhooks.SCRIPTS)
    await gitea_webhooks._runner
    assert calls == ["scripts"]  # A script sync refreshes Private-Files too.

    gitea_webhooks.request_sync(gitea_webhooks.FILES)
    await gitea_webhooks._runner
    assert calls == ["scripts", "files"]


def _hook_client(monkeypatch, hooks):
    requests = []

    async def handler(request):
        requests.append((request.method, request.url.path, json.loads(request.content) if request.content else None))
        if request.method == "GET":
            return httpx.Response(200, json=hooks)
        return httpx.Response(201 if request.method == "POST" else 200, json={})

    monkeypatch.setattr(
        gitea, "_client",
        lambda settings: httpx.AsyncClient(transport=httpx.MockTransport(handler), headers=gitea._headers(settings)),
    )
    return requests


@pytest.mark.anyio
async def test_ensure_push_hook_creates_missing_hook(monkeypatch, settings):
    requests = _hook_client(monkeypatch, [{"id": 4, "config": {"url": "https://elsewhere.example.com/hook"}}])
    assert await gitea.ensure_push_hook(settings, "https://p/api/webhooks/gitea?k=1", "s", match="/api/webhooks/gitea")
    method, path, body = requests[-1]
    assert (method, path) == ("POST", "/api/v1/repos/msp/scripts/hooks")
    assert body["type"] == "gitea" and body["events"] == ["push"] and body["branch_filter"] == "main"
    assert body["config"] == {"url": "https://p/api/webhooks/gitea?k=1", "content_type": "json", "secret": "s"}


@pytest.mark.anyio
async def test_ensure_push_hook_leaves_matching_hook(monkeypatch, settings):
    url = "https://p/api/webhooks/gitea?k=1"
    requests = _hook_client(monkeypatch, [
        {"id": 7, "config": {"url": url}, "active": True, "events": ["push"], "branch_filter": "main"},
    ])
    assert not await gitea.ensure_push_hook(settings, url, "s", match="/api/webhooks/gitea")
    assert [method for method, _, _ in requests] == ["GET"]


@pytest.mark.anyio
async def test_ensure_push_hook_updates_changed_hook_and_drops_duplicates(monkeypatch, settings):
    requests = _hook_client(monkeypatch, [
        {"id": 7, "config": {"url": "https://p/api/webhooks/gitea?k=old"}, "active": True, "events": ["push"], "branch_filter": "main"},
        {"id": 9, "config": {"url": "https://p/api/webhooks/gitea?k=old"}, "active": True, "events": ["push"], "branch_filter": "main"},
    ])
    assert await gitea.ensure_push_hook(settings, "https://p/api/webhooks/gitea?k=new", "s", match="/api/webhooks/gitea")
    assert [(method, path) for method, path, _ in requests[1:]] == [
        ("DELETE", "/api/v1/repos/msp/scripts/hooks/9"),
        ("PATCH", "/api/v1/repos/msp/scripts/hooks/7"),
    ]
    assert requests[-1][2]["config"]["secret"] == "s"


@pytest.mark.anyio
async def test_ensure_webhooks_registers_scripts_and_private_files(monkeypatch, settings):
    registered = []

    async def load_settings():
        return settings

    async def ensure_push_hook(repo_settings, url, secret, *, match):
        registered.append((repo_settings.repo, repo_settings.branch, url, secret == gitea_webhooks.webhook_secret()))
        return True

    monkeypatch.setattr(gitea, "load_settings", load_settings)
    monkeypatch.setattr(gitea, "ensure_push_hook", ensure_push_hook)
    assert await gitea_webhooks.ensure_webhooks() == 2
    assert [(repo, branch, ok) for repo, branch, _, ok in registered] == [("scripts", "main", True), ("Private-Files", "main", True)]


@pytest.mark.anyio
async def test_ensure_webhooks_skips_without_portal_url(monkeypatch, app_settings):
    app_settings.portal_url = None

    async def fail():
        raise AssertionError("should not load Gitea settings")

    monkeypatch.setattr(gitea, "load_settings", fail)
    assert await gitea_webhooks.ensure_webhooks() == 0
