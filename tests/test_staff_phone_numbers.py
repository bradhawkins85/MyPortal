"""Regression tests for labelled additional staff phone numbers."""

import sqlite3
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.core.database import db
from app.features.staff import handlers as staff_handlers
from app.repositories import staff_phone_numbers
from app.schemas.staff_phone_numbers import StaffPhoneNumberInput

MIGRATION = Path("migrations/628_staff_phone_numbers.sql")
TEMPLATE = Path("app/templates/staff/index.html")


@pytest.mark.anyio
async def test_phone_number_lookup_is_scoped_to_staff(monkeypatch):
    captured = {}

    async def fetch_one(sql, params):
        captured["sql"] = sql
        captured["params"] = params
        return None

    monkeypatch.setattr(db, "fetch_one", fetch_one)
    assert await staff_phone_numbers.get_for_staff(12, 34) is None
    assert "staff_id = %s AND id = %s" in captured["sql"]
    assert captured["params"] == (12, 34)


@pytest.mark.anyio
async def test_update_and_delete_skip_numbers_of_other_staff(monkeypatch):
    executed = []

    async def fetch_one(sql, params):
        return None

    async def execute(sql, params):
        executed.append((sql, params))

    monkeypatch.setattr(db, "fetch_one", fetch_one)
    monkeypatch.setattr(db, "execute", execute)
    assert await staff_phone_numbers.update(1, 99, label="Desk", phone="123") is None
    assert await staff_phone_numbers.delete(1, 99) is False
    assert executed == []


@pytest.mark.anyio
async def test_list_for_staff_ids_binds_each_id_and_groups_rows(monkeypatch):
    captured = {}

    async def fetch_all(sql, params):
        captured["sql"] = sql
        captured["params"] = params
        return [
            {"id": 1, "staff_id": 3, "label": "Desk", "phone": "1"},
            {"id": 2, "staff_id": 5, "label": "Home", "phone": "2"},
            {"id": 3, "staff_id": 3, "label": "Home", "phone": "3"},
        ]

    monkeypatch.setattr(db, "fetch_all", fetch_all)
    grouped = await staff_phone_numbers.list_for_staff_ids([5, 3, 3])
    assert captured["params"] == (3, 5)
    assert captured["sql"].count("%s") == 2
    assert [row["id"] for row in grouped[3]] == [1, 3]
    assert [row["id"] for row in grouped[5]] == [2]
    assert await staff_phone_numbers.list_for_staff_ids([]) == {}


def test_normalise_entries_drops_blank_numbers_and_defaults_label():
    assert staff_phone_numbers.normalise_entries(None) is None
    assert staff_phone_numbers.normalise_entries("0400") is None
    assert staff_phone_numbers.normalise_entries([]) == []
    assert staff_phone_numbers.normalise_entries(
        [
            {"label": " Desk ", "phone": " 03 9000 0000 "},
            {"label": "Empty", "phone": "  "},
            {"label": "", "phone": "123"},
            "junk",
        ]
    ) == [{"label": "Desk", "phone": "03 9000 0000"}, {"label": "Other", "phone": "123"}]


@pytest.mark.anyio
async def test_replace_keeps_matching_rows_and_binds_values(monkeypatch):
    executed = []
    rows = [
        {"id": 1, "staff_id": 7, "label": "Desk", "phone": "111"},
        {"id": 2, "staff_id": 7, "label": "Home", "phone": "222"},
    ]

    async def fetch_all(sql, params):
        return rows

    async def execute(sql, params):
        executed.append((sql, params))

    monkeypatch.setattr(db, "fetch_all", fetch_all)
    monkeypatch.setattr(db, "execute", execute)
    await staff_phone_numbers.replace_for_staff(
        7, [{"label": "Desk", "phone": "111"}, {"label": "Direct line", "phone": "333"}]
    )
    assert len(executed) == 2
    delete_sql, delete_params = executed[0]
    assert delete_sql.startswith("DELETE") and delete_params == (7, 2)
    insert_sql, insert_params = executed[1]
    assert insert_sql.startswith("INSERT") and insert_params == (7, "Direct line", "333")
    for sql, params in executed:
        assert sql.count("%s") == len(params)


def test_phone_number_input_trims_and_requires_values():
    value = StaffPhoneNumberInput(label="  Desk ", phone=" 03 9000 0000 ")
    assert value.label == "Desk"
    assert value.phone == "03 9000 0000"
    with pytest.raises(ValidationError):
        StaffPhoneNumberInput(label="   ", phone="123")
    with pytest.raises(ValidationError):
        StaffPhoneNumberInput(label="Desk", phone="1" * 51)


def test_change_request_lists_phone_number_changes():
    existing = {"id": 1, "phone_numbers": [{"label": "Desk", "phone": "111"}]}
    unchanged = staff_handlers._staff_edit_request_changes(
        existing, {"phoneNumbers": [{"label": "Desk", "phone": "111"}]}
    )
    assert unchanged == []
    changes = staff_handlers._staff_edit_request_changes(
        existing, {"phoneNumbers": [{"label": "Desk", "phone": "111"}, {"label": "Home", "phone": "222"}]}
    )
    assert changes == [
        {
            "section": "Identity",
            "label": "Additional phone numbers",
            "current": "Desk: 111",
            "requested": "Desk: 111; Home: 222",
        }
    ]
    assert staff_handlers._staff_edit_request_changes(existing, {}) == []


def test_migration_has_phase_header_and_runs_on_sqlite():
    migration = MIGRATION.read_text(encoding="utf-8")
    assert migration.startswith("-- phase: expand")
    assert "CREATE TABLE IF NOT EXISTS staff_phone_numbers" in migration
    adapted = db._adapt_sql_for_sqlite(migration)
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE staff (id INTEGER PRIMARY KEY)")
    for _ in range(2):
        for statement in db._split_sql_statements(adapted):
            connection.execute(statement)
    connection.execute("INSERT INTO staff_phone_numbers (staff_id, label, phone) VALUES (1, 'Desk', '123')")
    rows = connection.execute("SELECT label, phone FROM staff_phone_numbers").fetchall()
    assert rows == [("Desk", "123")]


def test_api_routes_are_registered():
    import app.main  # noqa: F401
    from app.api.routes.staff import router

    paths = {
        (route.path, method)
        for route in router.routes
        for method in getattr(route, "methods", ())
    }
    assert ("/api/staff/{staff_id}/phone-numbers", "GET") in paths
    assert ("/api/staff/{staff_id}/phone-numbers", "POST") in paths
    assert ("/api/staff/{staff_id}/phone-numbers/{phone_id}", "PUT") in paths
    assert ("/api/staff/{staff_id}/phone-numbers/{phone_id}", "DELETE") in paths


def test_staff_editor_has_phone_number_builder():
    template = TEMPLATE.read_text()
    assert "data-stf-phones-list" in template
    assert "data-stf-phones-add" in template
    assert "template data-stf-phone-template" in template
    script = Path("app/static/js/staff.js").read_text()
    assert "payload.phoneNumbers = phoneNumbers" in script
    assert "renderPhoneRows(member.phone_numbers)" in script


@pytest.mark.anyio
async def test_super_admin_edit_replaces_phone_numbers(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    class JsonRequest(SimpleNamespace):
        async def json(self):
            return self.payload

    existing = {"id": 55, "company_id": 9, "first_name": "Alex", "last_name": "Smith", "email": "a@example.com"}

    async def fake_load_context(request, **kwargs):
        return ({"id": 1, "is_super_admin": True}, {}, {"id": 9}, 3, 9, None)

    monkeypatch.setattr(staff_handlers, "_load_staff_context", fake_load_context)
    monkeypatch.setattr(staff_handlers.staff_repo, "get_staff_by_id", AsyncMock(return_value=dict(existing)))
    monkeypatch.setattr(staff_handlers.staff_repo, "update_staff", AsyncMock(return_value=dict(existing)))
    monkeypatch.setattr(staff_handlers.staff_phone_numbers_repo, "list_for_staff", AsyncMock(return_value=[]))
    replace_mock = AsyncMock(return_value=[{"id": 4, "staff_id": 55, "label": "Desk", "phone": "123"}])
    monkeypatch.setattr(staff_handlers.staff_phone_numbers_repo, "replace_for_staff", replace_mock)
    monkeypatch.setattr(
        staff_handlers.staff_onboarding_workflow_service,
        "get_staff_workflow_status",
        AsyncMock(return_value=None),
    )

    response = await staff_handlers.update_staff_member(
        55, JsonRequest(payload={"phoneNumbers": [{"label": "Desk", "phone": "123"}, {"label": "x", "phone": ""}]})
    )

    assert response.status_code == 200
    replace_mock.assert_awaited_once_with(55, [{"label": "Desk", "phone": "123"}])
