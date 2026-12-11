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
async def test_list_for_company_uses_fixed_sql_and_groups_rows(monkeypatch):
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
    grouped = await staff_phone_numbers.list_for_company(9)
    assert captured["params"] == (9,)
    assert "s.company_id = %s" in captured["sql"]
    assert [row["id"] for row in grouped[3]] == [1, 3]
    assert [row["id"] for row in grouped[5]] == [2]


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
    ) == [
        {"label": "Desk", "phone": "03 9000 0000", "is_primary": False},
        {"label": "Other", "phone": "123", "is_primary": False},
    ]


def test_normalise_entries_keeps_only_the_first_primary_flag():
    entries = staff_phone_numbers.normalise_entries(
        [
            {"label": "Desk", "phone": "111", "isPrimary": True},
            {"label": "Home", "phone": "222", "is_primary": True},
        ]
    )
    assert [e["is_primary"] for e in entries] == [True, False]


def test_with_primary_flags_the_mobile_number_and_lists_it_first():
    rows = [
        {"id": 1, "label": "Desk", "phone": "03 9000 0000"},
        {"id": 2, "label": "Mobile", "phone": "0400 000 000"},
    ]
    numbers = staff_phone_numbers.with_primary(rows, "+61400000000")
    assert [(n["id"], n["is_primary"]) for n in numbers] == [(2, True), (1, False)]


def test_with_primary_lists_a_mobile_held_only_on_the_staff_record():
    numbers = staff_phone_numbers.with_primary([{"id": 1, "label": "Desk", "phone": "111"}], "0400 000 000")
    assert numbers[0] == {"id": None, "label": "Mobile", "phone": "0400 000 000", "is_primary": True}
    assert numbers[1]["is_primary"] is False
    assert staff_phone_numbers.with_primary([], None) == []


def test_resolve_primary_prefers_flag_then_mobile_then_first():
    flagged = [
        {"label": "Desk", "phone": "111", "is_primary": False},
        {"label": "Home", "phone": "222", "is_primary": True},
    ]
    assert staff_phone_numbers.primary_phone(staff_phone_numbers.resolve_primary(flagged, "999")) == "222"
    unflagged = [{"label": "Desk", "phone": "111", "is_primary": False}]
    by_mobile = staff_phone_numbers.resolve_primary(unflagged, "999")
    assert by_mobile[0] == {"label": "Mobile", "phone": "999", "is_primary": True}
    assert staff_phone_numbers.primary_phone(staff_phone_numbers.resolve_primary(unflagged)) == "111"
    assert staff_phone_numbers.resolve_primary([], "") == []


def test_same_number_ignores_formatting_and_country_code():
    assert staff_phone_numbers.same_number("0400 000 000", "+61 400-000-000")
    assert not staff_phone_numbers.same_number("0400 000 000", "0400 000 001")
    assert not staff_phone_numbers.same_number("", "")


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
    existing = {"id": 1, "phone_numbers": [{"label": "Desk", "phone": "111", "is_primary": True}]}
    unchanged = staff_handlers._staff_edit_request_changes(
        existing, {"phoneNumbers": [{"label": "Desk", "phone": "111"}]}
    )
    assert unchanged == []
    changes = staff_handlers._staff_edit_request_changes(
        existing,
        {"phoneNumbers": [{"label": "Desk", "phone": "111", "isPrimary": True}, {"label": "Home", "phone": "222"}]},
    )
    assert changes == [
        {
            "section": "Identity",
            "label": "Phone numbers",
            "current": "Desk: 111 (primary)",
            "requested": "Desk: 111 (primary); Home: 222",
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
    assert "isPrimary:" in script
    assert "data-stf-phone-primary" in template
    assert "<legend class=\"stf-section__title\">Phone numbers</legend>" in template
    assert 'id="edit-mobile"' not in template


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
    replace_mock.assert_awaited_once_with(55, [{"label": "Desk", "phone": "123", "is_primary": True}])
    assert staff_handlers.staff_repo.update_staff.await_args.kwargs["mobile_phone"] == "123"


@pytest.mark.anyio
async def test_super_admin_edit_sets_mobile_from_primary_and_clears_when_empty(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    class JsonRequest(SimpleNamespace):
        async def json(self):
            return self.payload

    existing = {"id": 55, "company_id": 9, "first_name": "A", "last_name": "B", "mobile_phone": "0400 000 000"}

    async def fake_load_context(request, **kwargs):
        return ({"id": 1, "is_super_admin": True}, {}, {"id": 9}, 3, 9, None)

    monkeypatch.setattr(staff_handlers, "_load_staff_context", fake_load_context)
    monkeypatch.setattr(staff_handlers.staff_repo, "get_staff_by_id", AsyncMock(return_value=dict(existing)))
    update_mock = AsyncMock(return_value=dict(existing))
    monkeypatch.setattr(staff_handlers.staff_repo, "update_staff", update_mock)
    monkeypatch.setattr(staff_handlers.staff_phone_numbers_repo, "list_for_staff", AsyncMock(return_value=[]))
    monkeypatch.setattr(staff_handlers.staff_phone_numbers_repo, "replace_for_staff", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        staff_handlers.staff_onboarding_workflow_service,
        "get_staff_workflow_status",
        AsyncMock(return_value=None),
    )

    await staff_handlers.update_staff_member(
        55,
        JsonRequest(payload={
            "mobilePhone": "03 9000 0000",
            "phoneNumbers": [
                {"label": "Mobile", "phone": "0400 000 000"},
                {"label": "Desk", "phone": "03 9000 0000", "isPrimary": True},
            ],
        }),
    )
    assert update_mock.await_args.kwargs["mobile_phone"] == "03 9000 0000"

    await staff_handlers.update_staff_member(55, JsonRequest(payload={"mobilePhone": "", "phoneNumbers": []}))
    assert update_mock.await_args.kwargs["mobile_phone"] is None


def test_mobile_migration_copies_mobiles_once_on_sqlite():
    # 641 failed on MySQL with "Illegal mix of collations": staff.mobile_phone
    # and staff_phone_numbers.phone differ, so 642 compares HEX() values.
    assert not Path("migrations/641_staff_mobile_into_phone_numbers.sql").exists()
    migration = Path("migrations/642_staff_mobile_into_phone_numbers_fix.sql").read_text(encoding="utf-8")
    assert migration.startswith("-- phase: backfill")
    assert "HEX(REPLACE(" in migration and "COLLATE" not in migration
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE staff (id INTEGER PRIMARY KEY, mobile_phone TEXT)")
    for statement in db._split_sql_statements(db._adapt_sql_for_sqlite(MIGRATION.read_text(encoding="utf-8"))):
        connection.execute(statement)
    connection.executemany(
        "INSERT INTO staff (id, mobile_phone) VALUES (?, ?)",
        [(1, "0400 000 000"), (2, None), (3, " "), (4, "0411-111-111")],
    )
    connection.execute("INSERT INTO staff_phone_numbers (staff_id, label, phone) VALUES (4, 'Work mobile', '0411111111')")
    adapted = db._adapt_sql_for_sqlite(migration)
    for _ in range(2):
        for statement in db._split_sql_statements(adapted):
            connection.execute(statement)
    rows = connection.execute("SELECT staff_id, label, phone FROM staff_phone_numbers ORDER BY staff_id, id").fetchall()
    assert rows == [(1, "Mobile", "0400 000 000"), (4, "Work mobile", "0411111111")]
