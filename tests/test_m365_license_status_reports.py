"""Migration 646: M365 license SKU reports for dashboard Status text tiles."""

from pathlib import Path
import re
import sqlite3

from app.services.dashboard_layouts import status_outcome
from app.services.reporting import substitute_query_context, validate_select_query

ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "migrations" / "646_m365_license_status_reports.sql"

SINGLE = "m365-license-sku-spb-active"
MULTIPLE = "m365-license-sku-spb-or-entra-p1-active"
STAFF_GAP = "m365-license-staff-without-spb-or-entra-p1"


def _seeded_database() -> tuple[sqlite3.Connection, dict[str, dict]]:
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.executescript(
        """
        CREATE TABLE reporting_queries (
          id INTEGER PRIMARY KEY, slug TEXT UNIQUE, name TEXT, description TEXT, category TEXT,
          sql_query TEXT, is_system INTEGER
        );
        CREATE TABLE companies (id INTEGER PRIMARY KEY, name TEXT);
        CREATE TABLE licenses (
          id INTEGER PRIMARY KEY, company_id INTEGER, name TEXT, platform TEXT,
          count INTEGER, expiry_date TEXT
        );
        CREATE TABLE staff (
          id INTEGER PRIMARY KEY, company_id INTEGER, first_name TEXT, last_name TEXT,
          email TEXT, enabled INTEGER
        );
        CREATE TABLE staff_licenses (staff_id INTEGER, license_id INTEGER);
        CREATE TABLE group_licenses (group_id INTEGER, license_id INTEGER);
        CREATE TABLE office_group_members (group_id INTEGER, staff_id INTEGER);
        -- 1: SPB only. 2: Entra ID P1 only. 3: expired SPB and zero-seat P1.
        -- 4: unrelated SKU. 5: no licenses.
        INSERT INTO companies VALUES (1, 'Acme'), (2, 'Beta'), (3, 'Gamma'), (4, 'Delta'), (5, 'Echo');
        INSERT INTO licenses VALUES
          (10, 1, 'Business Premium', 'SPB', 5, NULL),
          (20, 2, 'Entra ID P1', ' aad_premium ', 3, '2999-01-01'),
          (30, 3, 'Business Premium', 'SPB', 4, '2000-01-01'),
          (31, 3, 'Entra ID P1', 'AAD_PREMIUM', 0, NULL),
          (40, 4, 'Business Standard', 'O365_BUSINESS_PREMIUM', 2, NULL);
        INSERT INTO staff VALUES
          (100, 1, 'Ada', 'Direct', 'ada@acme.test', 1),
          (101, 1, 'Ben', 'Group', 'ben@acme.test', 1),
          (102, 1, 'Cy', 'Nolicence', 'cy@acme.test', 1),
          (103, 1, 'Dee', 'Disabled', 'dee@acme.test', 0),
          (104, 1, 'Pkg', 'Account', 'package_x@acme.test', 1),
          (200, 2, 'Eve', 'Other', 'eve@beta.test', 1);
        INSERT INTO staff_licenses VALUES (100, 10);
        INSERT INTO group_licenses VALUES (7, 10);
        INSERT INTO office_group_members VALUES (7, 101);
        """
    )
    body = re.sub(r"^--.*$", "", MIGRATION.read_text(), flags=re.M)
    connection.executescript(body.replace("INSERT IGNORE", "INSERT OR IGNORE"))
    queries = {
        row["slug"]: dict(row) for row in connection.execute("SELECT * FROM reporting_queries")
    }
    return connection, queries


def _run(slug: str, company_id: int | None) -> tuple[list[dict], list[str]]:
    connection, queries = _seeded_database()
    sql = substitute_query_context(queries[slug]["sql_query"], company_id=company_id)
    cursor = connection.execute(sql)
    columns = [item[0] for item in cursor.description]
    return [dict(row) for row in cursor], columns


def _tile(slug: str, company_id: int | None, rule: str = "value") -> str:
    rows, columns = _run(slug, company_id)
    return status_outcome({"status_rule": rule}, rows, columns)


def test_migration_header_and_catalogue_entries():
    assert MIGRATION.read_text().startswith("-- phase: data\n")
    _, queries = _seeded_database()
    assert set(queries) == {SINGLE, MULTIPLE, STAFF_GAP}
    for query in queries.values():
        assert query["category"] == "Licenses and Subscriptions"
        assert query["is_system"] == 1
        assert "{{current.company}}" in query["sql_query"]
        validate_select_query(substitute_query_context(query["sql_query"], company_id=1))


def test_single_sku_report():
    assert _run(SINGLE, 1)[0] == [{"active": 1, "seats": 5}]
    assert _tile(SINGLE, 1) == "positive"
    # Entra ID P1 alone, expired or zero-seat SPB, other SKUs and no licenses.
    for company_id in (2, 3, 4, 5):
        assert _tile(SINGLE, company_id) == "negative"
    assert _run(SINGLE, 3)[0] == [{"active": 0, "seats": 0}]
    # Without a company context nothing is returned, so the tile is negative.
    assert _run(SINGLE, None)[0] == []
    assert _tile(SINGLE, None) == "negative"


def test_multiple_sku_report_accepts_any_listed_sku():
    assert _run(MULTIPLE, 1)[0] == [{"active": 1, "seats": 5, "matched_skus": "SPB"}]
    assert _run(MULTIPLE, 2)[0] == [{"active": 1, "seats": 3, "matched_skus": "AAD_PREMIUM"}]
    assert _tile(MULTIPLE, 1) == "positive"
    assert _tile(MULTIPLE, 2) == "positive"
    for company_id in (3, 4, 5, None):
        assert _tile(MULTIPLE, company_id) == "negative"


def test_staff_without_required_sku_flags_gaps():
    rows, _ = _run(STAFF_GAP, 1)
    # Direct and group assignments count; disabled and package_ accounts are skipped.
    assert [row["email"] for row in rows] == ["cy@acme.test"]
    assert _tile(STAFF_GAP, 1, "rows") == "positive"
    assert _tile(STAFF_GAP, 5, "rows") == "negative"
