"""Access reviews from start to finish: the real SQL and pages, with Microsoft, email and tickets faked."""

import asyncio
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import unquote

import httpx
import pytest
from fastapi import FastAPI

from app.core.database import Database
from app.core.notifications import DEFAULT_NOTIFICATION_EVENTS
from app.features.access_reviews import reviewer_routes, routes
from app.repositories import access_reviews as repo
from app.security.csrf import DEFAULT_EXEMPT_PREFIXES
from app.security.menu_permissions import MENU_PERMISSIONS
from app.services import access_review_sources as sources
from app.services import access_reviews as service
from app.services.m365 import M365Error

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 12, 30, 6, 0)
PAGE = "/access-reviews"

ANN = {"id": "u-ann", "displayName": "Ann Owner", "userPrincipalName": "ann@acme.test", "accountEnabled": True,
       "jobTitle": "Owner", "signInActivity": {"lastSignInDateTime": "2026-12-29T01:02:03Z"}}
BOB = {"id": "u-bob", "displayName": "Bob <b>Leaver</b>", "userPrincipalName": "bob@acme.test", "accountEnabled": True}
OFF = {"id": "u-off", "displayName": "Olly Off", "userPrincipalName": "olly@acme.test", "accountEnabled": False}
GUEST = {"id": "u-gst", "displayName": "Gus Guest", "userPrincipalName": "gus_x.test#EXT#@acme.test", "mail": "gus@x.test",
         "accountEnabled": True}


class Tenant:
    """Microsoft's side."""

    def __init__(self):
        self.users = [BOB, ANN, OFF, GUEST]
        self.groups = [
            {"id": "g-fin", "displayName": "Finance", "groupTypes": ["Unified"], "mailEnabled": True},
            {"id": "g-dyn", "displayName": "All staff", "groupTypes": ["DynamicMembership"]},
            {"id": "g-ad", "displayName": "Admins", "groupTypes": [], "securityEnabled": True, "onPremisesSyncEnabled": True},
            {"id": "g-off", "displayName": "Old", "groupTypes": [], "securityEnabled": True},
            {"id": "g-gone", "displayName": "Deleted", "groupTypes": [], "securityEnabled": True},
        ]
        self.members = {"g-fin": [BOB, GUEST, OFF], "g-ad": [ANN], "g-off": [OFF]}
        self.refused = None

    async def token(self, company_id, *, force_client_credentials=False):
        return "token"

    async def get_all_users(self, company_id, *, force_client_credentials=False):
        return self.users

    async def get_all(self, token, url):
        path = unquote(url).removeprefix(sources.GRAPH)
        if self.refused and self.refused in path:
            raise M365Error("refused", http_status=403)
        if path.startswith("/directoryRoles?"):
            return [{"id": "r1", "displayName": "Global Administrator"}]
        if path.startswith("/directoryRoles/"):
            return [{"id": "u-ann"}]
        if path.startswith("/groups?"):
            return self.groups
        group = path.split("/")[2]
        if group == "g-gone":
            raise M365Error("gone", http_status=404)
        return self.members[group]


@pytest.fixture
def portal(tmp_path, monkeypatch):
    import app.main as main

    db = Database()
    monkeypatch.setattr(db, "_use_sqlite", True)
    monkeypatch.setattr(db, "_get_sqlite_path", lambda: tmp_path / "test.db")
    monkeypatch.setattr(repo, "db", db)

    class Portal:
        now, access, mail_works, ticket_error = NOW, "write", True, None
        user = {"id": 7, "company_id": 1, "is_super_admin": False}

        def __init__(self):
            self.db, self.tenant = db, Tenant()
            self.emails, self.tickets, self.notes, self.audit, self.queued = [], [], [], [], []

        async def drain(self):
            while self.queued:
                await self.queued.pop(0)()

        async def set_up(self, **changes):
            await repo.save_settings(1, {**repo.DEFAULT_SETTINGS, "reviewer_staff_id": 5, **changes}, self.now)

        async def started(self, **changes):
            await self.set_up(**changes)
            review_id = await service.start(1, user_id=7)
            await self.drain()
            return review_id

        async def review(self, review_id):
            return await repo.get_by_id(review_id)

        def code(self):
            return re.search(r">(\d{6})<", self.emails[-1]["html_body"]).group(1)

        async def signed_in(self, review_id):
            """The reviewer's browser, past the code. Returns it with the review's address."""
            client = self.browser()
            base = f"{service.LINK_PATH}/{(await self.review(review_id))['token']}"
            assert (await client.post(base + "/code")).status_code == 303
            await self.drain()
            assert (await client.post(base + "/confirm", data={"code": self.code()})).status_code == 303
            return client, base

        def browser(self):
            app = FastAPI()
            app.include_router(reviewer_routes.router)
            app.include_router(routes.router)
            return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://portal.test")

        def run(self, work):
            async def everything():
                await db.connect()
                try:
                    for statement in (
                        "CREATE TABLE companies (id INTEGER PRIMARY KEY, archived INTEGER)",
                        "CREATE TABLE staff (id INTEGER PRIMARY KEY, company_id INTEGER, first_name TEXT, last_name TEXT, "
                        "email TEXT, job_title TEXT, enabled INTEGER, is_ex_staff INTEGER)",
                        "CREATE TABLE company_m365_credentials (company_id INTEGER)",
                        "CREATE TABLE m365_mailboxes (company_id INTEGER, user_principal_name TEXT, display_name TEXT, mailbox_type TEXT)",
                        "CREATE TABLE m365_mailbox_members (company_id INTEGER, mailbox_email TEXT, member_upn TEXT, member_display_name TEXT)",
                        "CREATE TABLE m365_mailbox_sync_state (company_id INTEGER, category TEXT, last_success_at DATETIME)",
                        "INSERT INTO companies VALUES (1, 0), (2, NULL), (3, 1)",
                        "INSERT INTO company_m365_credentials VALUES (1)",
                        "INSERT INTO staff VALUES (5, 1, 'Ann', 'Owner', 'Ann@acme.test', 'Owner', 1, 0), "
                        "(6, 1, 'Cy', 'Office', 'cy@acme.test', NULL, 1, 0), (8, 1, 'Ex', 'Staff', 'ex@acme.test', NULL, 1, 1), "
                        "(9, 2, 'Other', 'Company', 'o@other.test', NULL, 1, 0)",
                        "INSERT INTO m365_mailboxes VALUES (1, 'info@acme.test', 'Info', 'SharedMailbox'), "
                        "(1, 'ann@acme.test', 'Ann', 'UserMailbox'), (2, 'info@other.test', 'Not theirs', 'SharedMailbox')",
                        "INSERT INTO m365_mailbox_members VALUES (1, 'Info@acme.test', 'bob@acme.test', 'Bob'), "
                        "(1, 'info@acme.test', 'BOB@acme.test', 'Bob'), (1, 'ann@acme.test', 'cy@acme.test', 'Cy'), "
                        "(2, 'info@other.test', 'x@other.test', 'X')",
                        "INSERT INTO m365_mailbox_sync_state VALUES (1, 'direct_permissions', '2026-12-30 05:00:00')",
                    ):
                        await db.execute(statement, ())
                    sql = (ROOT / "migrations/695_access_reviews.sql").read_text()
                    for _ in range(2):  # The migration can be run again.
                        for statement in db._split_sql_statements(sql):
                            await db.execute(db._adapt_sql_for_sqlite(statement), ())
                    return await work()
                finally:
                    await db.disconnect()

            return asyncio.run(everything())

    state = Portal()

    async def send_email(**fields):
        if not state.mail_works:
            return False, None
        state.emails.append(fields)
        return True, None

    async def create_ticket(**fields):
        if state.ticket_error:
            raise RuntimeError(state.ticket_error)
        state.tickets.append(fields)
        return {"id": 100 + len(state.tickets)}

    async def nothing(*args, **kwargs):
        return None

    async def new_status(*args, **kwargs):
        return "open"

    async def emit(**fields):
        state.notes.append(fields)

    async def admins():
        return [7]

    async def company(company_id):
        return {"name": "Acme & Co"}

    async def record(**fields):
        state.audit.append((fields["action"], fields["metadata"]))

    async def authenticated(request):
        return state.user, None

    async def membership(request, user_id, company_id):
        return {"menu_permissions": {routes.PERMISSION: state.access} if state.access else {}}

    async def base_context(request, user, *, extra=None):
        context = await main._build_public_context(request, extra=extra)
        context.update(current_user=user, user=user, is_super_admin=False, csrf_token="token",
                       menu_access={routes.PERMISSION: "read"}, current_path=request.url.path)
        return context

    async def list_staff(company_id, **filters):
        return [dict(row) for row in await db.fetch_all(
            "SELECT * FROM staff WHERE company_id = ? AND enabled = 1 AND is_ex_staff = 0", (company_id,))]

    from app.services import tickets as tickets_service

    settings = type("Settings", (), {"public_base_url": "portal.test", "portal_url": None, "secret_key": "k", "app_name": "MSP"})
    monkeypatch.setattr(service, "get_settings", lambda: settings)
    monkeypatch.setattr(service, "utcnow", lambda: state.now)
    monkeypatch.setattr(service, "local_today", lambda: state.now.date())
    monkeypatch.setattr(service, "queue_background_task", lambda work, **_: state.queued.append(work))
    monkeypatch.setattr(service.email_service, "send_email", send_email)
    monkeypatch.setattr(service.tickets_repo, "find_open_ticket_by_external_reference", nothing)
    monkeypatch.setattr(tickets_service, "create_ticket", create_ticket)
    monkeypatch.setattr(tickets_service, "resolve_status_or_default", new_status)
    monkeypatch.setattr(service.notifications, "emit_notification", emit)
    monkeypatch.setattr(service.users_repo, "list_active_super_admin_ids", admins)
    monkeypatch.setattr(service.company_repo, "get_company_by_id", company)
    monkeypatch.setattr(sources.staff_repo, "list_staff", list_staff)
    monkeypatch.setattr(sources.m365_service, "acquire_access_token", state.tenant.token)
    monkeypatch.setattr(sources.m365_service, "get_all_users", state.tenant.get_all_users)
    monkeypatch.setattr(sources.m365_service, "_graph_get_all", state.tenant.get_all)
    monkeypatch.setattr(routes.audit_service, "record", record)
    monkeypatch.setattr(reviewer_routes.audit_service, "log_action", record)
    monkeypatch.setattr(main, "_require_authenticated_user", authenticated)
    monkeypatch.setattr(main, "_get_effective_company_membership", membership)
    monkeypatch.setattr(main, "_build_base_context", base_context)
    return state


def names(section):
    return [person["name"] for person in section["people"]]


# --------------------------------------------------------------------------- #
# The snapshot
# --------------------------------------------------------------------------- #


def test_the_lists_hold_everyone_with_access(portal):
    async def work():
        review_id = await portal.started()
        lists = await service.lists_with_people(review_id)
        assert [(section["kind"], section["name"]) for section in lists] == [
            ("accounts", "Accounts"), ("group", "Admins"), ("group", "Finance"), ("mailbox", "Info")]
        accounts, admins, finance, mailbox = lists
        # Blocked accounts can't sign in, so nobody is asked about them.
        assert names(accounts) == ["Ann Owner", "Bob <b>Leaver</b>", "Gus Guest"]
        assert accounts["people"][0]["details"] == "Administrator: Global Administrator · Owner"
        assert str(accounts["people"][0]["last_sign_in_at"]) == "2026-12-29 01:02:03"
        assert (accounts["people"][2]["account"], accounts["people"][2]["details"]) == (
            "gus@x.test", "Guest from outside the company")
        assert admins["detail"] == "Security group, synced from Active Directory"
        assert names(finance) == ["Bob <b>Leaver</b>", "Gus Guest"]
        assert names(mailbox) == ["Bob"]  # Once, however their address was written.
        review = await portal.review(review_id)
        assert (review["status"], review["source"]) == ("open", "m365")
        assert review["note"] == "1 group with members chosen by a rule is not included."

    portal.run(work)


def test_groups_and_mailboxes_can_be_left_out(portal):
    async def work():
        review_id = await portal.started(include_groups=False, include_mailboxes=False)
        assert [section["kind"] for section in await repo.list_sections(review_id)] == ["accounts"]

    portal.run(work)


def test_missing_mailbox_access_is_stated(portal):
    async def work():
        await portal.db.execute("UPDATE m365_mailbox_sync_state SET last_success_at = NULL", ())
        review_id = await portal.started(include_groups=False)
        assert [section["kind"] for section in await repo.list_sections(review_id)] == ["accounts"]
        assert "shared mailboxes are not included" in (await portal.review(review_id))["note"]

    portal.run(work)


def test_without_microsoft_365_the_staff_are_listed(portal):
    async def work():
        await portal.db.execute("DELETE FROM company_m365_credentials", ())
        review_id = await portal.started()
        [section] = await service.lists_with_people(review_id)
        assert names(section) == ["Ann Owner", "Cy Office"]

    portal.run(work)


def test_an_unreadable_list_is_retried_then_stops_the_review(portal):
    async def work():
        portal.tenant.refused = "/groups"
        review_id = await portal.started()
        assert (await portal.review(review_id))["status"] == "preparing"
        assert await repo.list_sections(review_id) == [] and portal.emails == [] and portal.notes == []
        await service.tick()  # Too soon to try again.
        assert (await portal.review(review_id))["prepare_attempts"] == 1
        for _ in range(2):
            portal.now += timedelta(minutes=20)
            await service.tick()
        review = await portal.review(review_id)
        assert review["status"] == "failed" and "permission to read users, groups" in review["error"]
        assert len(portal.notes) == 1 and portal.emails == []
        portal.tenant.refused = None
        assert await service.start(1)  # Another can be started.

    portal.run(work)


# --------------------------------------------------------------------------- #
# Starting, reminding, handing over
# --------------------------------------------------------------------------- #


def test_a_due_review_starts_once_and_moves_the_date(portal):
    async def work():
        await portal.set_up(enabled=True, next_on=date(2026, 12, 30))
        await repo.save_settings(3, {**repo.DEFAULT_SETTINGS, "enabled": True, "next_on": date(2026, 12, 1)}, NOW)
        await asyncio.gather(service.tick(), service.tick())
        await portal.drain()
        assert [email["recipients"] for email in portal.emails] == [["ann@acme.test"]]
        body = portal.emails[0]["html_body"]
        assert "https://portal.test/access-reviews/link/" in body and "13 January 2027" in body and "Bob" not in body
        assert (await repo.get_settings(1))["next_on"] == date(2027, 3, 30)
        assert await repo.list_reviews(3) == []  # Archived.
        # Three months later the first was never finished, so it is closed and a new one starts.
        portal.now = datetime(2027, 3, 30, 1, 0)
        await service.tick()
        await portal.drain()
        assert [review["status"] for review in await repo.list_reviews(1)] == ["open", "not_finished"]

    portal.run(work)


def test_the_schedule_keeps_its_day_and_skips_missed_dates():
    assert service.next_date(date(2026, 11, 30), 3, date(2026, 11, 30)) == date(2027, 2, 28)
    assert service.next_date(date(2026, 1, 31), 3, date(2026, 12, 30)) == date(2027, 1, 31)
    assert service.next_date(date(2024, 2, 29), 12, date(2024, 2, 29)) == date(2025, 2, 28)


def test_a_reviewer_who_left_is_not_asked(portal):
    async def work():
        await portal.set_up(enabled=True, next_on=date(2026, 12, 30), reviewer_staff_id=8)
        await service.tick()
        await portal.drain()
        [review] = await repo.list_reviews(1)
        assert review["status"] == "failed" and "Choose someone else" in review["error"]
        assert portal.emails == [] and len(portal.notes) == 1
        for staff_id in (None, 8, 9):  # Nobody, someone who left, and someone at another company.
            await portal.set_up(reviewer_staff_id=staff_id)
            with pytest.raises(service.ReviewError):
                await service.start(1)

    portal.run(work)


def test_one_review_at_a_time(portal):
    async def work():
        await portal.started()
        with pytest.raises(service.ReviewError, match="already has a review"):
            await service.start(1)

    portal.run(work)


def test_reminders_then_overdue(portal):
    async def work():
        review_id = await portal.started()
        for days, emails in ((6, 1), (7, 2), (8, 2), (13, 2), (14, 3), (15, 3), (40, 3)):
            portal.now = NOW + timedelta(days=days)
            await service.tick()
            assert len(portal.emails) == emails, days
        assert portal.emails[1]["subject"].startswith("Reminder: ") and "was due on" in portal.emails[2]["html_body"]
        [note] = portal.notes
        assert "hasn't finished" in note["message"] and note["metadata"]["url"] == f"{PAGE}/{review_id}"
        assert note["event_type"] in DEFAULT_NOTIFICATION_EVENTS

    portal.run(work)


def test_an_email_that_fails_is_sent_later(portal):
    async def work():
        portal.mail_works = False
        review_id = await portal.started()
        assert (await portal.review(review_id))["emailed_at"] is None
        portal.mail_works = True
        portal.now += timedelta(minutes=20)
        await service.tick()
        assert len(portal.emails) == 1 and (await portal.review(review_id))["emailed_at"]

    portal.run(work)


def test_a_reviewer_who_leaves_midway_is_not_reminded(portal):
    async def work():
        review_id = await portal.started()
        client, base = await portal.signed_in(review_id)
        sent = len(portal.emails)
        await portal.db.execute("UPDATE staff SET is_ex_staff = 1 WHERE id = 5", ())
        assert "Bob" not in (await client.get(base)).text  # The open session ends too.
        assert (await client.post(base + "/code")).status_code == 303  # Says nothing, sends nothing.
        for days in (7, 14):
            portal.now = NOW + timedelta(days=days)
            await service.tick()
            await portal.drain()
        assert len(portal.emails) == sent and len(portal.notes) == 1 and "has left" in portal.notes[0]["message"]

    portal.run(work)


def test_handing_over_ends_the_old_link(portal):
    async def work():
        review_id = await portal.started()
        client, base = await portal.signed_in(review_id)
        [first, *_] = await repo.list_sections(review_id)
        await client.post(f"{base}/lists/{first['id']}")
        portal.now += timedelta(days=10)
        await portal.set_up(reviewer_staff_id=6)
        assert (await portal.browser().post(f"{PAGE}/{review_id}/send")).status_code == 303
        assert portal.emails[-1]["recipients"] == ["cy@acme.test"]
        assert (await client.get(base)).status_code == 404
        review = await portal.review(review_id)
        assert service.when(review["due_at"]) == portal.now + service.ANSWER_WITHIN and review["reminders_sent"] == 0
        assert (await repo.list_sections(review_id))[0]["checked_at"]  # Answers so far are kept.

    portal.run(work)


# --------------------------------------------------------------------------- #
# The reviewer's pages
# --------------------------------------------------------------------------- #


def test_the_link_alone_names_nobody(portal):
    async def work():
        review_id = await portal.started()
        client, base = portal.browser(), f"{service.LINK_PATH}/{(await portal.review(review_id))['token']}"
        sections = await repo.list_sections(review_id)
        for path in ("", "?sent=1", f"/lists/{sections[0]['id']}"):
            response = await client.get(base + path)
            assert "Bob" not in response.text and "ann@acme.test" not in response.text and "Finance" not in response.text
        page = await client.get(base)
        assert "Acme &amp; Co" in page.text and page.headers["cache-control"] == "no-store"
        assert page.headers["referrer-policy"] == "no-referrer"
        # Nothing can be saved or finished either.
        await client.post(f"{base}/lists/{sections[0]['id']}")
        await client.post(base + "/finish")
        assert (await repo.list_sections(review_id))[0]["checked_at"] is None
        assert (await client.get(f"{service.LINK_PATH}/nope")).status_code == 404

    portal.run(work)


def test_codes_are_limited_and_used_once(portal):
    async def work():
        review_id = await portal.started()
        client, base = portal.browser(), f"{service.LINK_PATH}/{(await portal.review(review_id))['token']}"
        await client.post(base + "/code")
        await portal.drain()
        code = portal.code()
        wrong = "000000" if code != "000000" else "111111"
        for _ in range(service.MAX_CODE_ATTEMPTS):
            assert "right" in (await client.post(base + "/confirm", data={"code": wrong})).text
        assert (await client.post(base + "/confirm", data={"code": code})).status_code == 400  # Tried too often.
        await client.post(base + "/code")
        await portal.drain()
        code = portal.code()
        portal.now += timedelta(minutes=16)
        assert (await client.post(base + "/confirm", data={"code": code})).status_code == 400  # Too late.
        await client.post(base + "/code")
        await portal.drain()
        code = portal.code()
        good = await client.post(base + "/confirm", data={"code": f" {code[:3]} {code[3:]} "})
        cookie = good.headers["set-cookie"]
        assert good.status_code == 303 and "HttpOnly" in cookie and "Secure" in cookie and f"Path={base}" in cookie
        assert (await portal.browser().post(base + "/confirm", data={"code": code})).status_code == 400  # Used.
        other = portal.browser()
        assert [(await other.post(base + "/code")).status_code for _ in range(3)] == [303, 303, 429]
        portal.now += timedelta(hours=1)
        assert (await other.post(base + "/code")).status_code == 303

    portal.run(work)


def test_a_session_opens_only_its_own_review_and_expires(portal, monkeypatch):
    async def work():
        review_id = await portal.started()
        client, base = await portal.signed_in(review_id)
        review = await portal.review(review_id)
        cookie = client.cookies["access_review"]
        assert await service.is_signed_in(review, cookie)
        assert not await service.is_signed_in({**review, "token": "other"}, cookie)
        expires, signature = cookie.split(".")
        for forged in (None, "", ".", f"{int(expires) + 9}.{signature}", f"{expires}.", "x." + signature, f"{expires}.é"):
            assert not await service.is_signed_in(review, forged)
        monkeypatch.setattr(service, "SESSION_HOURS", -1)
        await portal.db.execute("UPDATE access_reviews SET code_hash = NULL", ())
        client, base = await portal.signed_in(review_id)
        assert "Bob" not in (await client.get(base)).text

    portal.run(work)


def test_the_whole_review(portal):
    async def work():
        review_id = await portal.started()
        client, base = await portal.signed_in(review_id)
        lists = await service.lists_with_people(review_id)
        accounts, admins, finance, mailbox = lists
        overview = (await client.get(base)).text
        assert "0 of 4 checked" in overview and "Finish review" not in overview
        page = (await client.get(f"{base}/lists/{accounts['id']}")).text
        assert "Bob &lt;b&gt;Leaver&lt;/b&gt;" in page and "Last sign-in 29 December 2026" in page
        bob, gus = accounts["people"][1]["id"], finance["people"][1]["id"]
        # A person on another list can't be ticked from this one.
        saved = await client.post(f"{base}/lists/{accounts['id']}", data={"remove": [str(bob), str(gus), "x"]})
        assert saved.headers["location"] == f"{base}/lists/{admins['id']}"
        await client.post(base + "/finish")
        assert (await portal.review(review_id))["status"] == "open"  # Three lists are still unchecked.
        assert "You've asked us to turn off this account" in (await client.get(f"{base}/lists/{finance['id']}")).text
        await client.post(f"{base}/lists/{admins['id']}")
        await client.post(f"{base}/lists/{finance['id']}", data={"remove": str(gus)})
        saved = await client.post(f"{base}/lists/{mailbox['id']}", data={"remove": str(mailbox['people'][0]['id'])})
        assert saved.headers["location"] == f"{base}#finish"
        await client.post(f"{base}/lists/{mailbox['id']}")  # They change their mind.
        assert "2 places" in (await client.get(base)).text
        assert (await client.post(base + "/finish", data={"comment": "Bob left <Friday>"})).status_code == 303
        assert "All done, thank you" in (await portal.browser().get(base)).text
        assert ("access_reviews.finished", portal.audit[-1][1]) == portal.audit[-1]
        await client.post(f"{base}/lists/{accounts['id']}")  # Too late to change anything.
        await portal.drain()
        await service.tick()
        [ticket] = portal.tickets
        assert ticket["subject"] == "Access review: remove access for 2 entries" and ticket["requester_staff_id"] == 5
        for text in ("Turn off these accounts", "bob@acme.test", "Remove from Finance (Microsoft 365 group)", "gus@x.test",
                     "Bob left &lt;Friday&gt;", "Bob &lt;b&gt;Leaver&lt;/b&gt;"):
            assert text in ticket["description"], text
        assert "Info" not in ticket["description"]
        review = await portal.review(review_id)
        assert (review["status"], review["ticket_id"], review["active_company_id"]) == ("completed", 101, None)

    portal.run(work)


def test_nobody_to_remove_opens_no_ticket(portal):
    async def work():
        review_id = await portal.started(include_groups=False, include_mailboxes=False)
        client, base = await portal.signed_in(review_id)
        [section] = await repo.list_sections(review_id)
        await client.post(f"{base}/lists/{section['id']}")
        await client.post(base + "/finish")
        await portal.drain()
        assert portal.tickets == [] and "Everyone keeps their access" in portal.notes[-1]["message"]

    portal.run(work)


def test_a_ticket_that_fails_is_opened_later(portal):
    async def work():
        review_id = await portal.started(include_groups=False, include_mailboxes=False)
        client, base = await portal.signed_in(review_id)
        [section] = await service.lists_with_people(review_id)
        await client.post(f"{base}/lists/{section['id']}", data={"remove": str(section["people"][0]["id"])})
        portal.ticket_error = "down"
        await client.post(base + "/finish")
        await portal.drain()
        assert (await portal.review(review_id))["reported_at"] is None
        portal.ticket_error = None
        portal.now += timedelta(minutes=20)
        await asyncio.gather(service.tick(), service.tick())
        assert len(portal.tickets) == 1 and (await portal.review(review_id))["ticket_id"] == 101

    portal.run(work)


# --------------------------------------------------------------------------- #
# The portal
# --------------------------------------------------------------------------- #


def test_portal_pages(portal):
    async def work():
        staff = portal.browser()
        assert "Set up access reviews" in (await staff.get(PAGE)).text
        await portal.set_up(enabled=True, next_on=date(2027, 1, 15))
        page = (await staff.get(PAGE)).text
        assert "Next review: 15 January 2027" in page and 'id="acr-start-modal"' in page and "ex@acme.test" not in page
        started = await staff.post(f"{PAGE}/start")
        review_page = started.headers["location"].split("?")[0]
        assert "data-acr-preparing" in (await staff.get(review_page)).text
        await portal.drain()
        review = (await repo.list_reviews(1))[0]
        for text in [(await staff.get(path)).text for path in (PAGE, review_page, f"/api{PAGE}", f"/api{review_page}")]:
            assert review["token"] not in text and "code_hash" not in text
        assert 'aria-current="page"' in (await staff.get(PAGE)).text and 'id="acr-start-modal"' not in (await staff.get(PAGE)).text
        client, base = await portal.signed_in(review["id"])
        for section in await service.lists_with_people(review["id"]):
            await client.post(f"{base}/lists/{section['id']}", data={"remove": str(section["people"][0]["id"])})
        first = (await service.lists_with_people(review["id"]))[0]["people"][0]["id"]
        assert (await staff.post(f"{review_page}/people/{first}/done", data={"done": "1"})).status_code == 404  # Still open.
        await client.post(base + "/finish")
        await portal.drain()
        assert (await staff.post(f"{review_page}/people/{first}/done", data={"done": "1"})).status_code == 303
        item = (await staff.get(f"/api{PAGE}")).json()["items"][0]
        assert (item["status_label"], item["removal_count"], item["done_count"]) == ("Finished", 4, 1)
        page = (await staff.get(review_page)).text
        assert "Turn off these accounts" in page and "Bob &lt;b&gt;" in page and "Mark as done" in page
        kept = (await service.lists_with_people(review["id"]))[0]["people"][1]["id"]
        assert (await staff.post(f"{review_page}/people/{kept}/done", data={"done": "1"})).status_code == 404
        pdf = await staff.get(f"{review_page}/report.pdf")
        assert pdf.content.startswith(b"%PDF") and pdf.headers["cache-control"] == "no-store"
        assert (await staff.post(f"{review_page}/cancel")).status_code == 303
        assert (await portal.review(review["id"]))["status"] == "completed"  # Finished reviews can't be cancelled.

    portal.run(work)


def test_cancelling_ends_the_link(portal):
    async def work():
        review_id = await portal.started()
        client, base = await portal.signed_in(review_id)
        assert (await portal.browser().post(f"/api{PAGE}/{review_id}/cancel")).json()["status"] == "cancelled"
        assert (await client.get(base)).status_code == 404
        portal.now += timedelta(days=20)
        await service.tick()
        assert portal.notes == []

    portal.run(work)


def test_settings_are_checked(portal):
    async def work():
        staff, api = portal.browser(), f"/api{PAGE}/settings"
        good = {"enabled": True, "months": 6, "next_on": "2027-01-01", "reviewer_staff_id": 5}
        assert (await staff.get(api)).json()["enabled"] is False
        assert (await staff.put(api, json=good)).status_code == 200
        assert (await staff.get(api)).json()["next_on"] == "2027-01-01"
        for bad in ({"months": 1}, {"next_on": None}, {"next_on": "2026-12-01"}, {"reviewer_staff_id": None},
                    {"reviewer_staff_id": 8}, {"reviewer_staff_id": 9}):
            assert (await staff.put(api, json={**good, **bad})).status_code == 422, bad
        form = {"enabled": "on", "months": "3", "next_on": "2027-02-01", "reviewer_staff_id": "6", "include_groups": "on"}
        assert (await staff.post(f"{PAGE}/settings", data=form)).status_code == 303
        saved = await repo.get_settings(1)
        assert (saved["reviewer_staff_id"], saved["include_groups"], saved["include_mailboxes"]) == (6, True, False)
        await staff.post(f"{PAGE}/settings", data={**form, "reviewer_staff_id": ""})
        assert (await repo.get_settings(1))["reviewer_staff_id"] == 6

    portal.run(work)


def test_access_and_company_scope(portal):
    async def work():
        review_id = await portal.started()
        person = (await repo.list_people(review_id))[0]["id"]
        reads = [("get", PAGE), ("get", f"{PAGE}/{review_id}"), ("get", f"{PAGE}/{review_id}/report.pdf"),
                 ("get", f"/api{PAGE}"), ("get", f"/api{PAGE}/{review_id}"), ("get", f"/api{PAGE}/settings")]
        writes = [("post", f"{PAGE}/settings"), ("post", f"{PAGE}/start"), ("post", f"{PAGE}/{review_id}/cancel"),
                  ("post", f"{PAGE}/{review_id}/send"), ("post", f"{PAGE}/{review_id}/people/{person}/done"),
                  ("post", f"/api{PAGE}"), ("post", f"/api{PAGE}/{review_id}/cancel"), ("post", f"/api{PAGE}/{review_id}/send")]
        staff = portal.browser()

        async def codes(calls):
            return [(await getattr(staff, method)(path)).status_code for method, path in calls]

        portal.access = "read"
        assert await codes(reads) == [200] * 6 and await codes(writes) == [403] * 8
        assert "acr-settings-modal" not in (await staff.get(PAGE)).text
        portal.access = None
        assert await codes(reads) == [403] * 6
        # Another company sees none of it.
        portal.access, portal.user = "write", {**portal.user, "company_id": 2}
        assert (await staff.get(f"/api{PAGE}")).json() == {"items": []}
        assert await codes([reads[1], reads[2], reads[4], writes[2], writes[4], writes[6]]) == [404] * 6
        assert (await portal.review(review_id))["status"] == "open"

    portal.run(work)


def test_registration():
    assert any(permission.key == routes.PERMISSION for permission in MENU_PERMISSIONS)
    assert service.LINK_PATH + "/" in DEFAULT_EXEMPT_PREFIXES and PAGE + "/" not in DEFAULT_EXEMPT_PREFIXES
    assert service.NOTIFICATION_EVENT in DEFAULT_NOTIFICATION_EVENTS
