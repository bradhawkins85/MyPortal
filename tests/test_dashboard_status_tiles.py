"""Status text tiles, role-limited tiles and the company-variable reports."""

import asyncio
from pathlib import Path
import re
import sqlite3
from unittest.mock import AsyncMock

import pytest
from starlette.requests import Request

from app.api.routes import dashboard as dashboard_routes
from app.services import dashboard_layouts
from app.services.dashboard_layouts import status_outcome, validate_layout
from app.services.reporting import substitute_query_context, validate_select_query

ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "migrations" / "644_company_variable_dashboard_reports.sql"


# ---- Panel validation ------------------------------------------------------


def test_status_panel_is_validated_with_defaults():
    panel = validate_layout(
        {
            "panels": [
                {
                    "id": "huntress",
                    "type": "status",
                    "report": "company-variable-huntress-subscribed",
                    "status_rule": "nonsense",
                    "positive_colour": "red",
                    "negative_label": "   ",
                }
            ]
        }
    )["panels"][0]

    assert panel["report"] == "company-variable-huntress-subscribed"
    assert panel["status_rule"] == "value"
    assert panel["positive_label"] == "Active"
    assert panel["negative_label"] == "Not active"
    assert panel["positive_colour"] == "#14532d"
    assert panel["negative_colour"] == "#7f1d1d"
    assert panel["roles"] == []


def test_status_panel_keeps_custom_labels_colours_and_outcome_buttons():
    panel = validate_layout(
        {
            "panels": [
                {
                    "id": "tl",
                    "type": "status",
                    "report": "company-variable-threatlocker-enabled",
                    "status_rule": "equals",
                    "match_value": " True ",
                    "positive_label": "Subscribed",
                    "negative_label": "Not subscribed",
                    "positive_colour": "#00aa00",
                    "negative_colour": "#aa0000",
                    "negative_action_url": "/shop",
                    "negative_action_label": "Buy now",
                }
            ]
        }
    )["panels"][0]

    assert panel["status_rule"] == "equals"
    assert panel["match_value"] == "True"
    assert (panel["positive_label"], panel["negative_label"]) == (
        "Subscribed",
        "Not subscribed",
    )
    assert (panel["positive_colour"], panel["negative_colour"]) == (
        "#00aa00",
        "#aa0000",
    )
    assert panel["negative_action_url"] == "/shop"
    assert panel["positive_action_url"] == ""


def test_panel_roles_are_cleaned_for_every_panel_type():
    layout = validate_layout(
        {
            "panels": [
                {"id": "a", "type": "link", "url": "/x", "roles": [3, "4", 3, "x", -1]},
                {"id": "b", "type": "stat", "report": "r", "roles": "3"},
            ]
        }
    )
    assert layout["panels"][0]["roles"] == [3, 4]
    assert layout["panels"][1]["roles"] == []


# ---- Outcome rules ---------------------------------------------------------


@pytest.mark.parametrize(
    "value, expected",
    [
        (1, "positive"),
        ("acme-slug", "positive"),
        ("True", "positive"),
        (0, "negative"),
        ("0", "negative"),
        ("", "negative"),
        ("  ", "negative"),
        ("false", "negative"),
        ("No", "negative"),
        (None, "negative"),
        ("0.00", "negative"),
        (12.5, "positive"),
    ],
)
def test_value_rule(value, expected):
    assert status_outcome({"status_rule": "value"}, [{"v": value}], ["v"]) == expected


def test_value_rule_without_rows_is_negative():
    assert status_outcome({"status_rule": "value"}, [], ["v"]) == "negative"


def test_rows_rule():
    assert status_outcome({"status_rule": "rows"}, [{"v": 0}], ["v"]) == "positive"
    assert status_outcome({"status_rule": "rows"}, [], ["v"]) == "negative"


def test_equals_rule_is_case_insensitive():
    panel = {"status_rule": "equals", "match_value": "true"}
    assert status_outcome(panel, [{"v": " TRUE "}], ["v"]) == "positive"
    assert status_outcome(panel, [{"v": "yes"}], ["v"]) == "negative"
    assert status_outcome(panel, [], ["v"]) == "negative"


# ---- Resolution ------------------------------------------------------------


def _patch_report(monkeypatch, rows, columns):
    monkeypatch.setattr(
        dashboard_layouts.reporting_repo,
        "get_query_by_slug",
        AsyncMock(return_value={"id": 1, "sql_query": "SELECT 1"}),
    )
    run = AsyncMock(return_value={"rows": rows, "columns": columns})
    monkeypatch.setattr(dashboard_layouts.reporting_service, "run_query_with_context", run)
    return run


def _status_layout(**extra):
    return validate_layout(
        {
            "panels": [
                {
                    "id": "huntress",
                    "type": "status",
                    "report": "company-variable-huntress-subscribed",
                    "positive_label": "Subscribed",
                    "negative_label": "Not subscribed",
                    "negative_action_url": "/shop",
                    "negative_action_label": "Get Huntress",
                    **extra,
                }
            ]
        }
    )


def test_status_panel_resolves_to_label_and_outcome_button(monkeypatch):
    _patch_report(monkeypatch, [{"subscribed": 0}], ["subscribed"])
    panel = asyncio.run(
        dashboard_layouts.resolve_layout(
            _status_layout(), company_id=5, can_run_all=True, user_id=1
        )
    )["panels"][0]

    assert panel["status"] == "negative"
    assert panel["value"] == "Not subscribed"
    assert panel["action"] == {"url": "/shop", "label": "Get Huntress"}

    _patch_report(monkeypatch, [{"subscribed": 1}], ["subscribed"])
    panel = asyncio.run(
        dashboard_layouts.resolve_layout(
            _status_layout(), company_id=5, can_run_all=True, user_id=1
        )
    )["panels"][0]
    assert (panel["status"], panel["value"]) == ("positive", "Subscribed")
    assert "action" not in panel


def test_role_limited_panel_is_omitted_without_running_its_report(monkeypatch):
    run = _patch_report(monkeypatch, [{"subscribed": 1}], ["subscribed"])
    layout = _status_layout(roles=[2])

    hidden = asyncio.run(
        dashboard_layouts.resolve_layout(
            layout, company_id=5, can_run_all=True, user_id=1,
            filter_roles=True, role_id=3,
        )
    )
    assert hidden["panels"] == []
    run.assert_not_awaited()

    no_role = asyncio.run(
        dashboard_layouts.resolve_layout(
            layout, company_id=5, can_run_all=True, user_id=1,
            filter_roles=True, role_id=None,
        )
    )
    assert no_role["panels"] == []

    shown = asyncio.run(
        dashboard_layouts.resolve_layout(
            layout, company_id=5, can_run_all=True, user_id=1,
            filter_roles=True, role_id=2,
        )
    )
    assert shown["panels"][0]["value"] == "Subscribed"


def test_editors_keep_role_limited_panels(monkeypatch):
    _patch_report(monkeypatch, [{"subscribed": 1}], ["subscribed"])
    layout = _status_layout(roles=[2])
    kept = asyncio.run(
        dashboard_layouts.resolve_layout(
            layout, company_id=5, can_run_all=True, user_id=1,
            include_restricted=True, filter_roles=True, role_id=3,
        )
    )
    assert kept["panels"][0]["roles"] == [2]
    unfiltered = asyncio.run(
        dashboard_layouts.resolve_layout(
            layout, company_id=5, can_run_all=True, user_id=1
        )
    )
    assert len(unfiltered["panels"]) == 1


# ---- Route -----------------------------------------------------------------


@pytest.fixture
def _shared_layout(monkeypatch):
    monkeypatch.setattr(
        dashboard_routes.membership_repo, "user_has_permission_in_any_company", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(
        dashboard_routes.layouts_repo, "get_company_assignment", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        dashboard_routes.layouts_repo, "get_default_library", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        dashboard_routes.layouts_repo,
        "get_company",
        AsyncMock(
            return_value={
                "panels": [
                    {"id": "all", "type": "link", "url": "/a"},
                    {"id": "managers", "type": "link", "url": "/m", "roles": [7]},
                ]
            }
        ),
    )


def _request():
    request = Request({"type": "http", "method": "GET", "path": "/api/dashboard", "headers": []})
    request.state.active_company_id = 9
    request.state.active_membership = {"menu_permissions": {"menu.dashboard": "read"}}
    return request


def _panel_ids(result):
    return [panel["id"] for panel in result["layout"]["panels"]]


@pytest.mark.parametrize("role_id, expected", [(7, ["all", "managers"]), (8, ["all"])])
def test_shared_layout_hides_tiles_from_other_roles(_shared_layout, monkeypatch, role_id, expected):
    monkeypatch.setattr(
        dashboard_routes.membership_repo,
        "get_membership_by_company_user",
        AsyncMock(return_value={"role_id": role_id, "status": "active"}),
    )
    result = asyncio.run(
        dashboard_routes.get_dashboard(_request(), {"id": 4, "is_super_admin": False})
    )
    assert _panel_ids(result) == expected


def test_super_admin_sees_every_tile(_shared_layout, monkeypatch):
    monkeypatch.setattr(dashboard_routes.layouts_repo, "get_personal", AsyncMock(return_value=None))
    lookup = AsyncMock()
    monkeypatch.setattr(dashboard_routes.membership_repo, "get_membership_by_company_user", lookup)
    result = asyncio.run(
        dashboard_routes.get_dashboard(_request(), {"id": 1, "is_super_admin": True})
    )
    assert _panel_ids(result) == ["all", "managers"]
    lookup.assert_not_awaited()


def test_role_switcher_preview_uses_selected_role(_shared_layout, monkeypatch):
    lookup = AsyncMock()
    monkeypatch.setattr(dashboard_routes.membership_repo, "get_membership_by_company_user", lookup)
    user = {"id": 1, "is_super_admin": False, "selected_role_id": 7}
    result = asyncio.run(dashboard_routes.get_dashboard(_request(), user))
    assert _panel_ids(result) == ["all", "managers"]
    lookup.assert_not_awaited()


# ---- Front end -------------------------------------------------------------


def test_builder_offers_status_type_and_role_picker():
    template = (ROOT / "app/templates/dashboard.html").read_text()
    script = (ROOT / "app/static/js/dashboard.js").read_text()
    assert '<option value="status">' in template
    assert "data-panel-status" in template and "data-panel-role-list" in template
    assert 'name="positive_label"' in template and 'name="negative_colour"' in template
    assert "panel.roles = selectedRoles();" in script
    assert "dashboard-panel__status" in script


# ---- Catalogue migration ---------------------------------------------------


def _seeded_database() -> tuple[sqlite3.Connection, dict[str, dict]]:
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.executescript(
        """
        CREATE TABLE reporting_queries (
          slug TEXT PRIMARY KEY, name TEXT, description TEXT, category TEXT,
          sql_query TEXT, is_system INTEGER
        );
        CREATE TABLE companies (id INTEGER PRIMARY KEY, name TEXT, archived INTEGER DEFAULT 0);
        CREATE TABLE company_variable_definitions (id INTEGER PRIMARY KEY, name TEXT UNIQUE);
        CREATE TABLE company_variable_values (company_id INTEGER, variable_id INTEGER, value TEXT);
        INSERT INTO companies VALUES (1, 'Acme', 0), (2, 'Beta', 0), (3, 'Gone', 1);
        INSERT INTO company_variable_definitions VALUES (1, 'HUNTRESS_SLUG'), (2, 'THREATLOCKER_ENABLED');
        INSERT INTO company_variable_values VALUES (1, 1, 'acme'), (1, 2, 'True'), (2, 2, 'false'), (3, 1, 'gone');
        """
    )
    body = re.sub(r"^--.*$", "", MIGRATION.read_text(), flags=re.M)
    connection.executescript(body.replace("INSERT IGNORE", "INSERT OR IGNORE"))
    queries = {
        row["slug"]: dict(row) for row in connection.execute("SELECT * FROM reporting_queries")
    }
    return connection, queries


def _run(slug: str, company_id: int | None = None) -> list[tuple]:
    connection, queries = _seeded_database()
    sql = substitute_query_context(queries[slug]["sql_query"], company_id=company_id)
    return [tuple(row) for row in connection.execute(sql)]


def test_migration_header_and_catalogue_entries():
    text = MIGRATION.read_text()
    assert text.startswith("-- phase: data\n")
    _, queries = _seeded_database()
    assert len(queries) == 6
    for query in queries.values():
        assert query["category"] == "Company Variables"
        assert query["is_system"] == 1
        validate_select_query(substitute_query_context(query["sql_query"], company_id=1))


def test_huntress_and_threatlocker_status_reports():
    assert _run("company-variable-huntress-subscribed", 1) == [(1, "acme")]
    assert _run("company-variable-huntress-subscribed", 2) == [(0, "")]
    assert _run("company-variable-threatlocker-enabled", 1) == [(1, "True")]
    assert _run("company-variable-threatlocker-enabled", 2) == [(0, "false")]
    # Without a company context nothing is returned, so the tile is negative.
    assert _run("company-variable-huntress-subscribed", None) == []


def test_company_variable_list_and_coverage_reports():
    assert _run("company-variables-current-company", 1) == [
        ("HUNTRESS_SLUG", "acme"),
        ("THREATLOCKER_ENABLED", "True"),
    ]
    assert _run("company-variables-security-stack-by-company") == [
        ("Acme", "Subscribed", "Subscribed"),
        ("Beta", "Not subscribed", "Not subscribed"),
    ]
    assert _run("company-variables-huntress-subscribed-companies") == [(1, "Acme", "acme")]
    assert _run("company-variables-huntress-not-subscribed-companies") == [(2, "Beta")]


def test_tile_role_lets_that_role_run_its_report(monkeypatch):
    """A tile shown to a role shows its data to that role without a
    separate report permission, and only to that role."""
    _patch_report(monkeypatch, rows=[{"v": "yes"}], columns=["v"])
    report_permission = AsyncMock(return_value=False)
    monkeypatch.setattr(
        dashboard_layouts.reporting_repo, "user_has_permission", report_permission
    )
    layout = _status_layout(roles=[2])

    allowed = asyncio.run(
        dashboard_layouts.resolve_layout(
            layout, company_id=1, can_run_all=False, user_id=9,
            filter_roles=True, role_id=2,
        )
    )
    assert allowed["panels"][0]["status"] == "positive"
    assert "restricted" not in allowed["panels"][0]

    editor = asyncio.run(
        dashboard_layouts.resolve_layout(
            layout, company_id=1, can_run_all=False, user_id=9,
            include_restricted=True, role_id=2,
        )
    )
    assert "restricted" not in editor["panels"][0]

    other = asyncio.run(
        dashboard_layouts.resolve_layout(
            layout, company_id=1, can_run_all=False, user_id=9,
            include_restricted=True, role_id=3,
        )
    )
    assert other["panels"][0]["restricted"] is True


def test_unsaved_tiles_only_use_roles_for_published_reports(monkeypatch):
    _patch_report(monkeypatch, rows=[{"v": "yes"}], columns=["v"])
    monkeypatch.setattr(
        dashboard_layouts.reporting_repo,
        "user_has_permission",
        AsyncMock(return_value=False),
    )
    layout = _status_layout(roles=[2])

    draft = asyncio.run(
        dashboard_layouts.resolve_layout(
            layout, company_id=1, can_run_all=False, user_id=9,
            include_restricted=True, role_id=2, role_reports=set(),
        )
    )
    assert draft["panels"][0]["restricted"] is True


def test_editors_cannot_add_reports_they_cannot_run(monkeypatch):
    monkeypatch.setattr(
        dashboard_layouts.reporting_repo,
        "get_query_by_slug",
        AsyncMock(side_effect=lambda slug: {"id": 1 if slug == "mine" else 2}),
    )
    monkeypatch.setattr(
        dashboard_layouts.reporting_repo,
        "user_has_permission",
        AsyncMock(side_effect=lambda report_id, user_id: report_id == 1),
    )
    layout = {
        "panels": [
            {"id": "a", "type": "stat", "report": "mine"},
            {"id": "b", "type": "status", "report": "secret"},
            {"id": "c", "type": "graph", "report": "kept"},
        ]
    }
    previous = {"panels": [{"id": "c", "type": "graph", "report": "kept"}]}

    assert asyncio.run(
        dashboard_layouts.unrunnable_reports(layout, previous, user_id=9)
    ) == ["secret"]
