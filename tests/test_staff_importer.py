from __future__ import annotations

import pytest

from app.services import staff_importer


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def test_find_existing_staff_matches_email():
    existing = [
        {"first_name": "John", "last_name": "Doe", "email": "john@example.com"},
    ]
    result = staff_importer._find_existing_staff(  # type: ignore[attr-defined]
        existing,
        first_name="John",
        last_name="Doe",
        email="john@example.com",
    )
    assert result == existing[0]


def test_find_existing_staff_treats_different_email_as_new():
    existing = [
        {"first_name": "John", "last_name": "Doe", "email": "john@example.com"},
    ]
    result = staff_importer._find_existing_staff(  # type: ignore[attr-defined]
        existing,
        first_name="John",
        last_name="Doe",
        email="john2@example.com",
    )
    assert result is None


def test_find_existing_staff_matches_by_name_when_email_missing():
    existing = [
        {"first_name": "Jane", "last_name": "Smith", "email": None},
    ]
    result = staff_importer._find_existing_staff(  # type: ignore[attr-defined]
        existing,
        first_name="Jane",
        last_name="Smith",
        email=None,
    )
    assert result == existing[0]


@pytest.mark.anyio
async def test_import_contacts_raises_when_no_syncro_and_no_m365(monkeypatch):
    """If the company has neither a Syncro mapping nor M365 credentials, raise an error."""
    from app.services import syncro as syncro_service

    monkeypatch.setattr(
        "app.repositories.companies.get_company_by_id",
        lambda *_, **__: _async_return({"id": 1, "syncro_company_id": None}),
    )
    monkeypatch.setattr(
        "app.services.m365.get_credentials",
        lambda *_, **__: _async_return(None),
    )

    with pytest.raises(syncro_service.SyncroConfigurationError):
        await staff_importer.import_contacts_for_company(1)


@pytest.mark.anyio
async def test_import_contacts_uses_syncro_when_configured(monkeypatch):
    """When a Syncro mapping is present, staff is imported from Syncro."""
    monkeypatch.setattr(
        "app.repositories.companies.get_company_by_id",
        lambda *_, **__: _async_return({"id": 1, "syncro_company_id": "syncro-123"}),
    )
    monkeypatch.setattr(
        "app.services.syncro.get_contacts",
        lambda *_, **__: _async_return(
            [
                {
                    "id": 42,
                    "first_name": "Alice",
                    "last_name": "Smith",
                    "email": "alice@example.com",
                }
            ]
        ),
    )
    monkeypatch.setattr(
        "app.repositories.staff.list_all_staff_for_import",
        lambda *_, **__: _async_return([]),
    )
    created_calls: list[dict] = []

    async def fake_create_staff(**kwargs):
        created_calls.append(kwargs)
        return {**kwargs, "id": 100}

    monkeypatch.setattr("app.repositories.staff.create_staff", fake_create_staff)

    summary = await staff_importer.import_contacts_for_company(1)
    assert summary.created == 1
    assert summary.updated == 0
    assert len(created_calls) == 1
    assert created_calls[0]["email"] == "alice@example.com"
    assert created_calls[0]["syncro_contact_id"] == "42"


@pytest.mark.anyio
async def test_import_contacts_falls_back_to_m365_when_no_syncro(monkeypatch):
    """When Syncro mapping is absent but M365 credentials exist, staff is imported from M365."""
    monkeypatch.setattr(
        "app.repositories.companies.get_company_by_id",
        lambda *_, **__: _async_return({"id": 2, "syncro_company_id": None}),
    )
    monkeypatch.setattr(
        "app.services.m365.get_credentials",
        lambda *_, **__: _async_return({"client_id": "abc", "tenant_id": "xyz"}),
    )
    monkeypatch.setattr(
        "app.services.m365.get_all_users",
        lambda *_, **__: _async_return(
            [
                {
                    "givenName": "Bob",
                    "surname": "Jones",
                    "mail": "bob@example.com",
                    "mobilePhone": "+61400000000",
                    "businessPhones": [],
                    "streetAddress": "1 Main St",
                    "city": "Sydney",
                    "state": "NSW",
                    "postalCode": "2000",
                    "country": "Australia",
                    "department": "Engineering",
                    "jobTitle": "Developer",
                }
            ]
        ),
    )
    monkeypatch.setattr(
        "app.repositories.staff.list_all_staff_for_import",
        lambda *_, **__: _async_return([]),
    )
    created_calls: list[dict] = []

    async def fake_create_staff(**kwargs):
        created_calls.append(kwargs)
        return {**kwargs, "id": 200}

    monkeypatch.setattr("app.repositories.staff.create_staff", fake_create_staff)
    monkeypatch.setattr(
        "app.repositories.staff.delete_m365_staff_not_in",
        lambda *_, **__: _async_return(0),
    )

    summary = await staff_importer.import_contacts_for_company(2)
    assert summary.created == 1
    assert summary.updated == 0
    assert len(created_calls) == 1
    assert created_calls[0]["email"] == "bob@example.com"
    assert created_calls[0]["department"] == "Engineering"
    assert created_calls[0]["job_title"] == "Developer"
    assert created_calls[0]["syncro_contact_id"] is None


@pytest.mark.anyio
async def test_import_m365_skips_users_without_name(monkeypatch):
    """M365 users with no name or displayName are skipped."""
    monkeypatch.setattr(
        "app.repositories.companies.get_company_by_id",
        lambda *_, **__: _async_return({"id": 3, "syncro_company_id": None}),
    )
    monkeypatch.setattr(
        "app.services.m365.get_credentials",
        lambda *_, **__: _async_return({"client_id": "abc", "tenant_id": "xyz"}),
    )
    monkeypatch.setattr(
        "app.services.m365.get_all_users",
        lambda *_, **__: _async_return(
            [
                # No name at all – should be skipped
                {"givenName": None, "surname": None, "displayName": None, "mail": "noname@example.com"},
                # Valid user
                {"givenName": "Carol", "surname": "White", "displayName": "Carol White", "mail": "carol@example.com"},
            ]
        ),
    )
    monkeypatch.setattr(
        "app.repositories.staff.list_all_staff_for_import",
        lambda *_, **__: _async_return([]),
    )
    created_calls: list[dict] = []

    async def fake_create_staff(**kwargs):
        created_calls.append(kwargs)
        return {**kwargs, "id": 300}

    monkeypatch.setattr("app.repositories.staff.create_staff", fake_create_staff)
    monkeypatch.setattr(
        "app.repositories.staff.delete_m365_staff_not_in",
        lambda *_, **__: _async_return(0),
    )

    summary = await staff_importer.import_contacts_for_company(3)
    assert summary.skipped == 1
    assert summary.created == 1


@pytest.mark.anyio
async def test_import_m365_updates_existing_staff(monkeypatch):
    """M365 import updates an existing staff record matched by email."""
    monkeypatch.setattr(
        "app.repositories.companies.get_company_by_id",
        lambda *_, **__: _async_return({"id": 4, "syncro_company_id": None}),
    )
    monkeypatch.setattr(
        "app.services.m365.get_credentials",
        lambda *_, **__: _async_return({"client_id": "abc", "tenant_id": "xyz"}),
    )
    monkeypatch.setattr(
        "app.services.m365.get_all_users",
        lambda *_, **__: _async_return(
            [{"givenName": "Dave", "surname": "Brown", "mail": "dave@example.com"}]
        ),
    )
    existing = [{"id": 99, "first_name": "Dave", "last_name": "Brown", "email": "dave@example.com"}]
    monkeypatch.setattr(
        "app.repositories.staff.list_all_staff_for_import",
        lambda *_, **__: _async_return(existing),
    )
    updated_calls: list[dict] = []

    async def fake_update_staff(staff_id, **kwargs):
        updated_calls.append({"id": staff_id, **kwargs})

    monkeypatch.setattr("app.repositories.staff.update_staff", fake_update_staff)
    monkeypatch.setattr(
        "app.repositories.staff.delete_m365_staff_not_in",
        lambda *_, **__: _async_return(0),
    )

    summary = await staff_importer.import_contacts_for_company(4)
    assert summary.updated == 1
    assert summary.created == 0
    assert updated_calls[0]["id"] == 99



@pytest.mark.anyio
async def test_import_m365_contacts_bypasses_syncro_when_syncro_id_set(monkeypatch):
    """import_m365_contacts_for_company should use M365 even when a Syncro ID is configured."""
    monkeypatch.setattr(
        "app.services.m365.get_credentials",
        lambda *_, **__: _async_return({"client_id": "abc", "tenant_id": "xyz"}),
    )
    m365_users_called = []

    async def fake_get_all_users(company_id):
        m365_users_called.append(company_id)
        return [{"givenName": "Eve", "surname": "Green", "mail": "eve@example.com"}]

    monkeypatch.setattr("app.services.m365.get_all_users", fake_get_all_users)
    monkeypatch.setattr(
        "app.repositories.staff.list_all_staff_for_import",
        lambda *_, **__: _async_return([]),
    )

    async def fake_create_staff(**kwargs):
        return {**kwargs, "id": 500}

    monkeypatch.setattr("app.repositories.staff.create_staff", fake_create_staff)
    monkeypatch.setattr(
        "app.repositories.staff.delete_m365_staff_not_in",
        lambda *_, **__: _async_return(0),
    )

    # Syncro should never be called
    async def syncro_must_not_be_called(*_, **__):
        raise AssertionError("Syncro should not be called")

    monkeypatch.setattr("app.services.syncro.get_contacts", syncro_must_not_be_called)

    summary = await staff_importer.import_m365_contacts_for_company(5)
    assert summary.created == 1
    assert m365_users_called == [5]


@pytest.mark.anyio
async def test_import_m365_contacts_returns_empty_when_no_credentials(monkeypatch):
    """import_m365_contacts_for_company returns an empty summary when M365 is not configured."""
    monkeypatch.setattr(
        "app.services.m365.get_credentials",
        lambda *_, **__: _async_return(None),
    )

    summary = await staff_importer.import_m365_contacts_for_company(6)
    assert summary.created == 0
    assert summary.updated == 0
    assert summary.skipped == 0
    assert summary.total == 0


@pytest.mark.anyio
async def test_import_m365_removes_m365_staff_not_in_m365(monkeypatch):
    """Staff with source='m365' that are no longer returned by M365 should be deleted."""
    monkeypatch.setattr(
        "app.repositories.companies.get_company_by_id",
        lambda *_, **__: _async_return({"id": 10, "syncro_company_id": None}),
    )
    monkeypatch.setattr(
        "app.services.m365.get_credentials",
        lambda *_, **__: _async_return({"client_id": "abc", "tenant_id": "xyz"}),
    )
    monkeypatch.setattr(
        "app.services.m365.get_all_users",
        lambda *_, **__: _async_return(
            [{"givenName": "Alice", "surname": "Active", "mail": "alice@example.com"}]
        ),
    )
    # Bob is a previously-synced M365 staff who has since left M365
    existing = [
        {"id": 1, "first_name": "Alice", "last_name": "Active", "email": "alice@example.com", "source": "m365"},
        {"id": 2, "first_name": "Bob", "last_name": "Gone", "email": "bob@example.com", "source": "m365"},
    ]
    monkeypatch.setattr(
        "app.repositories.staff.list_all_staff_for_import",
        lambda *_, **__: _async_return(existing),
    )
    updated_calls: list = []

    async def fake_update_staff(staff_id, **kwargs):
        updated_calls.append(staff_id)
        return {**kwargs, "id": staff_id}

    monkeypatch.setattr("app.repositories.staff.update_staff", fake_update_staff)

    deleted: list[str] = []

    async def fake_delete_m365_staff_not_in(company_id, keep_emails):
        for member in existing:
            if member.get("source") == "m365" and member["email"].lower() not in keep_emails:
                deleted.append(member["email"])
        return len(deleted)

    monkeypatch.setattr(
        "app.repositories.staff.delete_m365_staff_not_in",
        fake_delete_m365_staff_not_in,
    )

    summary = await staff_importer.import_m365_contacts_for_company(10)

    assert "bob@example.com" in deleted
    assert "alice@example.com" not in deleted
    assert summary.removed == 1


@pytest.mark.anyio
async def test_import_m365_does_not_remove_manually_added_staff(monkeypatch):
    """Staff with source='manual' must not be removed during M365 sync."""
    monkeypatch.setattr(
        "app.repositories.companies.get_company_by_id",
        lambda *_, **__: _async_return({"id": 11, "syncro_company_id": None}),
    )
    monkeypatch.setattr(
        "app.services.m365.get_credentials",
        lambda *_, **__: _async_return({"client_id": "abc", "tenant_id": "xyz"}),
    )
    monkeypatch.setattr(
        "app.services.m365.get_all_users",
        lambda *_, **__: _async_return(
            [{"givenName": "Alice", "surname": "Active", "mail": "alice@example.com"}]
        ),
    )
    existing = [
        {"id": 1, "first_name": "Alice", "last_name": "Active", "email": "alice@example.com", "source": "m365"},
        {"id": 2, "first_name": "Charlie", "last_name": "Manual", "email": "charlie@example.com", "source": "manual"},
    ]
    monkeypatch.setattr(
        "app.repositories.staff.list_all_staff_for_import",
        lambda *_, **__: _async_return(existing),
    )

    async def fake_update_staff(staff_id, **kwargs):
        return {**kwargs, "id": staff_id}

    monkeypatch.setattr("app.repositories.staff.update_staff", fake_update_staff)

    deleted: list[str] = []

    async def fake_delete_m365_staff_not_in(company_id, keep_emails):
        for member in existing:
            if member.get("source") == "m365" and member["email"].lower() not in keep_emails:
                deleted.append(member["email"])
        return len(deleted)

    monkeypatch.setattr(
        "app.repositories.staff.delete_m365_staff_not_in",
        fake_delete_m365_staff_not_in,
    )

    summary = await staff_importer.import_m365_contacts_for_company(11)

    assert "charlie@example.com" not in deleted
    assert summary.removed == 0


@pytest.mark.anyio
async def test_import_m365_new_staff_has_source_m365(monkeypatch):
    """Newly created staff during M365 sync must have source='m365'."""
    monkeypatch.setattr(
        "app.repositories.companies.get_company_by_id",
        lambda *_, **__: _async_return({"id": 12, "syncro_company_id": None}),
    )
    monkeypatch.setattr(
        "app.services.m365.get_credentials",
        lambda *_, **__: _async_return({"client_id": "abc", "tenant_id": "xyz"}),
    )
    monkeypatch.setattr(
        "app.services.m365.get_all_users",
        lambda *_, **__: _async_return(
            [{"givenName": "Dana", "surname": "New", "mail": "dana@example.com"}]
        ),
    )
    monkeypatch.setattr(
        "app.repositories.staff.list_all_staff_for_import",
        lambda *_, **__: _async_return([]),
    )

    created_calls: list[dict] = []

    async def fake_create_staff(**kwargs):
        created_calls.append(kwargs)
        return {**kwargs, "id": 600}

    monkeypatch.setattr("app.repositories.staff.create_staff", fake_create_staff)
    monkeypatch.setattr(
        "app.repositories.staff.delete_m365_staff_not_in",
        lambda *_, **__: _async_return(0),
    )

    await staff_importer.import_m365_contacts_for_company(12)

    assert len(created_calls) == 1
    assert created_calls[0]["source"] == "m365"


@pytest.mark.anyio
async def test_import_syncro_new_staff_has_source_syncro(monkeypatch):
    """Newly created staff during Syncro sync must have source='syncro'."""
    monkeypatch.setattr(
        "app.repositories.companies.get_company_by_id",
        lambda *_, **__: _async_return({"id": 13, "syncro_company_id": "syncro-abc"}),
    )
    monkeypatch.setattr(
        "app.services.syncro.get_contacts",
        lambda *_, **__: _async_return(
            [{"id": 77, "first_name": "Eve", "last_name": "Syncro", "email": "eve@example.com"}]
        ),
    )
    monkeypatch.setattr(
        "app.repositories.staff.list_all_staff_for_import",
        lambda *_, **__: _async_return([]),
    )

    created_calls: list[dict] = []

    async def fake_create_staff(**kwargs):
        created_calls.append(kwargs)
        return {**kwargs, "id": 700}

    monkeypatch.setattr("app.repositories.staff.create_staff", fake_create_staff)

    await staff_importer.import_contacts_for_company(13)

    assert len(created_calls) == 1
    assert created_calls[0]["source"] == "syncro"


@pytest.mark.anyio
async def test_import_m365_disabled_account_marks_ex_staff(monkeypatch):
    """M365 users with accountEnabled=False must be marked disabled and is_ex_staff=True."""
    monkeypatch.setattr(
        "app.repositories.companies.get_company_by_id",
        lambda *_, **__: _async_return({"id": 20, "syncro_company_id": None}),
    )
    monkeypatch.setattr(
        "app.services.m365.get_credentials",
        lambda *_, **__: _async_return({"client_id": "abc", "tenant_id": "xyz"}),
    )
    monkeypatch.setattr(
        "app.services.m365.get_all_users",
        lambda *_, **__: _async_return(
            [
                {
                    "givenName": "Frank",
                    "surname": "Former",
                    "mail": "frank@example.com",
                    "accountEnabled": False,
                }
            ]
        ),
    )
    monkeypatch.setattr(
        "app.repositories.staff.list_all_staff_for_import",
        lambda *_, **__: _async_return([]),
    )
    created_calls: list[dict] = []

    async def fake_create_staff(**kwargs):
        created_calls.append(kwargs)
        return {**kwargs, "id": 800}

    monkeypatch.setattr("app.repositories.staff.create_staff", fake_create_staff)
    monkeypatch.setattr(
        "app.repositories.staff.delete_m365_staff_not_in",
        lambda *_, **__: _async_return(0),
    )

    summary = await staff_importer.import_m365_contacts_for_company(20)

    assert summary.created == 1
    assert len(created_calls) == 1
    assert created_calls[0]["enabled"] is False
    assert created_calls[0]["is_ex_staff"] is True
    assert created_calls[0]["account_action"] == "Offboarded"


@pytest.mark.anyio
async def test_import_m365_enabled_account_not_ex_staff(monkeypatch):
    """M365 users with accountEnabled=True must be enabled and not ex-staff."""
    monkeypatch.setattr(
        "app.repositories.companies.get_company_by_id",
        lambda *_, **__: _async_return({"id": 21, "syncro_company_id": None}),
    )
    monkeypatch.setattr(
        "app.services.m365.get_credentials",
        lambda *_, **__: _async_return({"client_id": "abc", "tenant_id": "xyz"}),
    )
    monkeypatch.setattr(
        "app.services.m365.get_all_users",
        lambda *_, **__: _async_return(
            [
                {
                    "givenName": "Grace",
                    "surname": "Active",
                    "mail": "grace@example.com",
                    "accountEnabled": True,
                }
            ]
        ),
    )
    monkeypatch.setattr(
        "app.repositories.staff.list_all_staff_for_import",
        lambda *_, **__: _async_return([]),
    )
    created_calls: list[dict] = []

    async def fake_create_staff(**kwargs):
        created_calls.append(kwargs)
        return {**kwargs, "id": 900}

    monkeypatch.setattr("app.repositories.staff.create_staff", fake_create_staff)
    monkeypatch.setattr(
        "app.repositories.staff.delete_m365_staff_not_in",
        lambda *_, **__: _async_return(0),
    )

    summary = await staff_importer.import_m365_contacts_for_company(21)

    assert summary.created == 1
    assert len(created_calls) == 1
    assert created_calls[0]["enabled"] is True
    assert created_calls[0]["is_ex_staff"] is False
    assert created_calls[0]["account_action"] == "Onboarded"


@pytest.mark.anyio
async def test_import_m365_defaults_missing_account_action_for_existing_staff(monkeypatch):
    """Existing M365 staff with no account_action default based on account status."""
    monkeypatch.setattr(
        "app.repositories.companies.get_company_by_id",
        lambda *_, **__: _async_return({"id": 24, "syncro_company_id": None}),
    )
    monkeypatch.setattr(
        "app.services.m365.get_credentials",
        lambda *_, **__: _async_return({"client_id": "abc", "tenant_id": "xyz"}),
    )
    monkeypatch.setattr(
        "app.services.m365.get_all_users",
        lambda *_, **__: _async_return(
            [{"givenName": "Jane", "surname": "Disabled", "mail": "jane@example.com", "accountEnabled": False}]
        ),
    )
    existing = [
        {
            "id": 77,
            "first_name": "Jane",
            "last_name": "Disabled",
            "email": "jane@example.com",
            "account_action": None,
        }
    ]
    monkeypatch.setattr("app.repositories.staff.list_all_staff_for_import", lambda *_, **__: _async_return(existing))
    updated_calls: list[dict] = []

    async def fake_update_staff(staff_id, **kwargs):
        updated_calls.append({"id": staff_id, **kwargs})
        return {"id": staff_id, **kwargs}

    monkeypatch.setattr("app.repositories.staff.update_staff", fake_update_staff)
    monkeypatch.setattr(
        "app.repositories.staff.delete_m365_staff_not_in",
        lambda *_, **__: _async_return(0),
    )

    summary = await staff_importer.import_m365_contacts_for_company(24)

    assert summary.updated == 1
    assert updated_calls[0]["account_action"] == "Offboarded"


@pytest.mark.anyio
async def test_import_m365_updates_existing_to_ex_staff_when_disabled(monkeypatch):
    """When an existing staff member's M365 account is disabled, they become ex-staff."""
    monkeypatch.setattr(
        "app.repositories.companies.get_company_by_id",
        lambda *_, **__: _async_return({"id": 22, "syncro_company_id": None}),
    )
    monkeypatch.setattr(
        "app.services.m365.get_credentials",
        lambda *_, **__: _async_return({"client_id": "abc", "tenant_id": "xyz"}),
    )
    monkeypatch.setattr(
        "app.services.m365.get_all_users",
        lambda *_, **__: _async_return(
            [
                {
                    "givenName": "Henry",
                    "surname": "Left",
                    "mail": "henry@example.com",
                    "accountEnabled": False,
                }
            ]
        ),
    )
    existing = [
        {
            "id": 55,
            "first_name": "Henry",
            "last_name": "Left",
            "email": "henry@example.com",
            "enabled": True,
            "is_ex_staff": False,
        }
    ]
    monkeypatch.setattr(
        "app.repositories.staff.list_all_staff_for_import",
        lambda *_, **__: _async_return(existing),
    )
    updated_calls: list[dict] = []

    async def fake_update_staff(staff_id, **kwargs):
        updated_calls.append({"id": staff_id, **kwargs})
        return {"id": staff_id, **kwargs}

    monkeypatch.setattr("app.repositories.staff.update_staff", fake_update_staff)
    monkeypatch.setattr(
        "app.repositories.staff.delete_m365_staff_not_in",
        lambda *_, **__: _async_return(0),
    )

    summary = await staff_importer.import_m365_contacts_for_company(22)

    assert summary.updated == 1
    assert updated_calls[0]["id"] == 55
    assert updated_calls[0]["enabled"] is False
    assert updated_calls[0]["is_ex_staff"] is True


@pytest.mark.anyio
async def test_import_m365_clears_ex_staff_when_account_re_enabled(monkeypatch):
    """When a previously disabled M365 account is re-enabled, ex-staff flag is cleared."""
    monkeypatch.setattr(
        "app.repositories.companies.get_company_by_id",
        lambda *_, **__: _async_return({"id": 23, "syncro_company_id": None}),
    )
    monkeypatch.setattr(
        "app.services.m365.get_credentials",
        lambda *_, **__: _async_return({"client_id": "abc", "tenant_id": "xyz"}),
    )
    monkeypatch.setattr(
        "app.services.m365.get_all_users",
        lambda *_, **__: _async_return(
            [
                {
                    "givenName": "Irene",
                    "surname": "Returned",
                    "mail": "irene@example.com",
                    "accountEnabled": True,
                }
            ]
        ),
    )
    existing = [
        {
            "id": 66,
            "first_name": "Irene",
            "last_name": "Returned",
            "email": "irene@example.com",
            "enabled": False,
            "is_ex_staff": True,
        }
    ]
    monkeypatch.setattr(
        "app.repositories.staff.list_all_staff_for_import",
        lambda *_, **__: _async_return(existing),
    )
    updated_calls: list[dict] = []

    async def fake_update_staff(staff_id, **kwargs):
        updated_calls.append({"id": staff_id, **kwargs})
        return {"id": staff_id, **kwargs}

    monkeypatch.setattr("app.repositories.staff.update_staff", fake_update_staff)
    monkeypatch.setattr(
        "app.repositories.staff.delete_m365_staff_not_in",
        lambda *_, **__: _async_return(0),
    )

    summary = await staff_importer.import_m365_contacts_for_company(23)

    assert summary.updated == 1
    assert updated_calls[0]["id"] == 66
    assert updated_calls[0]["enabled"] is True
    assert updated_calls[0]["is_ex_staff"] is False


@pytest.mark.anyio
async def test_import_m365_disabled_account_kept_in_seen_emails(monkeypatch):
    """Disabled M365 accounts are kept in seen_emails so they are NOT deleted."""
    monkeypatch.setattr(
        "app.repositories.companies.get_company_by_id",
        lambda *_, **__: _async_return({"id": 24, "syncro_company_id": None}),
    )
    monkeypatch.setattr(
        "app.services.m365.get_credentials",
        lambda *_, **__: _async_return({"client_id": "abc", "tenant_id": "xyz"}),
    )
    monkeypatch.setattr(
        "app.services.m365.get_all_users",
        lambda *_, **__: _async_return(
            [
                {
                    "givenName": "Jack",
                    "surname": "Disabled",
                    "mail": "jack@example.com",
                    "accountEnabled": False,
                }
            ]
        ),
    )
    existing = [
        {
            "id": 77,
            "first_name": "Jack",
            "last_name": "Disabled",
            "email": "jack@example.com",
            "enabled": True,
            "is_ex_staff": False,
            "source": "m365",
        }
    ]
    monkeypatch.setattr(
        "app.repositories.staff.list_all_staff_for_import",
        lambda *_, **__: _async_return(existing),
    )

    async def fake_update_staff(staff_id, **kwargs):
        return {"id": staff_id, **kwargs}

    monkeypatch.setattr("app.repositories.staff.update_staff", fake_update_staff)

    seen_emails_captured: list[set] = []

    async def fake_delete_m365_staff_not_in(company_id, keep_emails):
        seen_emails_captured.append(set(keep_emails))
        return 0

    monkeypatch.setattr(
        "app.repositories.staff.delete_m365_staff_not_in",
        fake_delete_m365_staff_not_in,
    )

    await staff_importer.import_m365_contacts_for_company(24)

    assert len(seen_emails_captured) == 1
    assert "jack@example.com" in seen_emails_captured[0]



@pytest.mark.anyio
async def test_import_m365_no_duplicates_when_staff_exceeds_list_staff_page_size(monkeypatch):
    """When a company has more than 200 staff (the default list_staff page limit) every
    existing staff member must still be recognised and updated rather than re-created."""
    monkeypatch.setattr(
        "app.services.m365.get_credentials",
        lambda *_, **__: _async_return({"client_id": "abc", "tenant_id": "xyz"}),
    )

    # Build 250 M365 users — deliberately more than the list_staff default page of 200.
    m365_users = [
        {
            "givenName": f"User{i}",
            "surname": "Test",
            "mail": f"user{i}@example.com",
            "accountEnabled": True,
        }
        for i in range(250)
    ]
    monkeypatch.setattr(
        "app.services.m365.get_all_users",
        lambda *_, **__: _async_return(m365_users),
    )
    monkeypatch.setattr(
        "app.services.m365.parse_graph_datetime",
        lambda *_: None,
    )

    # Simulate all 250 staff already existing in the database.
    existing = [
        {"id": i + 1, "first_name": f"User{i}", "last_name": "Test", "email": f"user{i}@example.com"}
        for i in range(250)
    ]
    monkeypatch.setattr(
        "app.repositories.staff.list_all_staff_for_import",
        lambda *_, **__: _async_return(existing),
    )

    updated_ids: list[int] = []

    async def fake_update_staff(staff_id, **kwargs):
        updated_ids.append(staff_id)
        return {"id": staff_id, **kwargs}

    monkeypatch.setattr("app.repositories.staff.update_staff", fake_update_staff)

    created_calls: list[dict] = []

    async def fake_create_staff(**kwargs):
        created_calls.append(kwargs)
        return {**kwargs, "id": 9999}

    monkeypatch.setattr("app.repositories.staff.create_staff", fake_create_staff)
    monkeypatch.setattr(
        "app.repositories.staff.delete_m365_staff_not_in",
        lambda *_, **__: _async_return(0),
    )

    summary = await staff_importer.import_m365_contacts_for_company(99)

    assert summary.created == 0, "no new staff should be created when all already exist"
    assert summary.updated == 250
    assert len(created_calls) == 0


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def _async_return(value):
    return value


def test_find_existing_staff_matches_pending_request_by_name_when_email_new():
    existing = [
        {"id": 1, "first_name": "Chandra", "last_name": "Perera", "email": ""},
    ]
    result = staff_importer._find_existing_staff(  # type: ignore[attr-defined]
        existing,
        first_name="Chandra",
        last_name="Perera",
        email="chandra.perera@example.com",
    )
    assert result == existing[0]


def test_find_existing_staff_ignores_ambiguous_pending_requests():
    existing = [
        {"id": 1, "first_name": "Chandra", "last_name": "Perera", "email": None},
        {"id": 2, "first_name": "Chandra", "last_name": "Perera", "email": ""},
    ]
    result = staff_importer._find_existing_staff(  # type: ignore[attr-defined]
        existing,
        first_name="Chandra",
        last_name="Perera",
        email="chandra.perera@example.com",
    )
    assert result is None


def _patch_m365_import(monkeypatch, *, users, existing):
    monkeypatch.setattr(
        "app.repositories.companies.get_company_by_id",
        lambda *_, **__: _async_return({"id": 20, "syncro_company_id": None}),
    )
    monkeypatch.setattr(
        "app.services.m365.get_credentials",
        lambda *_, **__: _async_return({"client_id": "abc", "tenant_id": "xyz"}),
    )
    monkeypatch.setattr(
        "app.services.m365.get_all_users", lambda *_, **__: _async_return(users)
    )
    monkeypatch.setattr(
        "app.repositories.staff.list_all_staff_for_import",
        lambda *_, **__: _async_return(existing),
    )
    calls: dict[str, list] = {"created": [], "updated": [], "deleted": []}

    async def fake_create_staff(**kwargs):
        calls["created"].append(kwargs)
        return {**kwargs, "id": 900}

    async def fake_update_staff(staff_id, **kwargs):
        calls["updated"].append({"id": staff_id, **kwargs})
        return {**kwargs, "id": staff_id}

    async def fake_delete_staff(staff_id):
        calls["deleted"].append(staff_id)

    monkeypatch.setattr("app.repositories.staff.create_staff", fake_create_staff)
    monkeypatch.setattr("app.repositories.staff.update_staff", fake_update_staff)
    monkeypatch.setattr("app.repositories.staff.delete_staff", fake_delete_staff)
    monkeypatch.setattr(
        "app.repositories.staff.delete_m365_staff_not_in",
        lambda *_, **__: _async_return(0),
    )
    return calls


@pytest.mark.anyio
async def test_import_m365_merges_new_account_into_staff_request(monkeypatch):
    """A new M365 account fills in the email on the pending staff request."""
    request = {
        "id": 7,
        "first_name": "Chandra",
        "last_name": "Perera",
        "email": "",
        "source": "manual",
        "department": "Finance",
        "account_action": "Onboard Requested",
    }
    calls = _patch_m365_import(
        monkeypatch,
        users=[
            {
                "givenName": "Chandra",
                "surname": "Perera",
                "mail": "Chandra.Perera@example.com",
            }
        ],
        existing=[request],
    )

    summary = await staff_importer.import_m365_contacts_for_company(20)

    assert summary.created == 0
    assert summary.updated == 1
    assert calls["created"] == []
    assert calls["updated"][0]["id"] == 7
    assert calls["updated"][0]["email"] == "Chandra.Perera@example.com"
    assert calls["updated"][0]["department"] == "Finance"
    assert calls["updated"][0]["account_action"] == "Onboard Requested"


@pytest.mark.anyio
async def test_import_m365_folds_existing_duplicate_into_staff_request(monkeypatch):
    """A duplicate created by an earlier sync is removed and the request kept."""
    request = {"id": 7, "first_name": "Chandra", "last_name": "Perera", "email": None, "source": "manual"}
    duplicate = {
        "id": 8,
        "first_name": "Chandra",
        "last_name": "Perera",
        "email": "chandra.perera@example.com",
        "source": "m365",
    }
    calls = _patch_m365_import(
        monkeypatch,
        users=[{"givenName": "Chandra", "surname": "Perera", "mail": "chandra.perera@example.com"}],
        existing=[request, duplicate],
    )

    summary = await staff_importer.import_m365_contacts_for_company(20)

    assert calls["deleted"] == [8]
    assert calls["created"] == []
    assert [c["id"] for c in calls["updated"]] == [7]
    assert calls["updated"][0]["email"] == "chandra.perera@example.com"
    assert summary.updated == 1


@pytest.mark.anyio
async def test_import_m365_keeps_older_m365_record_with_same_name(monkeypatch):
    """An older M365 record with the same name is a different person."""
    older = {"id": 3, "first_name": "Sam", "last_name": "Lee", "email": "sam@example.com", "source": "m365"}
    request = {"id": 9, "first_name": "Sam", "last_name": "Lee", "email": "", "source": "manual"}
    calls = _patch_m365_import(
        monkeypatch,
        users=[{"givenName": "Sam", "surname": "Lee", "mail": "sam@example.com"}],
        existing=[older, request],
    )

    await staff_importer.import_m365_contacts_for_company(20)

    assert calls["deleted"] == []
    assert [c["id"] for c in calls["updated"]] == [3]


@pytest.mark.anyio
async def test_import_m365_sets_manager_name_from_m365(monkeypatch):
    """The manager recorded in M365 is copied onto existing and new staff."""
    manager = {
        "id": "m-1",
        "displayName": "Alice Boss (CEO)",
        "givenName": "Alice",
        "surname": "Boss",
        "mail": "alice@example.com",
    }
    users = [
        {"givenName": "Dave", "surname": "Brown", "mail": "dave@example.com", "manager": manager},
        {"givenName": "Erin", "surname": "Green", "mail": "erin@example.com", "manager": manager},
    ]
    existing = [
        {
            "id": 99,
            "first_name": "Dave",
            "last_name": "Brown",
            "email": "dave@example.com",
            "manager_name": "Old Manager",
        }
    ]
    calls = _patch_m365_import(monkeypatch, users=users, existing=existing)
    updated_calls, created_calls = calls["updated"], calls["created"]

    await staff_importer.import_contacts_for_company(20)

    assert updated_calls[0]["manager_name"] == "Alice Boss"
    assert created_calls[0]["manager_name"] == "Alice Boss"


@pytest.mark.anyio
async def test_import_m365_manager_falls_back_to_display_name(monkeypatch):
    users = [
        {
            "givenName": "Dave",
            "surname": "Brown",
            "mail": "dave@example.com",
            "manager": {"id": "m-1", "displayName": "Alice Boss"},
        }
    ]
    created_calls = _patch_m365_import(monkeypatch, users=users, existing=[])["created"]

    await staff_importer.import_contacts_for_company(20)

    assert created_calls[0]["manager_name"] == "Alice Boss"


@pytest.mark.anyio
async def test_import_m365_clears_manager_when_m365_has_none(monkeypatch):
    """M365 is the source of truth: a manager removed there is cleared here."""
    users = [{"givenName": "Dave", "surname": "Brown", "mail": "dave@example.com"}]
    existing = [
        {
            "id": 99,
            "first_name": "Dave",
            "last_name": "Brown",
            "email": "dave@example.com",
            "manager_name": "Typed In Portal",
        }
    ]
    updated_calls = _patch_m365_import(monkeypatch, users=users, existing=existing)["updated"]

    await staff_importer.import_contacts_for_company(20)

    assert updated_calls[0]["manager_name"] is None
