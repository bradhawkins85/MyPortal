"""Requests that used to end in an Internal Server Error.

The cross-company probe found them, see ``tests/test_cross_company_access.py``.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.api.routes import bcp, staff, tray
from app.features.voice_monitor import customer_routes
from app.repositories import subscription_change_requests
from app.schemas.staff import StaffRequestCreate


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def continuity(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    allowed = AsyncMock(return_value=({"id": 7}, 101))
    for name in ("_require_bcp_edit", "_require_bcp_incident_run", "_require_bcp_library_admin"):
        monkeypatch.setattr(bcp, name, allowed)
    for name in ("get_contact_by_id", "get_training_item_by_id", "get_review_item_by_id", "get_critical_activity_by_id",
                 "get_emergency_kit_item_by_id"):
        monkeypatch.setattr(bcp.bcp_repo, name, AsyncMock(return_value={"id": 5, "plan_id": 9}))
    monkeypatch.setattr(bcp.bcp_repo, "get_plan_by_company", AsyncMock(return_value={"id": 9, "company_id": 101}))
    app = FastAPI()
    app.include_router(bcp.router)
    return TestClient(app, follow_redirects=False)


CHOICES = [
    ("/bcp/contacts", "kind", {"person_or_org": "Sam"}),
    ("/bcp/contacts/5/update", "kind", {"person_or_org": "Sam"}),
    ("/bcp/incident/contacts", "kind", {"person_or_org": "Sam"}),
    ("/bcp/incident/contacts/5/update", "kind", {"person_or_org": "Sam"}),
    ("/bcp/training", "status", {"training_date": "2027-01-01"}),
    ("/bcp/training/5/update", "status", {"training_date": "2027-01-01"}),
    ("/bcp/review", "approval_status", {"review_date": "2027-01-01"}),
    ("/bcp/review/5/update", "approval_status", {"review_date": "2027-01-01"}),
    ("/bcp/roles/5/assign", "collaborator_role", {"user_id": "1"}),
    ("/bcp/roles/assignments/5/update", "collaborator_role", {"user_id": "1"}),
    ("/bcp/bia", "priority", {"name": "Payroll"}),
    ("/bcp/bia", "supplier_dependency", {"name": "Payroll"}),
    ("/bcp/bia/5/update", "priority", {"name": "Payroll"}),
    ("/bcp/bia/5/update", "supplier_dependency", {"name": "Payroll"}),
    ("/bcp/dependencies", "dependency_type", {"dependency_name": "Internet"}),
    ("/bcp/emergency-kit", "category", {"name": "Torch"}),
    ("/bcp/emergency-kit/5/update", "category", {"name": "Torch"}),
    ("/bcp/library/bia", "priority", {"name": "Payroll"}),
    ("/bcp/library/bia", "supplier_dependency", {"name": "Payroll"}),
]


@pytest.mark.parametrize(("path", "field", "rest"), CHOICES, ids=[f"{path} {field}" for path, field, _ in CHOICES])
def test_a_choice_that_is_not_in_the_list_is_refused(
    continuity: TestClient, path: str, field: str, rest: dict[str, str]
) -> None:
    response = continuity.post(path, data={**rest, field: "probe"})

    assert response.status_code == 422
    assert [error["loc"] for error in response.json()["detail"]] == [["body", field]]


def test_other_contacts_can_be_added(continuity: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    create = AsyncMock()
    monkeypatch.setattr(bcp.bcp_repo, "create_contact", create)

    response = continuity.post("/bcp/contacts", data={"kind": "Other", "person_or_org": "Sam"})

    assert response.status_code == 303
    assert create.await_args.args[:3] == (9, "Other", "Sam")


def test_the_database_accepts_other_contacts() -> None:
    sql = (Path(__file__).parents[1] / "migrations" / "698_bcp_contact_other.sql").read_text()

    assert "MODIFY kind ENUM('Internal', 'External', 'Other') NOT NULL" in sql


def test_an_activity_can_be_saved_with_nothing_chosen(continuity: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    create = AsyncMock(return_value={"id": 5})
    monkeypatch.setattr(bcp.bcp_repo, "create_critical_activity", create)
    monkeypatch.setattr(bcp.bcp_repo, "create_or_update_impact", AsyncMock(), raising=False)

    response = continuity.post("/bcp/bia", data={"name": "Payroll", "priority": "", "supplier_dependency": ""})

    assert response.status_code == 303
    assert "" not in [*create.await_args.args, *create.await_args.kwargs.values()]


@pytest.mark.anyio
async def test_a_subscription_change_outlives_the_person_who_asked_for_it(monkeypatch: pytest.MonkeyPatch) -> None:
    row = {"id": "c1", "subscription_id": "s1", "change_type": "decrease", "quantity_change": 1,
           "requested_at": datetime(2027, 1, 1), "requested_by": None, "status": "pending"}
    monkeypatch.setattr(subscription_change_requests.db, "fetch_all", AsyncMock(return_value=[row]))

    changes = await subscription_change_requests.list_pending_changes_for_subscriptions(["s1"])

    assert changes["s1"][0]["requested_by"] is None


@pytest.mark.anyio
async def test_an_api_key_can_request_staff_without_a_start_date(monkeypatch: pytest.MonkeyPatch) -> None:
    create = AsyncMock(side_effect=HTTPException(418))
    monkeypatch.setattr(staff, "_ensure_company_exists", AsyncMock())
    monkeypatch.setattr(staff.staff_requests_repo, "create_request", create)
    monkeypatch.setattr(staff.staff_custom_fields_repo, "list_field_definitions", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        staff.staff_field_config_service, "load_effective_company_staff_fields",
        AsyncMock(return_value=[{"key": "date_onboarded", "label": "Start date", "type": "date"}]),
    )
    payload = StaffRequestCreate.model_validate({"firstName": "Sam", "lastName": "Lee", "email": "sam@example.com"})

    with pytest.raises(HTTPException) as reached:
        await staff.create_staff_request(payload, 101, None, None, {"allowed_company_ids": [101]})

    assert reached.value.status_code == 418
    assert create.await_args.kwargs["date_onboarded"] is None


@pytest.mark.anyio
async def test_voice_monitor_changes_need_a_signed_in_person(monkeypatch: pytest.MonkeyPatch) -> None:
    page = SimpleNamespace(_require_menu_page_access=AsyncMock(return_value=(None, "/login")))
    monkeypatch.setattr(customer_routes, "_main", lambda: page)

    with pytest.raises(HTTPException) as refused:
        await customer_routes.preferences(customer_routes.Preferences(), SimpleNamespace())
    assert refused.value.status_code == 401
    assert await customer_routes.index(SimpleNamespace()) == "/login"


async def _notify(monkeypatch: pytest.MonkeyPatch, user: dict[str, Any], body: bytes) -> tuple[int, AsyncMock]:
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(tray.tray_repo, "get_device_by_uid", AsyncMock(return_value={"id": 5, "status": "active"}))
    monkeypatch.setattr(tray.tray_repo, "log_command", AsyncMock())
    monkeypatch.setattr(tray.tray_service, "send_to_device", send)

    async def read() -> Any:
        return json.loads(body)

    try:
        response = await tray.push_notification_to_device("uid", SimpleNamespace(json=read), {"id": 1, **user})
    except HTTPException as exc:
        return exc.status_code, send
    return response.status_code, send


@pytest.mark.anyio
@pytest.mark.parametrize("body", [b"", b"title=Hello", b'["Hello"]', b"\xff"])
async def test_a_notification_that_is_not_a_json_object_is_refused(monkeypatch: pytest.MonkeyPatch, body: bytes) -> None:
    status, send = await _notify(monkeypatch, {"is_super_admin": True}, body)

    assert status == 400
    send.assert_not_awaited()


@pytest.mark.anyio
async def test_only_technicians_can_send_a_notification(monkeypatch: pytest.MonkeyPatch) -> None:
    assert (await _notify(monkeypatch, {}, b""))[0] == 403
    assert (await _notify(monkeypatch, {"is_helpdesk_technician": True}, b'{"title": "Hello"}'))[0] == 200


def _contacts(*kinds: str) -> list[dict[str, Any]]:
    return [{"id": number, "kind": kind, "person_or_org": f"{kind} person", "phones": None, "email": None,
             "responsibility_or_agency": None} for number, kind in enumerate(kinds, 1)]


@pytest.mark.parametrize("shown", [True, False])
def test_other_contacts_are_on_the_incident_page(shown: bool) -> None:
    from app.main import templates

    page = templates.env.get_template("bcp/incident.html")
    context = page.new_context({
        "active_tab": "contacts", "can_edit": False, "plan": {"id": 9}, "roles": [], "internal_contacts": [],
        "external_contacts": _contacts("External"), "other_contacts": _contacts("Other") if shown else [],
    })
    html = "".join(page.blocks["bcp_content"](context))

    assert "External person" in html
    assert ("Other person" in html, "Other contacts" in html) == (shown, shown)


@pytest.mark.parametrize("shown", [True, False])
def test_other_contacts_are_in_the_exported_plan(shown: bool) -> None:
    from app.main import templates

    page = templates.env.get_template("bcp/export/bcp_pdf.html")
    contacts = _contacts("Internal", "External", *(["Other"] if shown else []))
    html = page.render(contacts=contacts, plan={"title": "Plan"}, company={"name": "Example"})

    assert html.count("External person") == 1
    assert (html.count("Other person"), "Other Contacts" in html) == (int(shown), shown)
