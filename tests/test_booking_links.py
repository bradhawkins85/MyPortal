"""Each ticket has one stable booking link that works while the ticket is open."""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.core.database import db
from app.repositories import booking_links as links_repo
from app.repositories import ticket_statuses as status_repo
from app.security.encryption import decrypt_secret
from app.services import booking_links, scheduling

PORTAL = "https://portal.example.com"
NATIVE = scheduling.Settings(booking_mode="native")
EXTERNAL = scheduling.Settings()


class FakeStore:
    """In-memory stand-in for the tickets table's booking token columns."""

    def __init__(self, tickets):
        self.tickets = {ticket["id"]: dict(ticket) for ticket in tickets}

    async def get_token_row(self, ticket_id):
        ticket = self.tickets.get(ticket_id)
        return {"booking_token_hash": ticket.get("booking_token_hash"),
                "booking_token_enc": ticket.get("booking_token_enc")} if ticket else None

    async def set_token(self, ticket_id, token_hash, token_enc):
        self.tickets[ticket_id].update(booking_token_hash=token_hash, booking_token_enc=token_enc)

    async def set_token_if_missing(self, ticket_id, token_hash, token_enc):
        if not self.tickets[ticket_id].get("booking_token_hash"):
            await self.set_token(ticket_id, token_hash, token_enc)

    async def ticket_for_hash(self, token_hash):
        return next((dict(t) for t in self.tickets.values() if t.get("booking_token_hash") == token_hash), None)


@pytest.fixture
def store(monkeypatch):
    fake = FakeStore([{"id": 7, "status": "open", "assigned_user_id": 3},
                      {"id": 8, "status": "closed", "assigned_user_id": 3}])
    for name in ("get_token_row", "set_token", "set_token_if_missing", "ticket_for_hash"):
        monkeypatch.setattr(links_repo, name, getattr(fake, name))
    monkeypatch.setattr(status_repo, "list_statuses", AsyncMock(return_value=[
        {"tech_status": "open", "public_status": "Open"},
        {"tech_status": "closed", "public_status": "Closed"},
        {"tech_status": "resolved", "public_status": "Resolved"},
        {"tech_status": "done_by_customer", "public_status": "Closed"},
    ]))
    booking_links.clear_status_cache()
    return fake


@pytest.mark.asyncio
async def test_link_is_stable(store):
    first = await booking_links.link_for_ticket(7, portal_url=PORTAL)
    second = await booking_links.link_for_ticket(7, portal_url=PORTAL + "/")
    assert first == second and first.startswith(PORTAL + "/public/book/")


@pytest.mark.asyncio
async def test_token_stored_hashed_and_encrypted(store):
    link = await booking_links.link_for_ticket(7, portal_url=PORTAL)
    token = link.rsplit("/", 1)[1]
    row = store.tickets[7]
    assert len(token) >= 43
    assert row["booking_token_hash"] == hashlib.sha256(token.encode()).hexdigest() != token
    assert row["booking_token_enc"] != token and decrypt_secret(row["booking_token_enc"]) == token


@pytest.mark.asyncio
async def test_resolve_returns_the_ticket(store):
    token = (await booking_links.link_for_ticket(7, portal_url=PORTAL)).rsplit("/", 1)[1]
    assert (await booking_links.resolve(token))["id"] == 7
    assert await booking_links.resolve("not-a-token") is None
    assert await booking_links.resolve("") is None


@pytest.mark.asyncio
async def test_reset_retires_the_old_link(store):
    old = (await booking_links.link_for_ticket(7, portal_url=PORTAL)).rsplit("/", 1)[1]
    await booking_links.reset(7)
    new = (await booking_links.link_for_ticket(7, portal_url=PORTAL)).rsplit("/", 1)[1]
    assert new != old
    assert await booking_links.resolve(old) is None
    assert (await booking_links.resolve(new))["id"] == 7


@pytest.mark.asyncio
async def test_closed_ticket_link_stops_and_reopening_restores_it(store):
    token = (await booking_links.link_for_ticket(7, portal_url=PORTAL)).rsplit("/", 1)[1]
    store.tickets[7]["status"] = "resolved"
    assert await booking_links.resolve(token) is None
    store.tickets[7]["status"] = "open"
    assert (await booking_links.resolve(token))["id"] == 7


@pytest.mark.asyncio
async def test_custom_status_shown_as_closed_counts_as_closed(store):
    assert await booking_links.is_closed_status("closed")
    assert await booking_links.is_closed_status("resolved")
    assert await booking_links.is_closed_status("done_by_customer")
    assert not await booking_links.is_closed_status("open")
    assert not await booking_links.is_closed_status(None)


@pytest.mark.asyncio
async def test_link_follows_reassignment(store):
    token = (await booking_links.link_for_ticket(7, portal_url=PORTAL)).rsplit("/", 1)[1]
    store.tickets[7]["assigned_user_id"] = 9
    assert (await booking_links.resolve(token))["assigned_user_id"] == 9


@pytest.mark.asyncio
async def test_booking_url_native_needs_an_assigned_open_ticket(store):
    url = await booking_links.booking_url_for_ticket(store.tickets[7], portal_url=PORTAL, settings=NATIVE,
                                                     external_url="https://cal.com/x")
    assert url.startswith(PORTAL + "/public/book/")
    assert await booking_links.booking_url_for_ticket({**store.tickets[7], "assigned_user_id": None},
                                                      portal_url=PORTAL, settings=NATIVE) is None
    assert await booking_links.booking_url_for_ticket(store.tickets[8], portal_url=PORTAL, settings=NATIVE) is None
    assert await booking_links.booking_url_for_ticket(store.tickets[7], portal_url=None, settings=NATIVE) is None


@pytest.mark.asyncio
async def test_booking_url_external_is_the_external_link(store):
    assert await booking_links.booking_url_for_ticket(store.tickets[7], portal_url=PORTAL, settings=EXTERNAL,
                                                      external_url="https://cal.com/x?name=a") == "https://cal.com/x?name=a"
    assert store.tickets[7].get("booking_token_hash") is None


@pytest.mark.asyncio
async def test_repo_queries_bind_every_value(monkeypatch):
    calls = []

    async def capture(sql, params=None):
        calls.append((sql, tuple(params or ())))
        return None

    monkeypatch.setattr(db, "fetch_one", capture)
    monkeypatch.setattr(db, "execute", capture)
    await links_repo.get_token_row(1)
    await links_repo.set_token(1, "h", "e")
    await links_repo.set_token_if_missing(1, "h", "e")
    await links_repo.ticket_for_hash("h")
    assert len(calls) == 4
    for sql, params in calls:
        assert sql.count("%s") == len(params), sql


def test_migration_runs_on_sqlite():
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE tickets (id INTEGER PRIMARY KEY)")
    migration = Path("migrations/615_ticket_booking_tokens.sql")
    for statement in db._split_sql_statements(db._adapt_sql_for_sqlite(migration.read_text(encoding="utf-8"))):
        connection.execute(statement)
    connection.execute("INSERT INTO tickets (id, booking_token_hash) VALUES (1, 'a')")
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute("INSERT INTO tickets (id, booking_token_hash) VALUES (2, 'a')")


@pytest.mark.asyncio
async def test_admin_ticket_page_uses_native_link(monkeypatch, store):
    from datetime import datetime, timezone

    from fastapi.responses import HTMLResponse

    import app.main as main
    from tests.test_ticket_booking_link import _make_request, _setup_ticket_detail_mocks

    ticket = {"id": 7, "subject": "Printer", "description": "", "status": "open", "priority": "normal",
              "company_id": 1, "requester_id": 1, "assigned_user_id": 3,
              "created_at": datetime(2025, 1, 1, tzinfo=timezone.utc), "updated_at": datetime(2025, 1, 1, tzinfo=timezone.utc)}
    await _setup_ticket_detail_mocks(monkeypatch, ticket, {3: {"id": 3, "email": "tech@example.com", "booking_link_url": ""}})
    monkeypatch.setattr(scheduling, "load_settings", AsyncMock(return_value=NATIVE))
    monkeypatch.setattr(booking_links, "_portal_url", lambda: PORTAL)
    captured = {}

    async def fake_render_template(template_name, request_obj, user_obj, *, extra):
        captured.update(extra)
        return HTMLResponse("OK")

    monkeypatch.setattr(main, "_render_template", fake_render_template)
    await main._render_ticket_detail(_make_request("/admin/tickets/7"), {"id": 1, "is_super_admin": True}, ticket_id=7)
    assert captured["ticket_booking_link_url"].startswith(PORTAL + "/public/book/")
    assert captured["ticket_booking_native"] is True


@pytest.mark.asyncio
async def test_page_booking_url_falls_back_to_external_when_settings_fail(monkeypatch):
    monkeypatch.setattr(scheduling, "load_settings", AsyncMock(side_effect=RuntimeError("no db")))
    url, native = await booking_links.page_booking_url({"id": 7, "assigned_user_id": 3}, external_url="https://cal.com/x")
    assert (url, native) == ("https://cal.com/x", False)


@pytest.mark.asyncio
async def test_enriched_ticket_leaves_the_booking_link_out(monkeypatch, store):
    """Ticket data goes to automations and webhooks: the link isn't in it, and no link is made for it."""

    from app.services import tickets as tickets_service

    monkeypatch.setattr(scheduling, "load_settings", AsyncMock(return_value=NATIVE))
    monkeypatch.setattr(booking_links, "_portal_url", lambda: PORTAL)
    monkeypatch.setattr(tickets_service, "_resolve_user_snapshot", AsyncMock(return_value=None))
    enriched = await tickets_service._enrich_ticket_context({"id": 7, "status": "open", "assigned_user_id": 3})
    assert "booking_url" not in enriched
    assert not store.tickets[7].get("booking_token_hash")


@pytest.mark.asyncio
@pytest.mark.parametrize("token", ["ticket.booking_url", "TICKET_BOOKING_URL"])
async def test_booking_url_variable_is_worked_out_when_a_template_uses_it(monkeypatch, store, token):
    from app.services import value_templates

    monkeypatch.setattr(scheduling, "load_settings", AsyncMock(return_value=NATIVE))
    monkeypatch.setattr(booking_links, "_portal_url", lambda: PORTAL)
    context = {"ticket": {"id": 7, "status": "open", "assigned_user_id": None}}
    assert await value_templates.render_string_async("{{ticket.subject}}", context, include_templates=False) == ""
    assert not store.tickets[7].get("booking_token_hash")  # not asked for: nothing made
    context["ticket"]["assigned_user_id"] = 3
    rendered = await value_templates.render_string_async("Book: {{" + token + "}}", context, include_templates=False)
    assert rendered.startswith("Book: " + PORTAL + "/public/book/")
    assert store.tickets[7].get("booking_token_hash")


@pytest.mark.asyncio
async def test_booking_url_variable_is_the_external_link_in_external_mode(monkeypatch, store):
    from app.repositories import users as user_repo
    from app.services import value_templates

    monkeypatch.setattr(scheduling, "load_settings", AsyncMock(return_value=EXTERNAL))
    monkeypatch.setattr(user_repo, "get_user_by_id", AsyncMock(return_value={"id": 3, "booking_link_url":
                                                                              "https://cal.example/alex"}))
    context = {"ticket": {"id": 7, "status": "open", "assigned_user_id": 3, "subject": "Printer"}}
    rendered = await value_templates.render_string_async("{{ticket.booking_url}}", context, include_templates=False)
    assert rendered.startswith("https://cal.example/alex")
    assert not store.tickets[7].get("booking_token_hash")


def _render(name, **context):
    import app.main as main_module

    return main_module.templates.env.get_template(name).render(csrf_token="tok", static_url=lambda p: p, **context)


@pytest.mark.asyncio
async def test_reset_route_retires_link_and_audits(monkeypatch):
    from types import SimpleNamespace

    from app.features.scheduling import routes
    from app.repositories import tickets as tickets_repo

    monkeypatch.setattr(routes, "_main", lambda: SimpleNamespace(
        _require_helpdesk_page=AsyncMock(return_value=({"id": 1}, None))))
    monkeypatch.setattr(tickets_repo, "get_ticket", AsyncMock(return_value={"id": 7}))
    reset = AsyncMock()
    monkeypatch.setattr(booking_links, "reset", reset)
    audit = AsyncMock()
    monkeypatch.setattr(routes.audit_service, "log_action", audit)
    flashed = []
    monkeypatch.setattr(routes, "flash_redirect", lambda url, message, kind: flashed.append((url, message, kind)) or "r")
    await routes.reset_booking_link(7, SimpleNamespace())
    reset.assert_awaited_once_with(7)
    assert audit.await_args.kwargs["action"] == "ticket.booking_link_reset"
    assert flashed == [("/admin/tickets/7", "Booking link reset. The old link no longer works.", "success")]


@pytest.mark.asyncio
async def test_reset_route_unknown_ticket_404(monkeypatch):
    from types import SimpleNamespace

    from fastapi import HTTPException

    from app.features.scheduling import routes
    from app.repositories import tickets as tickets_repo

    monkeypatch.setattr(routes, "_main", lambda: SimpleNamespace(
        _require_helpdesk_page=AsyncMock(return_value=({"id": 1}, None))))
    monkeypatch.setattr(tickets_repo, "get_ticket", AsyncMock(return_value=None))
    with pytest.raises(HTTPException) as err:
        await routes.reset_booking_link(7, SimpleNamespace())
    assert err.value.status_code == 404


def test_ticket_templates_follow_the_booking_link():
    customer = Path("app/templates/tickets/detail.html").read_text(encoding="utf-8")
    admin = Path("app/templates/admin/ticket_detail.html").read_text(encoding="utf-8")
    assert "{% if ticket_booking_link_url %}" in customer and "{% if ticket_booking_link_url %}" in admin
    assert "assigned_user.booking_link_url %}" not in customer
    assert "/booking-link/reset" in admin


@pytest.mark.asyncio
async def test_native_enabled(monkeypatch):
    monkeypatch.setattr(scheduling, "load_settings", AsyncMock(return_value=NATIVE))
    assert await booking_links.native_enabled() is True
    monkeypatch.setattr(scheduling, "load_settings", AsyncMock(side_effect=RuntimeError("no db")))
    assert await booking_links.native_enabled() is False


def test_profile_explains_booking_link_unused_in_native_mode():
    profile = Path("app/templates/admin/profile.html").read_text(encoding="utf-8")
    assert "{% if profile_booking_native %}Not used while MyPortal booking is on." in profile


@pytest.mark.asyncio
async def test_ticket_for_hash_returns_the_requester_contact(monkeypatch):
    """The booking page reads and saves the phone number on the ticket's staff contact."""

    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.execute("CREATE TABLE tickets (id INTEGER PRIMARY KEY, ticket_number TEXT, subject TEXT, status TEXT, "
                       "company_id INTEGER, requester_id INTEGER, requester_staff_id INTEGER, "
                       "assigned_user_id INTEGER, booking_token_hash TEXT)")
    connection.execute("INSERT INTO tickets VALUES (7, '1234', 'Printer', 'open', 1, NULL, 42, 3, 'h')")

    async def fetch_one(sql, params=None):
        row = connection.execute(sql.replace("%s", "?"), params or ()).fetchone()
        return dict(row) if row else None

    monkeypatch.setattr(db, "fetch_one", fetch_one)
    ticket = await links_repo.ticket_for_hash("h")
    assert ticket["requester_staff_id"] == 42 and ticket["requester_id"] is None
