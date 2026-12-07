"""Regression tests for labelled company phone numbers."""

import sqlite3
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.core.database import db
from app.repositories import company_phone_numbers
from app.schemas.company_phone_numbers import CompanyPhoneNumberInput

MIGRATION = Path("migrations/625_company_phone_numbers.sql")


@pytest.mark.anyio
async def test_phone_number_lookup_is_scoped_to_company(monkeypatch):
    captured = {}

    async def fetch_one(sql, params):
        captured["sql"] = sql
        captured["params"] = params
        return None

    monkeypatch.setattr(db, "fetch_one", fetch_one)
    assert await company_phone_numbers.get_for_company(12, 34) is None
    assert "company_id = %s AND id = %s" in captured["sql"]
    assert captured["params"] == (12, 34)


@pytest.mark.anyio
async def test_update_and_delete_skip_numbers_of_other_companies(monkeypatch):
    executed = []

    async def fetch_one(sql, params):
        return None

    async def execute(sql, params):
        executed.append((sql, params))

    monkeypatch.setattr(db, "fetch_one", fetch_one)
    monkeypatch.setattr(db, "execute", execute)
    assert await company_phone_numbers.update(1, 99, label="Sales", phone="123") is None
    assert await company_phone_numbers.delete(1, 99) is False
    assert executed == []


@pytest.mark.anyio
async def test_update_binds_values_in_placeholder_order(monkeypatch):
    executed = []
    row = {"id": 5, "company_id": 1, "label": "Sales", "phone": "123"}

    async def fetch_one(sql, params):
        return row

    async def execute(sql, params):
        executed.append((sql, params))

    monkeypatch.setattr(db, "fetch_one", fetch_one)
    monkeypatch.setattr(db, "execute", execute)
    assert await company_phone_numbers.update(1, 5, label="Sales", phone="123") == row
    sql, params = executed[0]
    assert sql.count("%s") == len(params)
    assert params == ("Sales", "123", 1, 5)


def test_phone_number_input_trims_and_requires_values():
    value = CompanyPhoneNumberInput(label="  Warehouse ", phone=" 03 9000 0000 ")
    assert value.label == "Warehouse"
    assert value.phone == "03 9000 0000"
    with pytest.raises(ValidationError):
        CompanyPhoneNumberInput(label="   ", phone="123")
    with pytest.raises(ValidationError):
        CompanyPhoneNumberInput(label="Sales", phone="1" * 51)


def test_migration_has_phase_header_and_runs_on_sqlite():
    migration = MIGRATION.read_text(encoding="utf-8")
    assert migration.startswith("-- phase: expand")
    assert "CREATE TABLE IF NOT EXISTS company_phone_numbers" in migration
    adapted = db._adapt_sql_for_sqlite(migration)
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE companies (id INTEGER PRIMARY KEY)")
    for _ in range(2):
        for statement in db._split_sql_statements(adapted):
            connection.execute(statement)
    connection.execute(
        "INSERT INTO company_phone_numbers (company_id, label, phone) VALUES (1, 'Sales', '123')"
    )
    connection.execute(
        "INSERT INTO company_phone_numbers (company_id, label, phone) VALUES (1, 'Sales', '456')"
    )
    rows = connection.execute("SELECT label, phone FROM company_phone_numbers ORDER BY id").fetchall()
    assert rows == [("Sales", "123"), ("Sales", "456")]


def test_admin_and_api_routes_are_registered():
    import app.main  # noqa: F401  (resolves the handlers' late imports)
    from app.api.routes.companies import router as api_router
    from app.features.companies.admin_routes import router as admin_router

    paths = {
        (route.path, method)
        for router in (admin_router, api_router)
        for route in router.routes
        for method in getattr(route, "methods", ())
    }
    assert ("/admin/companies/{company_id}/phone-numbers", "POST") in paths
    assert ("/admin/companies/{company_id}/phone-numbers/{phone_id}", "POST") in paths
    assert ("/admin/companies/{company_id}/phone-numbers/{phone_id}/delete", "POST") in paths
    assert ("/api/companies/{company_id}/phone-numbers", "GET") in paths
    assert ("/api/companies/{company_id}/phone-numbers/{phone_id}", "PUT") in paths


TEMPLATE = Path("app/templates/admin/company_edit.html")


def _section(template: str, key: str) -> str:
    start = template.index(f'data-company-edit-section="{key}"')
    end = template.find('<section class="card card--panel ce-section"', start)
    return template[start:end if end != -1 else len(template)]


def test_phone_numbers_section_lists_and_edits_in_a_modal():
    template = TEMPLATE.read_text()
    section = _section(template, "phone-numbers")

    assert '("phone-numbers", "ce-phone-numbers", "Phone numbers"' in template
    assert '{% for number in company_phone_numbers %}' in section
    assert 'data-ce-modal-open="ce-phone-modal"' in section
    assert 'data-ce-phone-edit="/admin/companies/{{ company.id }}/phone-numbers/{{ number.id }}"' in section
    assert '/phone-numbers/{{ number.id }}/delete" method="post"' in section
    # Works without JavaScript too.
    assert '<noscript>' in section and 'action="/admin/companies/{{ company.id }}/phone-numbers"' in section
    assert 'id="ce-phone-modal" role="dialog"' in template
