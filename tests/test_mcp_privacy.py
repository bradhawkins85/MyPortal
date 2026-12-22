"""AI opt-out and per-person limits on the ChatGPT, Ollama and Copilot MCP servers."""

import hashlib
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from app import mcp_server
from app.core.database import Database
from app.services.mcp import access, chatgpt, ollama

pytestmark = pytest.mark.anyio

SECRET = "shared"
TICKETS = {
    1: {"id": 1, "subject": "Mine", "requester_id": 5, "company_id": 7},
    2: {"id": 2, "subject": "Someone else", "requester_id": 6, "company_id": 8},
    3: {"id": 3, "subject": "Opted out", "requester_id": 9, "company_id": 7},
}
REPLIES = [
    {"id": 1, "ticket_id": 1, "author_id": 5, "body": "public"},
    {"id": 2, "ticket_id": 1, "author_id": 1, "body": "internal", "is_internal": 1},
    {"id": 3, "ticket_id": 1, "author_id": 9, "body": "by opted-out person"},
]


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def portal(monkeypatch):
    settings = {
        "shared_secret_hash": hashlib.sha256(SECRET.encode()).hexdigest(),
        "allowed_actions": [*chatgpt.DEFAULT_TOOLS, *ollama.ALL_TOOLS],
        "allow_ticket_updates": True, "allow_ticket_replies": True, "include_internal_replies": True, "system_user_id": 1,
    }
    monkeypatch.setattr(chatgpt.modules_service, "get_module", AsyncMock(return_value={"enabled": True, "settings": settings}))
    monkeypatch.setattr(chatgpt.tickets_service, "emit_ticket_updated_event", AsyncMock())
    repo = chatgpt.tickets_repo

    async def replies(ticket_id, *, include_internal):
        return [r for r in REPLIES if include_internal or not r.get("is_internal")]

    async def created(**values):
        return {"id": 50, **values}

    monkeypatch.setattr(chatgpt.tickets_service, "emit_ticket_replied_event", AsyncMock())
    monkeypatch.setattr(chatgpt.tickets_service, "broadcast_ticket_event", AsyncMock())
    monkeypatch.setattr(chatgpt.tickets_service, "schedule_ticket_ai_refresh", Mock())
    monkeypatch.setattr(repo, "get_ticket", AsyncMock(side_effect=lambda ticket_id: TICKETS.get(ticket_id)))
    monkeypatch.setattr(repo, "list_tickets", AsyncMock(return_value=list(TICKETS.values())))
    monkeypatch.setattr(repo, "list_tickets_for_user", AsyncMock(return_value=[TICKETS[1]]))
    monkeypatch.setattr(repo, "is_ticket_watcher", AsyncMock(return_value=False))
    monkeypatch.setattr(repo, "list_replies", replies)
    monkeypatch.setattr(repo, "list_watchers", AsyncMock(return_value=[]))
    monkeypatch.setattr(repo, "create_reply", AsyncMock(side_effect=created))
    monkeypatch.setattr(repo, "update_ticket", AsyncMock())
    monkeypatch.setattr(access.ai_consent.user_repo, "list_ai_opted_out_user_ids", AsyncMock(side_effect=lambda ids: {9} & set(ids)))


def _signed_in(monkeypatch, *, technician=False, super_admin=False, can_write=True):
    person = access.Principal({"id": 5, "is_super_admin": super_admin}, technician or super_admin, can_write, 77)
    monkeypatch.setattr(access, "authenticate", AsyncMock(return_value=person))


async def _chatgpt(tool, token=SECRET, **arguments):
    body = {"id": 1, "method": "callTool", "params": {"name": tool, "arguments": arguments}}
    return (await chatgpt.handle_rpc_request(body, f"Bearer {token}"))["result"]["content"][0]["data"]


async def _ollama(tool, token=SECRET, **arguments):
    body = {"id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
    return (await ollama.handle_rpc_request(body, f"Bearer {token}"))["result"]["structuredContent"]


SERVERS = [
    pytest.param(_chatgpt, "listTickets", "getTicket", "createTicketReply", "updateTicket", id="chatgpt"),
    pytest.param(_ollama, "list_tickets", "get_ticket", "create_ticket_reply", "update_ticket", id="ollama"),
]
each_server = pytest.mark.parametrize("call,listing,detail,reply,update", SERVERS)
Refused = (chatgpt.ChatGPTMCPError, ollama.OllamaMCPError)


@each_server
async def test_tickets_of_people_who_opted_out_are_never_sent(call, listing, detail, reply, update):
    assert [t["id"] for t in (await call(listing))["tickets"]] == [1, 2]
    for tool, extra in ((detail, {}), (reply, {"body": "x"}), (update, {"status": "open"})):
        with pytest.raises(Refused, match="opted out"):
            await call(tool, ticket_id=3, **extra)
    chatgpt.tickets_repo.create_reply.assert_not_awaited()
    chatgpt.tickets_repo.update_ticket.assert_not_awaited()


@each_server
async def test_replies_by_people_who_opted_out_are_left_out(call, listing, detail, reply, update):
    assert [r["id"] for r in (await call(detail, ticket_id=1))["replies"]] == [1, 2]


@each_server
async def test_customer_token_sees_only_their_tickets_without_internal_notes(monkeypatch, call, listing, detail, reply, update):
    _signed_in(monkeypatch)
    token = access.TOKEN_PREFIX + "abc"
    assert [t["id"] for t in (await call(listing, token, company_id=7))["tickets"]] == [1]
    assert chatgpt.tickets_repo.list_tickets_for_user.await_args.args[0] == 5
    chatgpt.tickets_repo.list_tickets.assert_not_awaited()
    seen = await call(detail, token, ticket_id=1)
    assert [r["body"] for r in seen["replies"]] == ["public"]
    assert seen["watchers"] == []
    with pytest.raises(Refused, match="not found"):
        await call(detail, token, ticket_id=2)
    with pytest.raises(Refused, match="[Tt]echnician"):
        await call(update, token, ticket_id=1, status="open")


@each_server
async def test_replies_are_always_written_as_the_token_owner(monkeypatch, call, listing, detail, reply, update):
    _signed_in(monkeypatch)
    token = access.TOKEN_PREFIX + "abc"
    await call(reply, token, ticket_id=1, body="hi", author_id=1, is_internal=True)
    written = chatgpt.tickets_repo.create_reply.await_args.kwargs
    assert (written["author_id"], written["is_internal"]) == (5, False)


@each_server
async def test_personal_replies_follow_the_portal_rules(monkeypatch, call, listing, detail, reply, update):
    _signed_in(monkeypatch)
    token = access.TOKEN_PREFIX + "abc"
    await call(reply, token, ticket_id=1, body="hi <script>alert(1)</script>")
    assert "script" not in chatgpt.tickets_repo.create_reply.await_args.kwargs["body"]
    replied = chatgpt.tickets_service.emit_ticket_replied_event.await_args.kwargs
    assert (replied["actor_type"], replied["actor"]["id"]) == ("requester", 5)
    # Someone who only watches a ticket may read it but not reply.
    chatgpt.tickets_repo.is_ticket_watcher.return_value = True
    assert (await call(detail, token, ticket_id=2))["ticket"]["id"] == 2
    with pytest.raises(Refused, match="requester"):
        await call(reply, token, ticket_id=2, body="hi")


@each_server
async def test_nobody_can_reply_to_a_billed_ticket(monkeypatch, call, listing, detail, reply, update):
    monkeypatch.setitem(TICKETS, 4, {**TICKETS[1], "id": 4, "xero_invoice_number": "INV-1"})
    with pytest.raises(Refused, match="billed"):
        await call(reply, ticket_id=4, body="hi")


@each_server
async def test_read_only_token_cannot_change_anything(monkeypatch, call, listing, detail, reply, update):
    _signed_in(monkeypatch, technician=True, can_write=False)
    token = access.TOKEN_PREFIX + "abc"
    for tool, extra in ((reply, {"body": "x"}), (update, {"status": "open"})):
        with pytest.raises(Refused, match="read-only"):
            await call(tool, token, ticket_id=1, **extra)
    assert len((await call(listing, token))["tickets"]) == 2


async def test_only_super_admin_tokens_read_logs(monkeypatch):
    _signed_in(monkeypatch, technician=True)
    for tool in ("search_audit_logs", "get_audit_log", "get_application_logs"):
        with pytest.raises(Refused, match="super admin"):
            await _ollama(tool, access.TOKEN_PREFIX + "abc")


@each_server
async def test_unknown_personal_token_is_rejected(monkeypatch, call, listing, detail, reply, update):
    monkeypatch.setattr(access, "authenticate", AsyncMock(return_value=None))
    with pytest.raises(Refused) as error:
        await call(listing, access.TOKEN_PREFIX + "bad")
    assert error.value.status_code == 401


@pytest.fixture
def token_db(monkeypatch):
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.execute("CREATE TABLE users (id INTEGER PRIMARY KEY)")
    sql = Path("migrations/661_mcp_access_tokens.sql").read_text()
    for _ in range(2):
        connection.executescript(Database()._adapt_sql_for_sqlite(sql))

    def run(query, params=()):
        values = tuple(v.isoformat(" ") if isinstance(v, datetime) else v for v in params)
        return connection.execute(query.replace("%s", "?"), values)

    async def fetch_all(query, params=()):
        return [dict(r) for r in run(query, params).fetchall()]

    async def fetch_one(query, params=()):
        return next(iter(await fetch_all(query, params)), None)

    async def execute(query, params=()):
        return run(query, params).rowcount

    async def insert(query, params=()):
        return run(query, params).lastrowid

    for name, function in {"fetch_all": fetch_all, "fetch_one": fetch_one, "execute": execute,
                           "execute_rowcount": execute, "execute_returning_lastrowid": insert}.items():
        monkeypatch.setattr(access.tokens_repo.db, name, function, raising=False)
    user = {"id": 5, "is_super_admin": 0, "is_active": 1, "ai_opt_out": 0}
    monkeypatch.setattr(access.user_repo, "get_user_by_id", AsyncMock(return_value=user))
    monkeypatch.setattr(access.ai_quality_access, "is_technician", AsyncMock(return_value=False))
    return connection, user


async def test_token_life_cycle(token_db):
    connection, _user = token_db
    token, record = await access.issue(5, "Laptop", can_write=False, days=30)
    assert token.startswith(access.TOKEN_PREFIX)
    assert token not in str([tuple(r) for r in connection.execute("SELECT * FROM mcp_access_tokens")])
    person = await access.authenticate(token)
    assert (person.user["id"], person.can_write, person.technician) == (5, False, False)
    assert [t["name"] for t in await access.list_for_user(5)] == ["Laptop"]
    assert not await access.revoke(6, record["id"])  # someone else's
    assert await access.authenticate(token)
    assert await access.revoke(5, record["id"])
    assert await access.authenticate(token) is None
    assert await access.list_for_user(5) == []


async def test_expired_token_and_inactive_or_opted_out_owner_are_refused(token_db):
    connection, user = token_db
    token, record = await access.issue(5, "Laptop", can_write=True, days=30)
    for field, value in (("is_active", 0), ("ai_opt_out", 1)):
        before, user[field] = user[field], value
        assert await access.authenticate(token) is None
        user[field] = before
    assert await access.authenticate(token)
    past = (datetime.now(timezone.utc) - timedelta(days=1)).replace(tzinfo=None).isoformat(" ")
    connection.execute("UPDATE mcp_access_tokens SET expires_at = ?", (past,))
    assert await access.authenticate(token) is None


async def test_number_of_tokens_is_limited(token_db):
    for number in range(access.MAX_TOKENS):
        await access.issue(5, f"t{number}", can_write=False, days=1)
    with pytest.raises(ValueError, match="Remove"):
        await access.issue(5, "one more", can_write=False, days=1)


# --- Copilot WebSocket server ------------------------------------------------


@pytest.fixture
def socket_db(monkeypatch):
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.executescript("""
        CREATE TABLE users (id INTEGER, email TEXT, first_name TEXT, last_name TEXT, company_id INTEGER, is_active INTEGER,
            password_hash TEXT, booking_token_enc TEXT, email_signature TEXT, ai_opt_out INTEGER);
        CREATE TABLE staff (id INTEGER, email TEXT);
        CREATE TABLE tickets (id INTEGER, ticket_number TEXT, company_id INTEGER, requester_id INTEGER, requester_staff_id INTEGER,
            assigned_user_id INTEGER, subject TEXT, description TEXT, status TEXT, priority TEXT, category TEXT, module_slug TEXT,
            external_reference TEXT, created_at TEXT, updated_at TEXT, closed_at TEXT, ai_summary TEXT);
        CREATE TABLE change_log (id INTEGER, guid TEXT, occurred_at_utc TEXT, change_type TEXT, summary TEXT, source_file TEXT);
        INSERT INTO users VALUES (5, 'a@x.test', 'A', 'B', 7, 1, 'HASH', 'BOOKING', 'SIG', 0), (9, 'Out@x.test', 'C', 'D', 7, 1, 'H', 'T', 'S', 1);
        INSERT INTO staff VALUES (30, 'out@x.test');
        INSERT INTO tickets (id, company_id, requester_id, requester_staff_id, assigned_user_id, subject, ai_summary)
            VALUES (1, 7, 5, NULL, 4, 'Mine', 'INTERNAL'), (2, 7, 9, NULL, 4, 'Out', ''), (3, 7, NULL, 30, 4, 'Out staff', '');
        INSERT INTO change_log VALUES (1, 'g', '2026-01-01', 'Fix', 's', 'f');
    """)

    async def fetch_all(query, params=()):
        assert not re.search(r"SELECT \*", query)
        return [dict(r) for r in connection.execute(query.replace("%s", "?"), params).fetchall()]

    async def fetch_one(query, params=()):
        return next(iter(await fetch_all(query, params)), None)

    monkeypatch.setattr(mcp_server.db, "fetch_all", fetch_all)
    monkeypatch.setattr(mcp_server.db, "fetch_one", fetch_one)


async def _ws(model, action="list", **params):
    return await mcp_server._process_request({"id": 1, "action": action, "model": model, "params": params})


async def test_socket_returns_only_listed_columns(socket_db):
    text = str(await _ws("users")) + str(await _ws("tickets")) + str(await _ws("users", "get", id=5))
    assert "a@x.test" in text
    for hidden in ("HASH", "BOOKING", "SIG", "INTERNAL", "ai_opt_out"):
        assert hidden not in text


async def test_socket_leaves_out_people_who_opted_out(socket_db):
    assert [t["id"] for t in (await _ws("tickets"))["data"]] == [1]
    assert [u["id"] for u in (await _ws("users"))["data"]] == [5]
    for model, record_id in (("tickets", 2), ("tickets", 3), ("users", 9)):
        assert (await _ws(model, "get", id=record_id))["status"] == "error"


@pytest.mark.parametrize("model,filters", [
    ("tickets", {"assigned_to": 4}), ("tickets", {"requester_email": "a@x.test"}), ("tickets", {"company_id": 7, "assigned_to": 4}),
    ("users", {"is_active": 1}), ("change_log", {"occurred_at": "2026-01-01"}),
])
async def test_every_documented_filter_works(socket_db, model, filters):
    result = await _ws(model, filters=filters)
    assert result["status"] == "ok" and result["count"] == 1


async def test_socket_errors_do_not_describe_the_database(monkeypatch):
    monkeypatch.setattr(mcp_server.db, "fetch_all", AsyncMock(side_effect=RuntimeError("no such column: secret_thing")))
    assert "secret_thing" not in str(await _ws("users"))


# --- Profile card ------------------------------------------------------------


def _profile_html(**values):
    from tests.test_design_standard_redesigns import _render_profile

    return _render_profile(**values)


def test_profile_offers_tokens_only_when_a_server_is_on():
    assert "profile-mcp-title" not in _profile_html(profile_mcp_enabled=False)
    html = _profile_html(profile_mcp_enabled=True, profile_mcp_tokens=[{
        "id": 3, "name": "Laptop <b>", "token_hint": "wxyz", "can_write": 0, "expired": False,
        "expires_at": datetime(2027, 1, 2), "last_used_at": None, "created_at": datetime(2026, 1, 2)}])
    assert "Laptop &lt;b&gt;" in html and "Read-only" in html and "wxyz" in html
    assert 'action="/admin/profile/mcp-tokens/3/delete"' in html
    assert 'id="profile-mcp-modal"' in html


def test_new_token_is_shown_once_with_a_warning():
    html = _profile_html(profile_mcp_enabled=True, profile_mcp_tokens=[], profile_new_mcp_token="mpmcp_value")
    assert "mpmcp_value" in html and "only shown once" in html


@pytest.fixture
def profile_routes(monkeypatch):
    from types import SimpleNamespace

    from app import main

    user = {"id": 5, "email": "a@x.test"}
    monkeypatch.setattr(main, "_require_authenticated_user", AsyncMock(return_value=(user, None)))
    monkeypatch.setattr(main, "_mcp_available", AsyncMock(return_value=True))
    monkeypatch.setattr(main, "admin_profile_page", AsyncMock(return_value="page"))
    monkeypatch.setattr(main.audit_service, "log_action", AsyncMock())
    monkeypatch.setattr(access, "issue", AsyncMock(return_value=("mpmcp_x", {"id": 4, "name": "Laptop"})))
    session = SimpleNamespace(impersonator_user_id=None)
    form = {"name": "Laptop", "days": "90", "access": "read"}
    request = SimpleNamespace(state=SimpleNamespace(session=session), form=AsyncMock(return_value=form))
    return main, request, session, form


async def test_creating_a_token_shows_it_and_records_who_did_it(profile_routes):
    main, request, _session, _form = profile_routes
    assert await main.profile_mcp_token_create(request) == "page"
    assert request.state.profile_new_mcp_token == "mpmcp_x"
    access.issue.assert_awaited_once_with(5, "Laptop", can_write=False, days=90)
    logged = main.audit_service.log_action.await_args.kwargs
    assert "mpmcp_x" not in str({key: value for key, value in logged.items() if key != "request"})


async def test_admins_cannot_create_a_token_while_impersonating(profile_routes):
    main, request, session, _form = profile_routes
    session.impersonator_user_id = 1
    response = await main.profile_mcp_token_create(request)
    assert response.status_code == 303
    access.issue.assert_not_awaited()


async def test_bad_token_details_are_explained(profile_routes):
    main, request, _session, form = profile_routes
    form["days"] = "abc"
    assert (await main.profile_mcp_token_create(request)).status_code == 303
    access.issue.assert_not_awaited()
