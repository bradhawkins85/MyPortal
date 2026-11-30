"""Service catalog request types and the tickets they raise."""
from __future__ import annotations

import sqlite3
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from starlette.datastructures import ImmutableMultiDict

from app.core.database import db
from app.features.service_catalog import PACK
from app.repositories import service_catalog as repo
from app.services import service_catalog as catalog

ROOT = Path(__file__).resolve().parents[1]


def _form(**values):
    return ImmutableMultiDict([(key, str(value)) for key, value in values.items()])


ITEM_FORM = dict(
    name="New starter", description="Accounts for someone joining", category="Onboarding", priority="high",
    assigned_user_id="10", is_enabled="1", requires_approval="1", sort_order="2",
    field_0_label="Full name", field_0_type="text", field_0_required="1",
    field_1_label="Start date", field_1_type="date", field_1_required="1",
    field_2_label="Department", field_2_type="select", field_2_options="Sales\nFinance\n\n",
    field_3_label="Needs a laptop", field_3_type="checkbox",
    field_4_label="Manager email", field_4_type="email",
    field_5_label="Full name", field_5_type="textarea",
    task_0="Create Microsoft 365 account", task_1="", task_2="Order laptop",
)


def test_routes_registered():
    paths = {route.path for router in PACK.routers for route in router.routes}
    assert {"/service-catalog", "/service-catalog/{item_id:int}", "/admin/service-catalog",
            "/admin/service-catalog/{item_id:int}", "/admin/service-catalog/{item_id:int}/delete",
            "/api/service-catalog", "/api/service-catalog/{item_id}/requests"} <= paths


def test_parse_item_builds_fields_and_tasks():
    values = catalog.parse_item(_form(**ITEM_FORM), technician_ids={10})
    assert [field["key"] for field in values["fields"]] == [
        "full_name", "start_date", "department", "needs_a_laptop", "manager_email", "full_name_2"]
    assert values["fields"][2]["options"] == ["Sales", "Finance"] and values["fields"][0]["options"] == []
    assert values["tasks"] == ["Create Microsoft 365 account", "Order laptop"]
    assert values["priority"] == "high" and values["assigned_user_id"] == 10 and values["requires_approval"]
    with pytest.raises(catalog.CatalogError) as excinfo:
        catalog.parse_item(_form(name="", priority="asap", assigned_user_id="99", field_0_label="Pick",
                                 field_0_type="select", field_0_options="Only one", field_1_label="X",
                                 field_1_type="script"), technician_ids={10})
    assert set(excinfo.value.errors) == {"name", "priority", "assigned_user_id", "field_0", "field_1"}


def _item():
    return {"id": 3, "name": "New starter", **catalog.parse_item(_form(**ITEM_FORM), technician_ids={10})}


def test_answers_are_validated():
    item = _item()
    answers = catalog.parse_answers(item, _form(answer_full_name="  Sam   Lee ", answer_start_date="2026-12-01",
                                                answer_department="Sales", answer_needs_a_laptop="1",
                                                answer_full_name_2="Line 1\nLine 2"))
    assert answers == {"full_name": "Sam Lee", "start_date": "2026-12-01", "department": "Sales",
                       "needs_a_laptop": True, "manager_email": "", "full_name_2": "Line 1\nLine 2"}
    with pytest.raises(catalog.CatalogError) as excinfo:
        catalog.parse_answers(item, _form(answer_start_date="soon", answer_department="IT",
                                          answer_manager_email="not-an-email"))
    assert set(excinfo.value.errors) == {"full_name", "start_date", "department", "manager_email"}


def test_ticket_subject_and_body_are_escaped():
    item = _item()
    answers = {"full_name": "<script>alert(1)</script>", "start_date": "2026-12-01", "department": "",
               "needs_a_laptop": False, "manager_email": "", "full_name_2": "a\nb"}
    assert catalog.subject_for(item, answers) == "New starter: <script>alert(1)</script>"
    body = catalog.ticket_body(item, answers)
    assert "<script>" not in body and "&lt;script&gt;" in body
    assert "<th scope=\"row\">Needs a laptop</th><td>No</td>" in body and "a<br>b" in body
    assert catalog.subject_for({"name": "Leaver", "fields": []}, {}) == "Leaver"


@pytest.mark.asyncio
async def test_submit_raises_ticket_with_tasks_and_approval(monkeypatch):
    from app.repositories import approval_matrix as approval_repo
    from app.repositories import ticket_tasks as tasks_repo
    from app.repositories import tickets as tickets_repo
    from app.services import tickets as tickets_service

    create = AsyncMock(return_value={"id": 77, "ticket_number": "1077"})
    monkeypatch.setattr(tickets_service, "create_ticket", create)
    monkeypatch.setattr(tickets_service, "resolve_status_or_default", AsyncMock(return_value="open"))
    monkeypatch.setattr(tickets_service, "schedule_ticket_ai_refresh", lambda ticket_id: None)
    monkeypatch.setattr(tickets_repo, "add_watcher", AsyncMock())
    add_task = AsyncMock()
    monkeypatch.setattr(tasks_repo, "create_task", add_task)
    monkeypatch.setattr(approval_repo, "list_configurations", AsyncMock(return_value=[{"id": 4}]))
    assign = AsyncMock()
    monkeypatch.setattr(approval_repo, "assign_to_ticket", assign)
    item = _item()
    ticket = await catalog.submit(item, {"full_name": "Sam"}, user={"id": 5}, company_id=9)
    assert ticket["id"] == 77
    kwargs = create.await_args.kwargs
    assert kwargs["subject"] == "New starter: Sam" and kwargs["priority"] == "high"
    assert kwargs["category"] == "Onboarding" and kwargs["assigned_user_id"] == 10 and kwargs["company_id"] == 9
    assert [call.kwargs["task_name"] for call in add_task.await_args_list] == ["Create Microsoft 365 account", "Order laptop"]
    assign.assert_awaited_once_with(ticket_id=77, configuration_id=4)
    monkeypatch.setattr(approval_repo, "list_configurations", AsyncMock(return_value=[]))
    assign.reset_mock()
    await catalog.submit(item, {}, user={"id": 5}, company_id=9)
    assign.assert_not_awaited()


def test_templates_render():
    from tests.test_rmm_scripts import _environment

    env = _environment()
    env.globals["static_url"] = lambda path: path
    item = {**_item(), "name": "<b>New</b>"}
    index = env.get_template("service_catalog/index.html").render(items=[item])
    assert "&lt;b&gt;New&lt;/b&gt;" in index and 'href="/service-catalog/3"' in index and "Needs approval" in index
    form = env.get_template("service_catalog/request.html").render(
        item=item, answers={"department": "Sales"}, errors={"full_name": "Full name is required."}, csrf_token="t")
    assert 'name="answer_start_date" type="date"' in form and '<option value="Sales" selected>' in form
    assert "Full name is required." in form and 'type="checkbox" id="sc-needs_a_laptop"' in form
    admin = env.get_template("service_catalog/admin.html").render(
        items=[{**item, "chips": catalog.summary_chips(item)}], editing={**item, "rows": catalog.editor_rows(item)},
        errors={}, technicians=[{"id": 10, "name": "Ann"}], field_types=catalog.FIELD_TYPES,
        priorities=catalog.PRIORITIES)
    assert 'name="field_11_label"' in admin and 'name="task_14"' in admin and "Needs approval" in admin
    assert "Sales\nFinance" in admin and "6 fields" in admin
    posted = catalog.posted_item(_form(name="X", field_0_label="Q", task_0="T"), None)
    assert posted["rows"]["fields"][0]["label"] == "Q" and len(posted["rows"]["tasks"]) == catalog.MAX_TASKS


def test_migration_and_queries(monkeypatch):
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT)")
    for statement in db._split_sql_statements(db._adapt_sql_for_sqlite(
            (ROOT / "migrations/598_service_catalog.sql").read_text())):
        connection.execute(statement)
    connection.execute("INSERT INTO service_catalog_items (name) VALUES ('X')")
    assert connection.execute("SELECT priority, is_enabled FROM service_catalog_items").fetchone() == ("normal", 1)


@pytest.mark.asyncio
async def test_repository_binds_values(monkeypatch):
    calls = []

    def record(sql, params=None):
        calls.append((sql, params or ()))

    monkeypatch.setattr(db, "fetch_all", AsyncMock(side_effect=lambda sql, params=None: record(sql, params) or []))
    monkeypatch.setattr(db, "fetch_one", AsyncMock(side_effect=lambda sql, params=None: record(sql, params)))
    monkeypatch.setattr(db, "execute", AsyncMock(side_effect=lambda sql, params=None: record(sql, params)))
    monkeypatch.setattr(db, "execute_returning_lastrowid",
                        AsyncMock(side_effect=lambda sql, params=None: record(sql, params) or 1))
    values = catalog.parse_item(_form(**ITEM_FORM), technician_ids={10})
    await repo.list_items()
    await repo.list_items(enabled_only=True)
    await repo.get_item(1)
    await repo.save_item(None, values)
    await repo.save_item(1, values)
    await repo.delete_item(1)
    for sql, params in calls:
        assert sql.count("%s") == len(params), sql


def test_email_check_is_fast_and_strict():
    import time

    assert catalog.is_email("sam@example.com")
    for bad in ("sam@example", "sam@@example.com", "sam lee@example.com", "@example.com", "sam@example..com",
                "a" * 250 + "@b.co"):
        assert not catalog.is_email(bad)
    started = time.perf_counter()
    assert not catalog.is_email("!@!." + "!." * 50_000)
    assert time.perf_counter() - started < 0.5
