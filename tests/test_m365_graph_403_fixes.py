"""Tests for Microsoft Graph 403 error fixes.

Covers:
- _graph_get supports extra_headers (needed for ConsistencyLevel: eventual)
- _sync_staff_assignments sends ConsistencyLevel: eventual + $count=true

The test for _check_audit_log_enabled returning STATUS_UNKNOWN (not STATUS_FAIL)
on 403 is in tests/test_cis_benchmark.py::test_check_audit_log_enabled_unknown_on_403.
"""
from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services import m365 as m365_service
from app.services.m365 import (
    M365Error,
    _graph_get,
    _graph_object_id,
    _graph_path_segment,
    _validate_graph_url,
)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


# ---------------------------------------------------------------------------
# _graph_get extra_headers
# ---------------------------------------------------------------------------


@pytest.mark.anyio("asyncio")
async def test_graph_get_sends_extra_headers():
    """_graph_get forwards extra_headers to the HTTP request."""
    captured_headers: dict[str, str] = {}

    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = {"value": []}

    async def mock_get(url: str, headers: dict[str, str]) -> Any:
        captured_headers.update(headers)
        return mock_response

    mock_client = MagicMock()
    mock_client.get = mock_get
    mock_client_ctx = MagicMock()
    mock_client_ctx.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client_ctx.__aexit__ = AsyncMock(return_value=None)

    with patch("app.services.m365.httpx.AsyncClient", return_value=mock_client_ctx):
        await _graph_get(
            "fake-token",
            "https://graph.microsoft.com/v1.0/test",
            extra_headers={"ConsistencyLevel": "eventual"},
        )

    assert captured_headers.get("ConsistencyLevel") == "eventual"
    assert captured_headers.get("Authorization") == "Bearer fake-token"


@pytest.mark.anyio("asyncio")
async def test_graph_get_without_extra_headers_still_works():
    """_graph_get works normally when no extra_headers are provided."""
    captured_headers: dict[str, str] = {}

    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = {"result": "ok"}

    async def mock_get(url: str, headers: dict[str, str]) -> Any:
        captured_headers.update(headers)
        return mock_response

    mock_client = MagicMock()
    mock_client.get = mock_get
    mock_client_ctx = MagicMock()
    mock_client_ctx.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client_ctx.__aexit__ = AsyncMock(return_value=None)

    with patch("app.services.m365.httpx.AsyncClient", return_value=mock_client_ctx):
        result = await _graph_get("fake-token", "https://graph.microsoft.com/v1.0/test")

    assert result == {"result": "ok"}
    # Only the Authorization header should be present (no ConsistencyLevel)
    assert "ConsistencyLevel" not in captured_headers
    assert captured_headers.get("Authorization") == "Bearer fake-token"


@pytest.mark.parametrize(
    "url",
    [
        "https://user@graph.microsoft.com/v1.0/users",
        "https://graph.microsoft.com/v1.0",
        "https://graph.microsoft.com/v1.0/",
        "https://graph.microsoft.com/v1.0//users",
        "https://graph.microsoft.com/v1.0/users#fragment",
        "https://graph.microsoft.com/v1.0/users/../groups",
    ],
    ids=[
        "embedded credentials",
        "missing resource path",
        "empty resource path segment",
        "double slash",
        "fragment",
        "relative path segment",
    ],
)
def test_graph_validate_url_rejects_unsafe_components(url: str):
    """_validate_graph_url rejects Graph URLs with unsafe authority/path parts."""
    with pytest.raises(M365Error):
        _validate_graph_url(url)


def test_graph_path_segment_encodes_path_separators():
    """_graph_path_segment neutralizes path separators in dynamic IDs."""
    assert _graph_path_segment("user/../../mailFolders") == "user%2F..%2F..%2FmailFolders"


def test_graph_object_id_rejects_non_guid_values():
    """_graph_object_id only accepts directory object GUIDs."""
    with pytest.raises(M365Error):
        _graph_object_id("user/../../owners")



# ---------------------------------------------------------------------------
# _sync_staff_assignments uses ConsistencyLevel: eventual
# ---------------------------------------------------------------------------


@pytest.mark.anyio("asyncio")
async def test_sync_staff_assignments_sends_consistency_level_header():
    """_sync_staff_assignments sends ConsistencyLevel: eventual for the
    advanced assignedLicenses filter query.

    Microsoft Graph requires ConsistencyLevel: eventual (plus $count=true) for
    $filter=assignedLicenses/any(...) – without it the API returns a 400 error.
    """
    captured_urls: list[str] = []
    captured_extra_headers: list[dict[str, str] | None] = []

    async def mock_graph_get(
        token: str,
        url: str,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        captured_urls.append(url)
        captured_extra_headers.append(extra_headers)
        return {"value": []}

    with (
        patch.object(m365_service, "_graph_get", side_effect=mock_graph_get),
        patch.object(m365_service.license_repo, "list_staff_for_license", AsyncMock(return_value=[])),
        patch.object(m365_service.license_repo, "bulk_unlink_staff", AsyncMock()),
    ):
        await m365_service._sync_staff_assignments(
            company_id=1,
            license_id=10,
            access_token="fake-token",
            sku_id="84a661c4-e949-4bd2-a560-ed7766fcaf2b",
        )

    assert len(captured_urls) == 1
    url = captured_urls[0]
    # Advanced query parameters must be present
    assert "$count=true" in url
    assert "assignedLicenses/any" in url

    # ConsistencyLevel header must be sent
    assert captured_extra_headers[0] is not None
    assert captured_extra_headers[0].get("ConsistencyLevel") == "eventual"


@pytest.mark.anyio("asyncio")
async def test_sync_staff_assignments_url_includes_count_param():
    """_sync_staff_assignments includes $count=true in the URL query string."""
    captured_urls: list[str] = []

    async def mock_graph_get(
        token: str,
        url: str,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        captured_urls.append(url)
        return {"value": []}

    with (
        patch.object(m365_service, "_graph_get", side_effect=mock_graph_get),
        patch.object(m365_service.license_repo, "list_staff_for_license", AsyncMock(return_value=[])),
        patch.object(m365_service.license_repo, "bulk_unlink_staff", AsyncMock()),
    ):
        await m365_service._sync_staff_assignments(
            company_id=1,
            license_id=10,
            access_token="fake-token",
            sku_id="84a661c4-e949-4bd2-a560-ed7766fcaf2b",
        )

    assert len(captured_urls) == 1
    assert "$count=true" in captured_urls[0]


@pytest.mark.anyio("asyncio")
async def test_sync_staff_assignments_follows_pagination_with_consistency_level():
    """_sync_staff_assignments follows @odata.nextLink pagination and sends
    ConsistencyLevel: eventual on every page, including paginated requests.

    Microsoft Graph requires ConsistencyLevel: eventual on ALL requests
    (including @odata.nextLink pages) for advanced filter queries –
    without it subsequent pages return 403 Forbidden.

    This test verifies the fix for the bug where subsequent clients (with
    more than the default page size of users per license) were failing with
    'Microsoft Graph request failed (403)'.
    """
    call_count = 0
    captured_extra_headers: list[dict[str, str] | None] = []
    captured_urls: list[str] = []

    async def mock_graph_get(
        token: str,
        url: str,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        nonlocal call_count
        captured_extra_headers.append(extra_headers)
        captured_urls.append(url)
        call_count += 1
        if call_count == 1:
            return {
                "value": [
                    {"id": "u1", "mail": "user1@example.com", "givenName": "User", "surname": "One"},
                ],
                "@odata.nextLink": "https://graph.microsoft.com/v1.0/users?$skiptoken=page2",
            }
        return {
            "value": [
                {"id": "u2", "mail": "user2@example.com", "givenName": "User", "surname": "Two"},
            ],
        }

    with (
        patch.object(m365_service, "_graph_get", side_effect=mock_graph_get),
        patch.object(
            m365_service.staff_repo,
            "get_staff_by_company_and_email",
            AsyncMock(return_value={"id": 99, "email": "user@example.com"}),
        ),
        patch.object(m365_service.license_repo, "link_staff_to_license", AsyncMock()),
        patch.object(m365_service.license_repo, "list_staff_for_license", AsyncMock(return_value=[])),
        patch.object(m365_service.license_repo, "bulk_unlink_staff", AsyncMock()),
    ):
        await m365_service._sync_staff_assignments(
            company_id=1,
            license_id=10,
            access_token="fake-token",
            sku_id="84a661c4-e949-4bd2-a560-ed7766fcaf2b",
        )

    # Both pages must have been fetched
    assert call_count == 2

    # ConsistencyLevel: eventual must be sent on EVERY page request
    for headers in captured_extra_headers:
        assert headers is not None, "extra_headers must not be None on any page"
        assert headers.get("ConsistencyLevel") == "eventual", (
            "ConsistencyLevel: eventual must be sent on all pages to avoid 403"
        )

    # The second request must use the nextLink URL
    assert captured_urls[1] == "https://graph.microsoft.com/v1.0/users?$skiptoken=page2"


@pytest.mark.anyio("asyncio")
async def test_get_all_users_expands_manager():
    """get_all_users expands each user's manager so the org chart can be built."""
    captured_urls: list[str] = []

    async def mock_graph_get(
        token: str,
        url: str,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        captured_urls.append(url)
        return {"value": []}

    with (
        patch.object(m365_service, "acquire_access_token", AsyncMock(return_value="fake-token")),
        patch.object(m365_service, "_graph_get", side_effect=mock_graph_get),
    ):
        await m365_service.get_all_users(1)

    assert "$expand=manager(" in captured_urls[0]


# ---------------------------------------------------------------------------
# get_all_users fetches all users (including disabled) with accountEnabled in $select
# ---------------------------------------------------------------------------


@pytest.mark.anyio("asyncio")
async def test_get_all_users_includes_account_enabled_in_select():
    """get_all_users includes accountEnabled in $select so callers can detect ex-staff.

    The function no longer filters by accountEnabled=true – it returns ALL users
    (enabled and disabled) so the importer can mark blocked accounts as ex-staff.
    """
    captured_urls: list[str] = []

    async def mock_graph_get(
        token: str,
        url: str,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        captured_urls.append(url)
        return {"value": []}

    with (
        patch.object(m365_service, "acquire_access_token", AsyncMock(return_value="fake-token")),
        patch.object(m365_service, "_graph_get", side_effect=mock_graph_get),
    ):
        await m365_service.get_all_users(1)

    assert len(captured_urls) >= 1
    assert "accountEnabled" in captured_urls[0]
    # No longer filtered – all users are returned regardless of enabled state
    assert "accountEnabled eq true" not in captured_urls[0]


@pytest.mark.anyio("asyncio")
async def test_get_all_users_follows_odata_pagination():
    """get_all_users follows @odata.nextLink pagination across multiple pages."""
    call_count = 0

    async def mock_graph_get(
        token: str,
        url: str,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return {
                "value": [{"id": "user1", "mail": "user1@example.com"}],
                "@odata.nextLink": "https://graph.microsoft.com/v1.0/users?$skiptoken=abc",
            }
        return {"value": [{"id": "user2", "mail": "user2@example.com"}]}

    with (
        patch.object(m365_service, "acquire_access_token", AsyncMock(return_value="fake-token")),
        patch.object(m365_service, "_graph_get", side_effect=mock_graph_get),
    ):
        users = await m365_service.get_all_users(1)

    assert call_count == 2
    assert len(users) == 2


@pytest.mark.anyio("asyncio")
async def test_get_all_users_returns_both_enabled_and_disabled():
    """get_all_users returns all users including those with accountEnabled=False."""
    m365_users = [
        {"id": "u1", "mail": "active@example.com", "accountEnabled": True},
        {"id": "u2", "mail": "blocked@example.com", "accountEnabled": False},
    ]

    async def mock_graph_get(
        token: str,
        url: str,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        return {"value": m365_users}

    with (
        patch.object(m365_service, "acquire_access_token", AsyncMock(return_value="fake-token")),
        patch.object(m365_service, "_graph_get", side_effect=mock_graph_get),
    ):
        users = await m365_service.get_all_users(1)

    assert len(users) == 2
    emails = {u["mail"] for u in users}
    assert "active@example.com" in emails
    assert "blocked@example.com" in emails


# ---------------------------------------------------------------------------
# _graph_get wraps httpx network errors as M365Error
# ---------------------------------------------------------------------------


@pytest.mark.anyio("asyncio")
async def test_graph_get_wraps_timeout_as_m365_error():
    """_graph_get wraps httpx.ReadTimeout in M365Error with a descriptive message."""
    import httpx

    mock_client = MagicMock()
    # httpcore can raise exceptions with an empty message string; httpx maps them
    # via str(exc) which then produces e.g. ReadTimeout(""). This simulates the
    # real scenario that caused sync_m365_mailboxes to record error: "".
    mock_client.get = AsyncMock(side_effect=httpx.ReadTimeout("", request=MagicMock()))
    mock_client_ctx = MagicMock()
    mock_client_ctx.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client_ctx.__aexit__ = AsyncMock(return_value=None)

    with patch("app.services.m365.httpx.AsyncClient", return_value=mock_client_ctx):
        with pytest.raises(M365Error) as exc_info:
            await _graph_get("token", "https://graph.microsoft.com/v1.0/users")

    assert str(exc_info.value)  # message must never be empty
    assert "ReadTimeout" in str(exc_info.value)


@pytest.mark.anyio("asyncio")
async def test_graph_get_wraps_connect_error_as_m365_error():
    """_graph_get wraps httpx.ConnectError in M365Error with a descriptive message."""
    import httpx

    mock_client = MagicMock()
    # httpcore can raise exceptions with an empty message string; httpx maps them
    # via str(exc) which then produces e.g. ConnectError(""). This simulates the
    # real scenario that caused sync_m365_mailboxes to record error: "".
    mock_client.get = AsyncMock(side_effect=httpx.ConnectError("", request=MagicMock()))
    mock_client_ctx = MagicMock()
    mock_client_ctx.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client_ctx.__aexit__ = AsyncMock(return_value=None)

    with patch("app.services.m365.httpx.AsyncClient", return_value=mock_client_ctx):
        with pytest.raises(M365Error) as exc_info:
            await _graph_get("token", "https://graph.microsoft.com/v1.0/users")

    assert str(exc_info.value)  # message must never be empty
    assert "ConnectError" in str(exc_info.value)
