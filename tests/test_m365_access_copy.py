"""Tests for viewing a user's groups/mailbox access and copying it to another user."""
from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

import app.main as main_module
from app.core.database import db
from app.main import app, scheduler_service
from app.repositories import m365 as m365_repo
from app.services import m365 as m365_service
from app.services import m365_access_copy
from app.services.m365 import M365Error

_JSON_HEADERS = {"Content-Type": "application/json", "Accept": "application/json"}

ALICE = {"id": "u-alice", "displayName": "Alice", "mail": "alice@contoso.com", "userPrincipalName": "alice@contoso.com"}
BOB = {"id": "u-bob", "displayName": "Bob", "mail": "bob@contoso.com", "userPrincipalName": "bob@contoso.com"}

GROUPS = [
    {"id": "g-m365", "displayName": "Sales Team", "mail": "sales@contoso.com", "mailEnabled": True,
     "securityEnabled": False, "groupTypes": ["Unified"]},
    {"id": "g-dl", "displayName": "All Staff", "mail": "all@contoso.com", "mailEnabled": True,
     "securityEnabled": False, "groupTypes": []},
    {"id": "g-sec", "displayName": "VPN Users", "mail": None, "mailEnabled": False,
     "securityEnabled": True, "groupTypes": []},
    {"id": "g-dyn", "displayName": "Everyone", "mail": None, "mailEnabled": False,
     "securityEnabled": True, "groupTypes": ["DynamicMembership"]},
    {"id": "g-ad", "displayName": "AD Group", "mail": None, "mailEnabled": False,
     "securityEnabled": True, "groupTypes": [], "onPremisesSyncEnabled": True},
    {"id": "g-role", "displayName": "Helpdesk Admins", "mail": None, "mailEnabled": False,
     "securityEnabled": True, "groupTypes": [], "isAssignableToRole": True},
]


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _graph_get_for(users: dict[str, dict[str, Any]]):
    async def fake_graph_get(token: str, url: str) -> dict[str, Any]:
        for key, user in users.items():
            if f"/users/{key}?" in url:
                return user
        raise M365Error("not found", http_status=404)

    return fake_graph_get


def _graph_get_all_for(memberships: dict[str, list[dict[str, Any]]]):
    async def fake_graph_get_all(token: str, url: str) -> list[dict[str, Any]]:
        for user_id, groups in memberships.items():
            if f"/users/{user_id}/memberOf" in url:
                return groups
        return []

    return fake_graph_get_all


@pytest.mark.anyio("asyncio")
async def test_access_profile_describes_groups_and_excludes_group_mailboxes():
    rows = [
        {"mailbox_email": "sales@contoso.com", "display_name": "Sales Team"},
        {"mailbox_email": "accounts@contoso.com", "display_name": "Accounts"},
        {"mailbox_email": "alice@contoso.com", "display_name": "Alice"},
    ]
    with (
        patch.object(m365_service, "acquire_access_token", AsyncMock(return_value="tok")),
        patch.object(m365_service, "_graph_get", _graph_get_for({"alice%40contoso.com": ALICE})),
        patch.object(m365_service, "_graph_get_all", _graph_get_all_for({"u-alice": GROUPS})),
        patch.object(m365_repo, "get_mailboxes_accessible_by_member", AsyncMock(return_value=rows)),
    ):
        profile = await m365_access_copy.get_access_profile(1, "alice@contoso.com")

    by_id = {g["id"]: g for g in profile["groups"]}
    assert by_id["g-m365"]["kind"] == "Microsoft 365 group"
    assert by_id["g-m365"]["method"] == "graph"
    assert by_id["g-dl"]["kind"] == "Distribution list"
    assert by_id["g-dl"]["method"] == "exchange"
    assert by_id["g-sec"]["kind"] == "Security group"
    assert by_id["g-sec"]["copyable"] is True
    assert by_id["g-dyn"]["copyable"] is False
    assert by_id["g-ad"]["copyable"] is False
    assert by_id["g-role"]["copyable"] is False
    assert "admin roles" in by_id["g-role"]["blocked_reason"]
    # Group-backed and own mailboxes are not offered as FullAccess copies.
    assert [m["email"] for m in profile["mailboxes"]] == ["accounts@contoso.com"]


@pytest.mark.anyio("asyncio")
async def test_copy_access_applies_only_source_access_and_reports_each_item():
    graph_post = AsyncMock(return_value={})
    exo = AsyncMock(return_value={})
    rows = [{"mailbox_email": "accounts@contoso.com", "display_name": "Accounts"}]

    async def fake_graph_post(token, url, payload):
        if "g-sec" in url:
            raise M365Error(
                "Microsoft Graph POST failed (400): One or more added object references already exist",
                http_status=400,
            )
        return await graph_post(token, url, payload)

    with (
        patch.object(m365_service, "acquire_access_token", AsyncMock(return_value="tok")),
        patch.object(m365_service, "acquire_exchange_session", AsyncMock(return_value=("exo", "tenant"))),
        patch.object(m365_service, "_graph_get", _graph_get_for({
            "alice%40contoso.com": ALICE, "bob%40contoso.com": BOB,
        })),
        patch.object(m365_service, "_graph_get_all", _graph_get_all_for({
            "u-alice": GROUPS, "u-bob": [],
        })),
        patch.object(m365_service, "_graph_post", fake_graph_post),
        patch.object(m365_service, "_exo_invoke_command", exo),
        patch.object(m365_repo, "get_mailboxes_accessible_by_member", AsyncMock(return_value=rows)),
    ):
        result = await m365_access_copy.copy_access(
            1,
            source_upn="alice@contoso.com",
            target_upn="bob@contoso.com",
            group_ids=["g-m365", "g-dl", "g-sec", "g-dyn", "g-not-a-member"],
            mailbox_emails=["accounts@contoso.com", "ceo@contoso.com"],
        )

    statuses = {g["id"]: g["status"] for g in result["groups"]}
    assert statuses == {
        "g-m365": "added",
        "g-dl": "added",
        "g-sec": "already",
        "g-dyn": "skipped",
        "g-not-a-member": "skipped",
    }
    mailbox_statuses = {m["email"]: m["status"] for m in result["mailboxes"]}
    assert mailbox_statuses == {"accounts@contoso.com": "added", "ceo@contoso.com": "skipped"}
    assert result["summary"] == {"added": 3, "already": 1, "skipped": 3, "failed": 0}

    graph_post.assert_awaited_once()
    assert graph_post.await_args.args[1].endswith("/groups/g-m365/members/$ref")
    assert graph_post.await_args.args[2]["@odata.id"].endswith("/directoryObjects/u-bob")
    cmdlets = [(c.args[2], c.args[3]) for c in exo.await_args_list]
    assert ("Add-DistributionGroupMember", {
        "Identity": "all@contoso.com", "Member": "bob@contoso.com",
        "BypassSecurityGroupManagerCheck": True,
    }) in cmdlets
    assert cmdlets[-1][0] == "Add-MailboxPermission"
    assert cmdlets[-1][1]["Identity"] == "accounts@contoso.com"
    assert cmdlets[-1][1]["User"] == "bob@contoso.com"


@pytest.mark.anyio("asyncio")
async def test_copy_access_skips_groups_target_already_has_and_continues_after_failure():
    async def failing_exo(*args, **kwargs):
        raise M365Error("Exchange Online Add-DistributionGroupMember failed (403)", http_status=403)

    graph_post = AsyncMock(return_value={})
    with (
        patch.object(m365_service, "acquire_access_token", AsyncMock(return_value="tok")),
        patch.object(m365_service, "acquire_exchange_session", AsyncMock(return_value=("exo", "tenant"))),
        patch.object(m365_service, "_graph_get", _graph_get_for({
            "alice%40contoso.com": ALICE, "bob%40contoso.com": BOB,
        })),
        patch.object(m365_service, "_graph_get_all", _graph_get_all_for({
            "u-alice": GROUPS, "u-bob": [GROUPS[0]],
        })),
        patch.object(m365_service, "_graph_post", graph_post),
        patch.object(m365_service, "_exo_invoke_command", failing_exo),
        patch.object(m365_repo, "get_mailboxes_accessible_by_member", AsyncMock(return_value=[])),
    ):
        result = await m365_access_copy.copy_access(
            1,
            source_upn="alice@contoso.com",
            target_upn="bob@contoso.com",
            group_ids=["g-m365", "g-dl", "g-sec"],
            mailbox_emails=[],
        )

    statuses = {g["id"]: g["status"] for g in result["groups"]}
    assert statuses == {"g-m365": "already", "g-dl": "failed", "g-sec": "added"}
    graph_post.assert_awaited_once()


@pytest.mark.anyio("asyncio")
async def test_copy_access_rejects_same_user():
    with pytest.raises(M365Error):
        await m365_access_copy.copy_access(
            1, source_upn="a@x.com", target_upn="A@x.com", group_ids=["g"], mailbox_emails=[]
        )


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_startup(monkeypatch):
    async def noop():
        return None

    monkeypatch.setattr(db, "connect", noop)
    monkeypatch.setattr(db, "disconnect", noop)
    monkeypatch.setattr(db, "run_migrations", noop)
    monkeypatch.setattr(scheduler_service, "start", noop)
    monkeypatch.setattr(scheduler_service, "stop", noop)
    monkeypatch.setattr(main_module.settings, "enable_csrf", False)
    monkeypatch.setattr(main_module.audit_service, "record", AsyncMock(return_value=None))


def _context(*, super_admin: bool):
    async def fake(request, **kwargs):
        return {"id": 1, "is_super_admin": super_admin, "company_id": 42}, None, None, 42, None

    return fake


_MAILBOXES = [
    {"user_principal_name": "alice@contoso.com"},
    {"user_principal_name": "bob@contoso.com"},
]


def test_access_profile_endpoint_returns_profile(monkeypatch, mock_startup):
    monkeypatch.setattr(main_module, "_load_license_context", _context(super_admin=True))
    monkeypatch.setattr(main_module.m365_service, "get_user_mailboxes", AsyncMock(return_value=_MAILBOXES))
    profile = {"user": {"upn": "alice@contoso.com"}, "groups": [], "mailboxes": []}
    loader = AsyncMock(return_value=profile)
    monkeypatch.setattr(main_module.m365_access_copy_service, "get_access_profile", loader)

    with TestClient(app) as client:
        response = client.get("/m365/mailboxes/access-profile", params={"upn": "ALICE@contoso.com"})

    assert response.status_code == 200
    assert response.json() == profile
    loader.assert_awaited_once_with(42, "alice@contoso.com")


def test_access_profile_endpoint_unknown_mailbox_404(monkeypatch, mock_startup):
    monkeypatch.setattr(main_module, "_load_license_context", _context(super_admin=True))
    monkeypatch.setattr(main_module.m365_service, "get_user_mailboxes", AsyncMock(return_value=_MAILBOXES))

    with TestClient(app) as client:
        response = client.get("/m365/mailboxes/access-profile", params={"upn": "eve@evil.com"})

    assert response.status_code == 404


def test_copy_access_endpoint_requires_write(monkeypatch, mock_startup):
    monkeypatch.setattr(main_module, "_load_license_context", _context(super_admin=False))
    copy_mock = AsyncMock()
    monkeypatch.setattr(main_module.m365_access_copy_service, "copy_access", copy_mock)

    with TestClient(app) as client:
        response = client.post(
            "/m365/mailboxes/copy-access",
            json={"source_upn": "alice@contoso.com", "target_upn": "bob@contoso.com", "group_ids": ["g"]},
            headers=_JSON_HEADERS,
        )

    assert response.status_code == 403
    copy_mock.assert_not_called()


def test_copy_access_endpoint_copies_between_known_mailboxes(monkeypatch, mock_startup):
    monkeypatch.setattr(main_module, "_load_license_context", _context(super_admin=True))
    monkeypatch.setattr(main_module.m365_service, "get_user_mailboxes", AsyncMock(return_value=_MAILBOXES))
    result = {
        "groups": [{"id": "g", "display_name": "Sales", "status": "added"}],
        "mailboxes": [],
        "summary": {"added": 1, "already": 0, "skipped": 0, "failed": 0},
    }
    copy_mock = AsyncMock(return_value=result)
    monkeypatch.setattr(main_module.m365_access_copy_service, "copy_access", copy_mock)

    with TestClient(app) as client:
        response = client.post(
            "/m365/mailboxes/copy-access",
            json={"source_upn": "alice@contoso.com", "target_upn": "bob@contoso.com",
                  "group_ids": ["g", 5], "mailbox_emails": "not-a-list"},
            headers=_JSON_HEADERS,
        )

    assert response.status_code == 200
    assert response.json() == result
    copy_mock.assert_awaited_once_with(
        42,
        source_upn="alice@contoso.com",
        target_upn="bob@contoso.com",
        group_ids=["g"],
        mailbox_emails=[],
    )
    main_module.audit_service.record.assert_awaited_once()


@pytest.mark.parametrize(
    "payload, expected",
    [
        ({"source_upn": "alice@contoso.com", "target_upn": "eve@evil.com", "group_ids": ["g"]}, 404),
        ({"source_upn": "alice@contoso.com", "target_upn": "alice@contoso.com", "group_ids": ["g"]}, 400),
        ({"source_upn": "alice@contoso.com", "target_upn": "bob@contoso.com"}, 400),
    ],
)
def test_copy_access_endpoint_rejects_bad_requests(monkeypatch, mock_startup, payload, expected):
    monkeypatch.setattr(main_module, "_load_license_context", _context(super_admin=True))
    monkeypatch.setattr(main_module.m365_service, "get_user_mailboxes", AsyncMock(return_value=_MAILBOXES))
    copy_mock = AsyncMock()
    monkeypatch.setattr(main_module.m365_access_copy_service, "copy_access", copy_mock)

    with TestClient(app) as client:
        response = client.post("/m365/mailboxes/copy-access", json=payload, headers=_JSON_HEADERS)

    assert response.status_code == expected
    copy_mock.assert_not_called()


# ---------------------------------------------------------------------------
# Page rendering
# ---------------------------------------------------------------------------


def _page_request():
    from starlette.requests import Request

    return Request({
        "type": "http", "method": "GET", "scheme": "https", "path": "/m365/mailboxes/users",
        "root_path": "", "query_string": b"", "headers": [], "server": ("portal.test", 443),
        "app": main_module.app, "router": main_module.app.router,
    })


_ROW = {
    "storage_used_bytes": 1024, "archive_storage_used_bytes": None, "has_archive": False,
    "forwarding_rule_count": 0,
}


async def _render_user_mailboxes(monkeypatch, *, can_write: bool) -> str:
    async def base_context(request, user, *, extra=None):
        context = await main_module._build_public_context(request, extra=extra)
        context.update(current_user=user, user=user, is_super_admin=False, has_admin_access=False,
                       menu_access={}, current_path=request.url.path)
        return context

    monkeypatch.setattr(main_module, "_build_base_context", base_context)
    response = await main_module._render_template(
        "m365/user_mailboxes.html",
        _page_request(),
        {"id": 1, "is_super_admin": False},
        extra={
            "title": "User Mailboxes",
            "company": {"name": "Contoso"},
            "mailboxes": [
                {**_ROW, "user_principal_name": "alice@contoso.com", "display_name": "Alice </script>"},
                {**_ROW, "user_principal_name": "bob@contoso.com", "display_name": None},
            ],
            "synced_at": None,
            "has_credentials": True,
            "active_staff": [],
            "mailbox_kind": "user",
            "mailbox_capabilities": {
                "user_read": True, "shared_read": True, "user_write": can_write,
                "shared_write": False, "sync": False, "destructive": False,
            },
        },
    )
    return response.body.decode()


@pytest.mark.anyio("asyncio")
async def test_user_mailboxes_page_renders_copy_access_modal(monkeypatch):
    html = await _render_user_mailboxes(monkeypatch, can_write=True)
    assert 'data-copy-access-btn' in html
    assert 'id="copy-access-modal"' in html
    assert 'data-mca-submit' in html
    assert "m365_copy_access.js" in html
    # Display names in the JSON config cannot break out of the script block.
    assert "Alice </script>" not in html


@pytest.mark.anyio("asyncio")
async def test_user_mailboxes_page_read_only_hides_copy_controls(monkeypatch):
    html = await _render_user_mailboxes(monkeypatch, can_write=False)
    assert 'data-copy-access-btn' in html
    assert 'data-mca-submit' not in html
    assert 'data-mca-target' not in html
