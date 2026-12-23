"""Lookups made for a whole page return what the one-at-a-time versions did."""

import sqlite3

import pytest
import pytest_asyncio

from app.core.database import db
from app.repositories import audit_logs, company_memberships, pending_staff_access, staff, tray, users
from app.repositories import staff_custom_fields as fields


@pytest_asyncio.fixture
async def data(monkeypatch):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE users (id INTEGER PRIMARY KEY, company_id INT, email TEXT, first_name TEXT, last_name TEXT);
        CREATE TABLE staff (id INTEGER PRIMARY KEY, company_id INT, first_name TEXT, last_name TEXT, email TEXT, enabled INT);
        CREATE TABLE pending_staff_access (id INTEGER PRIMARY KEY, staff_id INT, company_id INT, role_id INT);
        CREATE TABLE audit_logs (id INTEGER PRIMARY KEY, user_id INT, impersonator_user_id INT, action TEXT, entity_type TEXT, entity_id INT,
            previous_value TEXT, new_value TEXT, metadata TEXT, created_at TEXT);
        CREATE TABLE staff_custom_field_definitions (id INTEGER PRIMARY KEY, company_id INT, base_definition_id INT,
            name TEXT, display_name TEXT, help_text TEXT, field_type TEXT, field_group TEXT, display_order INT,
            is_active INT, condition_parent_name TEXT, condition_operator TEXT, condition_value TEXT,
            visible_to_job_titles TEXT, visible_to_requester_emails TEXT, m365_upn TEXT);
        CREATE TABLE staff_custom_field_options (id INTEGER PRIMARY KEY, field_definition_id INT, option_value TEXT,
            option_label TEXT, m365_upn TEXT, sort_order INT);
        CREATE TABLE staff_custom_field_values (staff_id INT, field_definition_id INT, value_text TEXT,
            value_date TEXT, value_boolean INT);
        CREATE TABLE tray_devices (id INTEGER PRIMARY KEY, status TEXT, agent_version TEXT, os TEXT);
        CREATE TABLE user_permissions (user_id INT, company_id INT, permission TEXT);
        CREATE TABLE effective_company_memberships (user_id INT, company_id INT, status TEXT);

        INSERT INTO users VALUES (1, 1, 'ANN@one.test', 'Ann', 'A'), (2, 2, 'bob@two.test', 'Bob', 'B');
        INSERT INTO staff VALUES (10, 1, 'Ann', 'A', 'ann@one.test', 1), (11, 1, 'Cat', 'C', '', 1),
            (12, 1, 'Dan', 'D', 'dan@one.test', 0), (20, 2, 'Bob', 'B', 'bob@two.test', 1);
        INSERT INTO pending_staff_access VALUES (1, 12, 1, 3), (2, 20, 2, 4);
        -- 1: everywhere. 2: company 1 renames and retypes it. 3: company 2 turns it off.
        -- 4: only company 1. 5: switched off everywhere.
        INSERT INTO staff_custom_field_definitions (id, company_id, base_definition_id, name, field_type, is_active) VALUES
            (1, NULL, NULL, 'shirt', 'text', 1), (2, NULL, NULL, 'start', 'text', 1),
            (3, NULL, NULL, 'parking', 'checkbox', 1), (4, 1, NULL, 'badge', 'text', 1),
            (5, NULL, NULL, 'old', 'text', 0),
            (102, 1, 2, 'begins', 'date', NULL), (103, 2, 3, NULL, NULL, 0);
        INSERT INTO staff_custom_field_options VALUES (1, 1, 'L', 'Large', NULL, 0);
        INSERT INTO staff_custom_field_values VALUES
            (10, 1, 'L', NULL, NULL), (10, 102, NULL, '2026-01-02', NULL), (10, 2, 'ignored', NULL, NULL),
            (10, 3, NULL, NULL, 1), (10, 4, 'B-7', NULL, NULL), (10, 5, 'gone', NULL, NULL),
            (20, 1, 'M', NULL, NULL), (20, 2, 'soon', NULL, NULL), (20, 3, NULL, NULL, 1), (20, 4, 'no', NULL, NULL);
        INSERT INTO tray_devices (status, agent_version, os) VALUES ('active', '1.0', 'windows'),
            ('active', '1.0', 'macos'), ('active', '2.0', 'windows'), ('revoked', '1.0', 'windows'), ('active', NULL, 'macos');
        INSERT INTO effective_company_memberships VALUES (1, 1, 'active'), (2, 2, 'active'), (3, 1, 'suspended');
        INSERT INTO user_permissions VALUES (1, 1, 'helpdesk.technician'), (2, 1, 'helpdesk.technician'),
            (2, 2, 'shop.access'), (3, 1, 'helpdesk.technician');
        """
    )
    for number in range(4):
        conn.execute(
            "INSERT INTO audit_logs (user_id, impersonator_user_id, action, entity_type, entity_id, metadata, created_at) VALUES (1, 2, ?, 'staff', 10, '{}', ?)",
            (f"change {number}", f"2026-01-0{number + 1} 00:00:00"),
        )
    conn.execute("INSERT INTO audit_logs (action, entity_type, entity_id, created_at) VALUES ('other', 'asset', 10, '2026-01-09')")
    conn.execute("INSERT INTO audit_logs (action, entity_type, entity_id, created_at) VALUES ('only', 'staff', 20, '2026-01-01')")

    queries = []

    async def fetch_all(sql, params=()):
        queries.append(sql)
        return [dict(row) for row in conn.execute(sql.replace("%s", "?"), params or ())]

    monkeypatch.setattr(db, "fetch_all", fetch_all)
    yield queries
    conn.close()


@pytest.mark.asyncio
async def test_custom_field_values_for_many_companies_match_each_company(data):
    together = await fields.get_staff_field_values_by_company({1: [10, 11], 2: [20]})
    assert len(data) == 2
    assert together == {
        **await fields.get_all_staff_field_values(1, [10, 11]),
        **await fields.get_all_staff_field_values(2, [20]),
    }
    assert together[10] == {"shirt": "L", "begins": "2026-01-02", "parking": True, "badge": "B-7"}
    assert together[20] == {"shirt": "M", "start": "soon"}
    assert (await fields.list_field_definitions(1))[0]["options"][0]["label"] == "Large"


@pytest.mark.asyncio
async def test_staff_and_pending_access_for_many_companies_match_each_company(data):
    people = await staff.list_staff_with_users_by_company([1, 2, 3])
    pending = await pending_staff_access.list_assignments_by_company([1, 2, 3])
    assert len(data) == 2
    for company_id in (1, 2, 3):
        assert people.get(company_id, []) == await staff.list_staff_with_users(company_id)
        assert pending.get(company_id, []) == await pending_staff_access.list_assignments_for_company(company_id)
    assert [(p["staff_id"], p["user_id"]) for p in people[1]] == [(10, 1), (12, None)]


@pytest.mark.asyncio
async def test_recent_history_keeps_the_newest_entries_for_each_record(data):
    history = await audit_logs.list_recent_by_entity("staff", [10, 20, 30], per_entity=3)
    assert len(data) == 1
    assert [entry["action"] for entry in history[10]] == ["change 3", "change 2", "change 1"]
    assert [entry["action"] for entry in history[20]] == ["only"]
    assert history[10][0]["impersonator_email"] is not None
    assert history[20][0]["impersonator_email"] is None
    assert history[10] == await audit_logs.list_audit_logs(entity_type="staff", entity_id=10, limit=3)
    assert 30 not in history


@pytest.mark.asyncio
async def test_users_tray_versions_and_personal_grants(data):
    assert set(await users.get_users_by_ids([1, 2, 2, 99])) == {1, 2}
    assert await tray.count_devices_by_version() == {
        ("1.0", "windows"): 1, ("1.0", "macos"): 1, ("1.0", "all"): 2,
        ("2.0", "windows"): 1, ("2.0", "all"): 1,
    }
    # User 2's grant is for a company they do not belong to; user 3 is suspended.
    assert await company_memberships.list_user_ids_with_direct_permission("helpdesk.technician") == {1}


@pytest.mark.asyncio
async def test_empty_requests_run_no_queries(data):
    assert await users.get_users_by_ids([]) == {}
    assert await audit_logs.list_recent_by_entity("staff", []) == {}
    assert await fields.get_staff_field_values_by_company({}) == {}
    assert await staff.list_staff_with_users_by_company([]) == {}
    assert await pending_staff_access.list_assignments_by_company([]) == {}
    assert data == []
