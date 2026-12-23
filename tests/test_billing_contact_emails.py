"""Custom (non-staff) billing contact email addresses."""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app import main
from app.features.companies import handlers
from app.repositories import billing_contacts as billing_contacts_repo
from app.services import subscription_renewals as renewals_service

ROOT = Path(__file__).parent.parent


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _json_request(path: str, body: Any) -> Request:
    payload = json.dumps(body).encode()

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": payload, "more_body": False}

    scope = {
        "type": "http",
        "method": "POST",
        "path": path,
        "headers": [(b"content-type", b"application/json")],
    }
    return Request(scope, receive)


@pytest.fixture
def super_admin(monkeypatch):
    monkeypatch.setattr(
        main, "_require_super_admin_page", AsyncMock(return_value=({"id": 1}, None))
    )


# -- migration -----------------------------------------------------------------


def test_migration_creates_billing_contact_emails_table():
    content = (ROOT / "migrations" / "606_billing_contact_emails.sql").read_text()
    assert content.startswith("-- phase: expand")
    assert "CREATE TABLE IF NOT EXISTS billing_contact_emails" in content
    assert "UNIQUE KEY uq_billing_contact_emails_company_email (company_id, email)" in content
    assert "REFERENCES companies(id) ON DELETE CASCADE" in content


# -- repository ----------------------------------------------------------------


@pytest.mark.anyio
async def test_add_billing_contact_email_reuses_existing_address():
    existing = {
        "id": 3,
        "company_id": 5,
        "email": "accounts@example.org",
        "name": None,
        "created_at": None,
    }
    mock_execute = AsyncMock()
    with patch.object(billing_contacts_repo.db, "fetch_one", AsyncMock(return_value=existing)), \
         patch.object(billing_contacts_repo.db, "execute", mock_execute):
        contact = await billing_contacts_repo.add_billing_contact_email(
            5, "ACCOUNTS@example.org"
        )
    mock_execute.assert_not_awaited()
    assert contact["email_id"] == 3
    assert contact["kind"] == "email"


@pytest.mark.anyio
async def test_add_billing_contact_email_inserts_with_bound_values():
    inserted = {
        "id": 9,
        "company_id": 5,
        "email": "books@example.org",
        "name": "Bookkeeper",
        "created_at": None,
    }
    mock_execute = AsyncMock()
    with patch.object(
        billing_contacts_repo.db, "fetch_one", AsyncMock(side_effect=[None, inserted])
    ), patch.object(billing_contacts_repo.db, "execute", mock_execute):
        contact = await billing_contacts_repo.add_billing_contact_email(
            5, "books@example.org", "Bookkeeper"
        )
    sql, params = mock_execute.await_args.args
    assert "books@example.org" not in sql
    assert params == (5, "books@example.org", "Bookkeeper")
    assert contact["email_id"] == 9
    assert contact["name"] == "Bookkeeper"


@pytest.mark.anyio
async def test_remove_billing_contact_email_scopes_to_company():
    mock_execute = AsyncMock()
    with patch.object(billing_contacts_repo.db, "execute", mock_execute):
        await billing_contacts_repo.remove_billing_contact_email(5, 9)
    sql, params = mock_execute.await_args.args
    assert "company_id = %s AND id = %s" in sql
    assert params == (5, 9)


@pytest.mark.anyio
async def test_get_billing_contacts_for_companies_includes_custom_emails():
    staff_rows = [{"company_id": 1, "staff_id": 10, "email": "staff@example.com"}]
    custom_rows = [
        {"company_id": 1, "email": "accounts@example.org"},
        {"company_id": 1, "email": "STAFF@example.com"},
        {"company_id": 2, "email": "books@example.net"},
    ]
    mock_fetch_all = AsyncMock(side_effect=[staff_rows, custom_rows])
    with patch.object(billing_contacts_repo.db, "fetch_all", mock_fetch_all):
        result = await billing_contacts_repo.get_billing_contacts_for_companies([1, 2])

    assert result == {
        1: [
            {"staff_id": 10, "email": "staff@example.com"},
            {"staff_id": None, "email": "accounts@example.org"},
        ],
        2: [{"staff_id": None, "email": "books@example.net"}],
    }
    for call in mock_fetch_all.await_args_list:
        sql, params = call.args
        assert "IN (%s, %s)" in sql
        assert params == (1, 2)


# -- admin handlers ------------------------------------------------------------


@pytest.mark.anyio
async def test_admin_add_billing_contact_email(monkeypatch, super_admin):
    from app.repositories import companies as company_repo

    monkeypatch.setattr(company_repo, "get_company_by_id", AsyncMock(return_value={"id": 4}))
    monkeypatch.setattr(
        billing_contacts_repo,
        "list_staff_billing_contacts_for_company",
        AsyncMock(return_value=[]),
    )
    add_mock = AsyncMock(
        return_value={
            "kind": "email",
            "email_id": 12,
            "email": "accounts@example.org",
            "name": "Accounts",
        }
    )
    monkeypatch.setattr(billing_contacts_repo, "add_billing_contact_email", add_mock)

    response = await handlers.admin_add_billing_contact_email(
        4,
        _json_request(
            "/admin/companies/4/billing-contacts/emails/add",
            {"email": "  accounts@example.org ", "name": " Accounts "},
        ),
    )

    add_mock.assert_awaited_once_with(4, "accounts@example.org", "Accounts")
    body = json.loads(response.body)
    assert body["contact"]["email_id"] == 12
    assert body["contact"]["kind"] == "email"


@pytest.mark.anyio
@pytest.mark.parametrize("email", ["", "not-an-email", "a@" + "b" * 260 + ".com"])
async def test_admin_add_billing_contact_email_rejects_invalid(monkeypatch, super_admin, email):
    add_mock = AsyncMock()
    monkeypatch.setattr(billing_contacts_repo, "add_billing_contact_email", add_mock)
    with pytest.raises(HTTPException) as exc:
        await handlers.admin_add_billing_contact_email(
            4,
            _json_request("/admin/companies/4/billing-contacts/emails/add", {"email": email}),
        )
    assert exc.value.status_code == 400
    add_mock.assert_not_awaited()


@pytest.mark.anyio
async def test_admin_add_billing_contact_email_rejects_staff_duplicate(monkeypatch, super_admin):
    from app.repositories import companies as company_repo

    monkeypatch.setattr(company_repo, "get_company_by_id", AsyncMock(return_value={"id": 4}))
    monkeypatch.setattr(
        billing_contacts_repo,
        "list_staff_billing_contacts_for_company",
        AsyncMock(return_value=[{"staff_id": 1, "email": "Bill@Example.com"}]),
    )
    add_mock = AsyncMock()
    monkeypatch.setattr(billing_contacts_repo, "add_billing_contact_email", add_mock)
    with pytest.raises(HTTPException) as exc:
        await handlers.admin_add_billing_contact_email(
            4,
            _json_request(
                "/admin/companies/4/billing-contacts/emails/add",
                {"email": "bill@example.com"},
            ),
        )
    assert exc.value.status_code == 400
    add_mock.assert_not_awaited()


@pytest.mark.anyio
async def test_admin_remove_billing_contact_email(monkeypatch, super_admin):
    remove_mock = AsyncMock()
    monkeypatch.setattr(billing_contacts_repo, "remove_billing_contact_email", remove_mock)
    response = await handlers.admin_remove_billing_contact_email(
        4, 12, _json_request("/admin/companies/4/billing-contacts/emails/12/remove", {})
    )
    remove_mock.assert_awaited_once_with(4, 12)
    assert json.loads(response.body) == {"success": True}


def test_billing_contact_email_routes_registered():
    from app.features.companies.admin_routes import router

    paths = {getattr(route, "path", None) for route in router.routes}
    assert "/admin/companies/{company_id}/billing-contacts/emails/add" in paths
    assert "/admin/companies/{company_id}/billing-contacts/emails/{email_id}/remove" in paths


# -- renewal reminders ---------------------------------------------------------


@pytest.mark.anyio
async def test_renewal_reminder_recipients_include_custom_emails(monkeypatch):
    monkeypatch.setattr(
        renewals_service.billing_contacts_repo,
        "list_billing_contacts_for_company",
        AsyncMock(
            return_value=[
                {"kind": "staff", "staff_id": 1, "email": "bill@example.com"},
                {"kind": "email", "staff_id": None, "email": "accounts@example.org"},
                {"kind": "email", "staff_id": None, "email": "BILL@example.com"},
                {"kind": "email", "staff_id": None, "email": "broken"},
            ]
        ),
    )
    recipients = await renewals_service._billing_recipient_emails(7, "bill@example.com")
    assert recipients == ["bill@example.com", "accounts@example.org"]


@pytest.mark.anyio
async def test_custom_email_alone_is_a_valid_billing_contact(monkeypatch):
    monkeypatch.setattr(
        renewals_service.billing_contacts_repo,
        "list_billing_contacts_for_company",
        AsyncMock(
            return_value=[
                {
                    "kind": "email",
                    "staff_id": None,
                    "email": "accounts@example.org",
                    "first_name": "Accounts",
                    "last_name": None,
                }
            ]
        ),
    )
    contact, email, error = await renewals_service._select_billing_contact(7)
    assert email == "accounts@example.org"
    assert error is None
    assert contact["staff_id"] is None


# -- template ------------------------------------------------------------------


def test_company_edit_template_offers_custom_billing_email():
    template = (ROOT / "app" / "templates" / "admin" / "company_edit.html").read_text()
    section_start = template.index('id="ce-billing-contacts"')
    section_end = template.index('<section class="card card--panel ce-section"', section_start)
    section = template[section_start:section_end]
    assert "data-billing-email-input" in section
    assert "data-billing-email-add" in section
    assert "data-billing-email-remove" in section
    assert "js/company_edit_page.js" in template
    script = (ROOT / "app" / "static" / "js" / "company_edit_page.js").read_text()
    assert "billing-contacts/emails/add" in script
