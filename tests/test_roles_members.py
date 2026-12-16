"""Listing who holds a role, for the role catalogue's members modal."""
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.api.routes import roles as roles_routes
from app.repositories import roles as role_repo


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
async def test_list_members_for_role_binds_role_id_and_formats_names(monkeypatch):
    fetch_all = AsyncMock(
        return_value=[
            {"membership_id": 1, "user_id": 10, "company_id": 3, "status": "active", "email": "ada@example.com", "first_name": "Ada", "last_name": "Lovelace", "company_name": "Acme"},
            {"membership_id": 2, "user_id": 11, "company_id": 3, "status": "invited", "email": "bob@example.com", "first_name": None, "last_name": " ", "company_name": "Acme"},
        ]
    )
    monkeypatch.setattr(role_repo.db, "fetch_all", fetch_all)

    members = await role_repo.list_members_for_role(7)

    sql, params = fetch_all.await_args.args
    assert "WHERE m.role_id = %s" in sql
    assert params == (7,)
    assert members[0]["name"] == "Ada Lovelace"
    assert members[0]["company_name"] == "Acme"
    assert members[1]["name"] == "bob@example.com"
    assert members[1]["status"] == "invited"


@pytest.mark.anyio
async def test_list_role_members_returns_members(monkeypatch):
    members = [{"membership_id": 1, "user_id": 10, "company_id": 3, "company_name": "Acme", "name": "Ada", "email": "ada@example.com", "status": "active"}]
    monkeypatch.setattr(roles_routes.role_repo, "get_role_by_id", AsyncMock(return_value={"id": 7}))
    lister = AsyncMock(return_value=members)
    monkeypatch.setattr(roles_routes.role_repo, "list_members_for_role", lister)

    result = await roles_routes.list_role_members(7, _=None, __={"id": 1})

    assert result == members
    lister.assert_awaited_once_with(7)


@pytest.mark.anyio
async def test_list_role_members_unknown_role_is_404(monkeypatch):
    monkeypatch.setattr(roles_routes.role_repo, "get_role_by_id", AsyncMock(return_value=None))

    with pytest.raises(HTTPException) as excinfo:
        await roles_routes.list_role_members(99, _=None, __={"id": 1})

    assert excinfo.value.status_code == 404
