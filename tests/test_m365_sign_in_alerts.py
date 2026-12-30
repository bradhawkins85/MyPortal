"""Microsoft 365 sign-in alerts: reading the logs, storing alerts and reporting them."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import unquote

import pytest

from app.core.database import Database
from app.core.notifications import DEFAULT_NOTIFICATION_EVENTS
from app.repositories import m365_sign_in_alerts as repo
from app.services import m365_sign_in_alerts as service
from app.services import m365_sign_in_rules as rules
from app.services.m365 import M365Error

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 12, 30, 6, 0)
OUTSIDE = {"id": "r1", "displayName": "x", "isEnabled": True,
           "actions": {"forwardTo": [{"emailAddress": {"address": "thief@evil.test"}}]}}


def sign_in(user, country, at, code=0, ip="203.0.113.5"):
    return {"createdDateTime": at.isoformat() + "Z", "userId": user, "userDisplayName": user.title(),
            "userPrincipalName": f"{user}@example.com", "status": {"errorCode": code}, "ipAddress": ip,
            "location": {"countryOrRegion": country}}


def role_change(user, at):
    return {"activityDisplayName": "Add member to role", "result": "success", "activityDateTime": at.isoformat() + "Z",
            "targetResources": [{"type": "User", "id": user, "userPrincipalName": f"{user}@example.com"}]}


class Tenant:
    """Microsoft's side: what each log holds, and what is refused."""

    def __init__(self):
        self.sign_ins, self.changes, self.risky, self.mailboxes = [], [], [], []
        self.rules, self.methods, self.refused, self.asked = {}, {}, {}, []
        self.signed_out = False

    async def token(self, company_id, *, force_client_credentials=False):
        if self.signed_out:
            raise M365Error("no")
        return "token"

    async def get(self, token, url):
        url = unquote(url)
        self.asked.append(url)
        path = url.removeprefix(service.GRAPH)
        for part, status in self.refused.items():
            if part in path:
                raise M365Error("refused", http_status=status)
        if path.startswith("/users?"):
            return {"value": [{"id": user, "displayName": user.title(), "userPrincipalName": f"{user}@example.com",
                               "mail": f"{user}@example.com", "accountEnabled": True} for user in self.rules]}
        if path.startswith("/domains"):
            return {"value": [{"id": "example.com", "isVerified": True}]}
        if "/authentication/methods" in path:
            return {"value": self.methods.get(path.split("/")[2], [])}
        log = self.sign_ins if "/signIns" in path else self.changes if "/directoryAudits" in path else (
            self.risky if "'atRisk'" in path else [])
        if " ge " in path:
            since = path.split(" ge ")[1].rstrip("Z")
            log = [row for row in log if (row.get("createdDateTime") or row.get("activityDateTime")) >= since]
        return {"value": log}

    async def get_all(self, token, url):
        return (await self.get(token, url))["value"]

    async def batch(self, token, requests):
        users = [request["url"].split("/")[2] for request in requests]
        return [(200, {"value": self.rules[user]}, None) if isinstance(self.rules[user], list)
                else (self.rules[user], None, "error") for user in users]

    async def exchange_token(self, company_id):
        return "exo", "tenant"

    async def exchange(self, token, tenant_id, command, parameters):
        return {"value": self.mailboxes}


@pytest.fixture
def portal(tmp_path, monkeypatch):
    """The real SQL and migration on SQLite. Microsoft, tickets and notifications are faked."""
    db = Database()
    monkeypatch.setattr(db, "_use_sqlite", True)
    monkeypatch.setattr(db, "_get_sqlite_path", lambda: tmp_path / "test.db")
    monkeypatch.setattr(repo, "db", db)
    monkeypatch.setattr(service, "db", db)
    tenant = Tenant()
    monkeypatch.setattr(service.m365_service, "acquire_access_token", tenant.token)
    monkeypatch.setattr(service.m365_service, "_graph_get", tenant.get)
    monkeypatch.setattr(service.m365_service, "_graph_get_all", tenant.get_all)
    monkeypatch.setattr(service.m365_service, "_acquire_exo_access_token", tenant.exchange_token)
    monkeypatch.setattr(service.m365_service, "_exo_invoke_command", tenant.exchange)
    monkeypatch.setattr(service.graph_batches, "_run_batched", tenant.batch)

    class Portal:
        now, tickets, replies, notes, open_ticket, ticket_error = NOW, [], [], [], None, None
        logs = tenant

        async def check(self, after=timedelta(minutes=15), **options):
            self.now += after
            return await service.check_company(1, **options)

        async def alerts(self):
            return await repo.list_alerts(1, reviewed=False)

        def run(self, work):
            async def main():
                await db.connect()
                try:
                    await db.execute("CREATE TABLE companies (id INTEGER PRIMARY KEY, archived INTEGER)", ())
                    await db.execute("CREATE TABLE company_m365_credentials (company_id INTEGER)", ())
                    await db.execute("CREATE TABLE company_email_domains (company_id INTEGER, domain TEXT)", ())
                    await db.execute("INSERT INTO companies VALUES (1, 0), (2, 1), (3, NULL), (4, 0)", ())
                    await db.execute("INSERT INTO company_m365_credentials VALUES (1), (2), (3)", ())
                    await db.execute("INSERT INTO company_email_domains VALUES (1, 'partner.test')", ())
                    sql = (ROOT / "migrations/691_m365_sign_in_alerts.sql").read_text()
                    for statement in db._split_sql_statements(sql):
                        await db.execute(db._adapt_sql_for_sqlite(statement), ())
                    return await work()
                finally:
                    await db.disconnect()

            return asyncio.run(main())

    state = Portal()
    state.tickets, state.replies, state.notes = [], [], []

    async def create_ticket(**fields):
        if state.ticket_error:
            raise RuntimeError(state.ticket_error)
        state.tickets.append(fields)
        return {"id": 100 + len(state.tickets)}

    async def find_open(reference):
        return state.open_ticket

    async def create_reply(**fields):
        state.replies.append(fields)

    async def emit(**fields):
        state.notes.append(fields)

    async def admins():
        return [7]

    async def company(company_id):
        return {"name": "Acme"}

    from app.services import tickets as tickets_service

    monkeypatch.setattr(service, "_utcnow", lambda: state.now)
    monkeypatch.setattr(tickets_service, "create_ticket", create_ticket)
    monkeypatch.setattr(service.tickets_repo, "find_open_ticket_by_external_reference", find_open)
    monkeypatch.setattr(service.tickets_repo, "create_reply", create_reply)
    monkeypatch.setattr(service.notifications, "emit_notification", emit)
    monkeypatch.setattr(service.users_repo, "list_active_super_admin_ids", admins)
    monkeypatch.setattr(service.companies_repo, "get_company_by_id", company)
    return state


def test_a_new_country_opens_one_ticket(portal):
    portal.logs.sign_ins = [sign_in("ann", "AU", NOW - timedelta(days=1))]

    async def work():
        await portal.check(timedelta(0))
        assert (portal.tickets, portal.notes, await portal.alerts()) == ([], [], [])
        portal.logs.sign_ins.append(sign_in("ann", "NG", NOW + timedelta(minutes=5)))
        await portal.check()
        await portal.check()
        return await portal.alerts()

    alerts = portal.run(work)
    assert [(alert["summary"], alert["ticket_id"], alert["user_name"]) for alert in alerts] == [
        ("Signed in from Nigeria for the first time.", 101, "Ann")]
    ticket, = portal.tickets
    assert ticket["subject"] == "Microsoft 365 sign-in alert: Ann (ann@example.com)"
    assert ticket["external_reference"] == "m365-sign-in:1:ann" and ticket["company_id"] == 1
    assert "- Signed in from Nigeria for the first time. Where: Nigeria; IP address: 203.0.113.5. (30 Dec 2026 06:05 UTC)" in ticket["description"]
    assert portal.notes == []


def test_events_logged_late_are_still_found(portal):
    async def work():
        await portal.check(timedelta(0))
        portal.logs.changes = [role_change("ann", NOW - timedelta(minutes=90))]
        await portal.check()

    portal.run(work)
    assert len(portal.tickets) == 1


def test_the_first_check_opens_no_tickets(portal):
    portal.logs.rules = {"ann": [OUTSIDE]}
    portal.logs.changes = [role_change("bob", NOW - timedelta(days=2))]

    async def work():
        await portal.check(timedelta(0))
        await portal.check()
        return await portal.alerts()

    alerts = portal.run(work)
    assert {alert["kind"] for alert in alerts} == {rules.NEW_ADMIN, rules.FORWARDING}
    assert portal.tickets == [] and len(portal.notes) == 1
    assert "found 2 things to review" in portal.notes[0]["message"]
    assert portal.notes[0]["metadata"]["url"] == "/m365/sign-in-alerts?company=1"


def test_a_log_that_is_refused_does_not_hide_the_others(portal):
    portal.logs.refused = {"signIns": 403, "riskyUsers": 500}

    async def work():
        await portal.check(timedelta(0))
        checks = await repo.list_checks(1)
        portal.logs.changes = [role_change("ann", NOW)]
        portal.logs.asked.clear()
        await portal.check()
        return checks

    checks = portal.run(work)
    assert {source: check["state"] for source, check in checks.items()} == {
        "sign_ins": "blocked", "changes": "ok", "risk": "failed", "inbox_rules": "ok", "mailbox_forwarding": "ok"}
    assert len(portal.tickets) == 1
    assert not any("signIns" in url for url in portal.logs.asked)  # retried daily, not every 15 minutes


def test_a_log_that_becomes_readable_starts_quietly(portal):
    portal.logs.refused = {"signIns": 403}
    portal.logs.sign_ins = [sign_in("ann", "NG", NOW)]

    async def work():
        await portal.check(timedelta(0))
        portal.logs.refused = {}
        await portal.check(timedelta(hours=24))
        return await repo.known_countries(1)

    assert set(portal.run(work)["ann"]) == {"NG"}
    assert portal.tickets == []


def test_a_failed_read_is_repeated_from_the_same_point(portal):
    async def work():
        await portal.check(timedelta(0))
        portal.logs.changes = [role_change("ann", NOW + timedelta(minutes=1))]
        portal.logs.refused = {"directoryAudits": 500}
        for _ in range(20):
            await portal.check()
        portal.logs.refused = {}
        await portal.check()

    portal.run(work)
    assert len(portal.tickets) == 1


def test_lost_connection_is_recorded(portal):
    portal.logs.signed_out = True

    async def work():
        await portal.check(timedelta(0))
        return await repo.list_checks(1)

    assert {check["state"] for check in portal.run(work).values()} == {"disconnected"}


def test_only_the_last_mfa_method_matters(portal):
    phone = {"@odata.type": "#microsoft.graph.phoneAuthenticationMethod"}
    password = {"@odata.type": "#microsoft.graph.passwordAuthenticationMethod"}
    portal.logs.methods = {"ann": [password, phone], "bob": [password]}

    async def work():
        await portal.check(timedelta(0))
        portal.logs.changes = [
            {**role_change(user, NOW), "activityDisplayName": "User deleted security info"} for user in ("ann", "bob")]
        await portal.check()
        portal.logs.refused = {"/authentication/methods": 403}
        portal.logs.changes = [{**role_change("cat", NOW), "activityDisplayName": "Admin deleted security info"}]
        await portal.check()
        return {alert["user_id"]: alert["summary"] for alert in await portal.alerts()}

    found = portal.run(work)
    assert set(found) == {"bob", "cat"} and "couldn't check" in found["cat"]


# ----------------------------------------------------------------- forwarding


def test_forwarding_put_back_raises_a_new_alert(portal):
    six_hours = timedelta(hours=6)
    portal.logs.rules = {"ann": [], "bob": 404, "cat": 503}
    portal.logs.mailboxes = []
    mailbox = {"UserPrincipalName": "bob@example.com", "ForwardingSmtpAddress": "smtp:thief@evil.test"}

    async def work():
        await portal.check(timedelta(0))
        portal.logs.rules["ann"], portal.logs.mailboxes = [OUTSIDE], [mailbox]
        await portal.check(six_hours)
        await portal.check(six_hours)
        first = len(portal.tickets), len(await portal.alerts())
        portal.logs.rules["ann"] = 503  # couldn't be read, so nothing is known to have gone
        await portal.check(six_hours)
        unread = [alert["ended_at"] for alert in await portal.alerts()]
        portal.logs.rules["ann"], portal.logs.mailboxes = [], []
        await portal.check(six_hours)
        ended = [bool(alert["ended_at"]) for alert in await portal.alerts()]
        portal.logs.rules["ann"], portal.logs.mailboxes = [OUTSIDE], [mailbox]
        await portal.check(six_hours)
        return first, unread, ended, len(await portal.alerts())

    assert portal.run(work) == ((2, 2), [None, None], [True, True], 4)


def test_forwarding_inside_the_company_is_ignored(portal):
    inside = {**OUTSIDE, "actions": {"redirectTo": [{"emailAddress": {"address": "bob@partner.test"}}]}}
    portal.logs.rules = {"ann": [inside]}
    assert portal.run(lambda: _checked(portal)) == []


async def _checked(portal):
    await portal.check(timedelta(0))
    return await portal.alerts()


def test_no_readable_mailbox_means_no_permission(portal):
    portal.logs.rules = {"ann": 403, "bob": 403}

    async def work():
        await portal.check(timedelta(0))
        return (await repo.list_checks(1))["inbox_rules"]["state"]

    assert portal.run(work) == "blocked"


# ------------------------------------------------------------------ reporting


def _admins(portal, count):
    async def work():
        await portal.check(timedelta(0))
        portal.logs.changes = [role_change(f"user{number}", NOW) for number in range(count)]
        await portal.check()
        return await portal.alerts()

    return portal.run(work)


def test_many_people_share_one_ticket(portal):
    alerts = _admins(portal, 6)
    ticket, = portal.tickets
    assert ticket["subject"] == "Microsoft 365 sign-in alerts for 6 people"
    assert {alert["ticket_id"] for alert in alerts} == {101}


def test_an_open_ticket_gets_a_note(portal):
    portal.open_ticket = {"id": 55}
    alerts = _admins(portal, 1)
    assert portal.tickets == [] and alerts[0]["ticket_id"] == 55
    assert portal.replies[0]["is_internal"] and "administrator role" in portal.replies[0]["body"]


@pytest.mark.parametrize("off", [True, False])
def test_admins_are_told_when_there_is_no_ticket(portal, off):
    portal.ticket_error = None if off else "tickets are down"

    async def work():
        await repo.save_settings(1, enabled=True, open_tickets=not off, expected_countries=[], now=NOW)
        await portal.check(timedelta(0))
        portal.logs.changes = [role_change("ann", NOW)]
        await portal.check()
        await portal.check()

    portal.run(work)
    note, = portal.notes
    assert note["message"] == "ann@example.com at Acme: Given an administrator role."
    assert note["event_type"] in DEFAULT_NOTIFICATION_EVENTS
    assert note["metadata"]["url"] == "/m365/sign-in-alerts?company=1"


def test_an_alert_stored_before_a_crash_is_still_reported(portal, monkeypatch):
    async def work():
        await portal.check(timedelta(0))
        portal.logs.changes = [role_change("ann", NOW)]
        report = service._report
        monkeypatch.setattr(service, "_report", lambda *args: (_ for _ in ()).throw(RuntimeError("stopped")))
        with pytest.raises(RuntimeError):
            await portal.check()
        monkeypatch.setattr(service, "_report", report)
        await portal.check(timedelta(minutes=1))

    portal.run(work)
    assert len(portal.tickets) == 1


# ------------------------------------------------------------------- settings


def test_settings_and_which_companies_are_checked(portal):
    async def work():
        watched = [await repo.list_watched_companies()]
        await repo.save_settings(3, enabled=False, open_tickets=False, expected_countries=["NZ", "AU"], now=NOW)
        watched.append(await repo.list_watched_companies())
        await repo.save_settings(1, enabled=False, open_tickets=True, expected_countries=[], now=NOW)
        return watched, await repo.get_settings(3), await repo.get_settings(4), await portal.check(timedelta(0), force=True)

    watched, saved, default, checked = portal.run(work)
    assert watched == [[1, 3], [1]]
    assert saved == {"enabled": False, "open_tickets": False, "expected_countries": ["AU", "NZ"]}
    assert default == {"enabled": True, "open_tickets": True, "expected_countries": []}
    assert checked is False and portal.logs.asked == []


def test_reviewing_is_scoped_to_the_company_and_old_data_is_deleted(portal):
    portal.logs.sign_ins = [sign_in("ann", "AU", NOW)]
    portal.logs.changes = [role_change("ann", NOW)]

    async def work():
        await portal.check(timedelta(0))
        alert_id = (await portal.alerts())[0]["id"]
        other = await repo.set_reviewed(2, alert_id, user_id=9, now=NOW)
        name = await repo.set_reviewed(1, alert_id, user_id=9, now=NOW)
        reviewed = len(await repo.list_alerts(1, reviewed=True)), len(await portal.alerts())
        await repo.set_reviewed(1, alert_id, user_id=9, now=None)
        reopened = await portal.alerts()
        await repo.prune(alerts_before=NOW + timedelta(days=1), countries_before=NOW + timedelta(days=1))
        return other, name, reviewed, reopened[0]["reviewed_by"], await portal.alerts(), await repo.known_countries(1)

    assert portal.run(work) == (None, "ann@example.com", (1, 0), None, [], {})


def test_a_company_already_being_checked_is_left_alone(portal, monkeypatch):
    @asynccontextmanager
    async def busy(name, timeout):
        yield False

    async def work():
        monkeypatch.setattr(service.db, "acquire_lock", busy)
        return await portal.check(timedelta(0))

    assert portal.run(work) is False and portal.logs.asked == []


def test_one_company_failing_does_not_stop_the_rest(portal, monkeypatch):
    async def check_company(company_id):
        if company_id == 1:
            raise RuntimeError("broken")
        return True

    monkeypatch.setattr(service, "check_company", check_company)
    assert portal.run(service.run_due_checks) == 1
