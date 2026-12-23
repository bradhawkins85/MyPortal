"""Conversation entry actions menu and billable toggle."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import FastAPI
from fastapi.testclient import TestClient
from jinja2 import Environment, FileSystemLoader
import pytest

from app import main
from app.features.tickets import admin_routes
from app.repositories import tickets
from app.security.csrf import CSRFMiddleware
from conftest import csrf_session


@pytest.fixture
def billable_client(monkeypatch):
    user = {"id": 1, "is_super_admin": False, "is_helpdesk_technician": True}
    monkeypatch.setattr(main, "_require_helpdesk_page", AsyncMock(return_value=(user, None)))
    monkeypatch.setattr(tickets, "get_ticket", AsyncMock(return_value={"id": 7}))
    monkeypatch.setattr(tickets, "get_reply_by_id", AsyncMock(return_value={"id": 11, "ticket_id": 7}))
    monkeypatch.setattr(tickets, "update_reply", AsyncMock(return_value={"id": 11}))
    monkeypatch.setattr(admin_routes.tickets_service, "emit_ticket_updated_event", AsyncMock())
    app = FastAPI()
    app.include_router(admin_routes.router)
    app.add_middleware(CSRFMiddleware, manager=SimpleNamespace(load_session=AsyncMock(return_value=csrf_session())))
    with TestClient(app, follow_redirects=False) as client:
        yield client


def post(client, state, **extra):
    return client.post("/admin/tickets/7/replies/11/billable", data={"_csrf": "test-csrf-token", "state": state, **extra})


@pytest.mark.parametrize(("state", "flag"), [("billable", True), ("nonbillable", False)])
def test_mark_and_unmark_billable(billable_client, state, flag):
    response = post(billable_client, state)
    assert response.status_code == 303
    assert response.headers["location"] == "/admin/tickets/7#conversation"
    tickets.update_reply.assert_awaited_once_with(11, is_billable=flag)
    admin_routes.tickets_service.emit_ticket_updated_event.assert_awaited_once()


def test_invalid_state_is_rejected(billable_client):
    assert post(billable_client, "maybe").status_code == 400
    tickets.update_reply.assert_not_awaited()


def test_reply_from_other_ticket_is_404(billable_client):
    tickets.get_reply_by_id.return_value = {"id": 11, "ticket_id": 99}
    assert post(billable_client, "billable").status_code == 404
    tickets.update_reply.assert_not_awaited()


def test_invoiced_ticket_is_not_changed(billable_client):
    tickets.get_ticket.return_value = {"id": 7, "xero_invoice_number": "INV-1"}
    response = post(billable_client, "billable")
    assert response.status_code == 303
    tickets.update_reply.assert_not_awaited()


def test_csrf_is_required(billable_client):
    response = billable_client.post("/admin/tickets/7/replies/11/billable", data={"state": "billable"})
    assert response.status_code == 403
    tickets.update_reply.assert_not_awaited()


def _render(**context):
    env = Environment(loader=FileSystemLoader("app/templates"), autoescape=True)
    base = {
        "ticket": {"id": 7},
        "reply": {"id": 11, "is_billable": False, "is_resolution_step": False, "is_not_resolution_step": False},
        "is_super_admin": True,
        "history_view": "admin",
        "show_time_actions": True,
        "show_resolution_actions": True,
        "csrf_token": "test-csrf-token",
    }
    base.update(context)
    return env.get_template("tickets/_history_entry_menu.html").render(**base)


def test_menu_holds_all_entry_actions():
    rendered = _render()
    assert "data-floating-menu" in rendered and "data-history-menu" in rendered
    for label in ("Edit entry", "Mark billable", "Mark as resolution step", "Not a resolution step", "Delete entry"):
        assert label in rendered
    assert "Un-mark billable" not in rendered
    assert "Clear selection" not in rendered


def test_menu_offers_unmark_and_clear_when_set():
    rendered = _render(reply={"id": 11, "is_billable": True, "is_resolution_step": True, "is_not_resolution_step": False})
    assert "Un-mark billable" in rendered
    assert 'value="nonbillable"' in rendered
    assert "Clear selection" in rendered


def test_menu_hides_billable_on_invoiced_ticket_and_delete_for_non_super_admin():
    rendered = _render(ticket={"id": 7, "xero_invoice_number": "INV-1"}, is_super_admin=False)
    assert "billable" not in rendered.lower()
    assert "Delete entry" not in rendered
    assert "Edit entry" in rendered


def test_portal_menu_has_no_time_actions():
    rendered = _render(show_time_actions=False, history_view="portal")
    assert "Edit entry" not in rendered and "billable" not in rendered.lower()
    assert 'name="view" value="portal"' in rendered


def test_menu_renders_nothing_without_any_action():
    assert _render(show_time_actions=False, show_resolution_actions=False, is_super_admin=False).strip() == ""


def test_menu_offers_translate_only_when_asked():
    assert "data-reply-translate" not in _render()
    rendered = _render(show_translate=True)
    assert "data-reply-translate" in rendered and "Translate…" in rendered
    assert 'aria-controls="ticket-translate-modal"' in rendered


def test_translate_popup_has_from_and_to_with_detection():
    env = Environment(loader=FileSystemLoader("app/templates"), autoescape=True)
    rendered = env.get_template("tickets/_translate_modal.html").render(
        ticket={"id": 7}, ticket_text_languages={"en": "English", "fr": "French"}
    )
    source, target = rendered.split("data-ticket-translate-to", 1)
    assert '<option value="auto" selected>Detect language</option>' in source
    assert '<option value="en" selected>English</option>' in target
    assert "auto" not in target.split("</select>", 1)[0]
    admin = Path("app/templates/admin/ticket_detail.html").read_text(encoding="utf-8")
    assert admin.count("tickets/_translate_modal.html") == 1
    assert "Translate to English" not in admin


def test_ticket_pages_use_the_menu():
    admin = Path("app/templates/admin/ticket_detail.html").read_text(encoding="utf-8")
    portal = Path("app/templates/tickets/detail.html").read_text(encoding="utf-8")
    assert admin.count("tickets/_history_entry_menu.html") == 1
    assert portal.count("tickets/_history_entry_menu.html") == 1
    assert 'class="form-actions">' not in admin.split("data-ticket-reply", 1)[1].split("</article>", 1)[0]


def _render_recording_menu(**context):
    env = Environment(loader=FileSystemLoader("app/templates"), autoescape=True)
    base = {"ticket": {"id": 7}, "recording": {"id": 11}, "is_super_admin": True, "csrf_token": "test-csrf-token"}
    base.update(context)
    return env.get_template("tickets/_call_recording_menu.html").render(**base)


def test_call_recording_menu_holds_edit_and_remove():
    rendered = _render_recording_menu()
    assert "data-floating-menu" in rendered and "data-history-menu" in rendered
    assert "data-recording-edit" in rendered and "Edit time entry" in rendered
    assert "/admin/tickets/7/history/call_recording/11/delete" in rendered
    assert "Remove from history" in rendered


def test_call_recording_menu_hides_remove_for_non_super_admin():
    rendered = _render_recording_menu(is_super_admin=False)
    assert "Edit time entry" in rendered
    assert "Remove from history" not in rendered


def test_call_recordings_use_the_menu_not_inline_buttons():
    admin = Path("app/templates/admin/ticket_detail.html").read_text(encoding="utf-8")
    recording = admin.split("data-call-recording", 1)[1].split("</header>", 1)[0]
    assert "tickets/_call_recording_menu.html" in recording
    assert "button--danger" not in recording and "timeline__edit-button" not in recording
