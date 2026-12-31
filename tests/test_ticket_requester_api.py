"""Test that the ticket requester API returns correct user IDs."""
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
async def test_list_company_staff_users_returns_all_enabled_staff(monkeypatch):
    """Verify that the staff-users endpoint returns registered and unregistered staff."""
    from app.api.routes import companies
    from app.repositories import companies as company_repo
    from app.repositories import staff as staff_repo

    # Mock the company lookup
    async def fake_get_company(company_id):
        if company_id == 1:
            return {"id": 1, "name": "Test Company"}
        return None

    # Mock the staff users query - this returns users from the users table
    async def fake_list_ticket_requester_options(company_id):
        if company_id == 1:
            return [
                {
                    "id": 100,  # Registered users keep the user ID for compatibility
                    "staff_id": 10,
                    "user_id": 100,
                    "requester_value": "user:100",
                    "is_registered_user": True,
                    "email": "john@example.com",
                    "first_name": "John",
                    "last_name": "Doe",
                    "company_id": 1,
                    "created_at": None,
                    "updated_at": None,
                    "is_super_admin": False,
                },
                {
                    "id": 11,  # Unregistered staff use the staff ID as their option ID
                    "staff_id": 11,
                    "user_id": None,
                    "requester_value": "staff:11",
                    "is_registered_user": False,
                    "email": "jane@example.com",
                    "first_name": "Jane",
                    "last_name": "Smith",
                    "company_id": 1,
                    "created_at": None,
                    "updated_at": None,
                    "is_super_admin": False,
                },
            ]
        return []

    monkeypatch.setattr(company_repo, "get_company_by_id", fake_get_company)
    monkeypatch.setattr(staff_repo, "list_ticket_requester_options", fake_list_ticket_requester_options)

    # Test the endpoint function directly
    result = await companies.list_company_staff_users(
        company_id=1,
        _=None,
        __={"id": 1, "is_super_admin": True},  # Mock current user
    )

    # Verify we get requester options for both registered and unregistered staff.
    assert len(result) == 2
    assert result[0].id == 100
    assert result[0].staff_id == 10
    assert result[0].user_id == 100
    assert result[0].requester_value == "user:100"
    assert result[0].email == "john@example.com"
    assert result[1].id == 11
    assert result[1].staff_id == 11
    assert result[1].user_id is None
    assert result[1].requester_value == "staff:11"
    assert result[1].email == "jane@example.com"


@pytest.mark.anyio
async def test_list_company_staff_users_omits_invalid_email_addresses(monkeypatch):
    """Invalid staff email addresses must not prevent valid requesters loading."""
    from app.api.routes import companies
    from app.repositories import companies as company_repo
    from app.repositories import staff as staff_repo

    monkeypatch.setattr(
        company_repo,
        "get_company_by_id",
        AsyncMock(return_value={"id": 1, "name": "Test Company"}),
    )
    monkeypatch.setattr(
        staff_repo,
        "list_ticket_requester_options",
        AsyncMock(
            return_value=[
                {
                    "id": 10,
                    "staff_id": 10,
                    "requester_value": "staff:10",
                    "email": "valid@example.com",
                },
                {
                    "id": 11,
                    "staff_id": 11,
                    "requester_value": "staff:11",
                    "email": "",
                },
                {
                    "id": 12,
                    "staff_id": 12,
                    "requester_value": "staff:12",
                    "email": "not-an-email",
                },
            ]
        ),
    )

    result = await companies.list_company_staff_users(
        company_id=1,
        _=None,
        __={"id": 1, "is_super_admin": True},
    )

    assert [option.email for option in result] == ["valid@example.com"]


@pytest.mark.anyio
async def test_list_company_staff_users_company_not_found(monkeypatch):
    """Verify that the endpoint returns 404 for non-existent company."""
    from app.api.routes import companies
    from app.repositories import companies as company_repo

    async def fake_get_company(company_id):
        return None

    monkeypatch.setattr(company_repo, "get_company_by_id", fake_get_company)

    # Test that non-existent company raises HTTPException
    with pytest.raises(HTTPException) as exc_info:
        await companies.list_company_staff_users(
            company_id=999,
            _=None,
            __={"id": 1, "is_super_admin": True},
        )
    
    assert exc_info.value.status_code == 404
    assert "Company not found" in exc_info.value.detail
