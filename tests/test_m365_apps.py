"""Microsoft 365 apps: reading tenants, and reporting new and listed apps."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from app.core.database import Database
from app.core.notifications import DEFAULT_NOTIFICATION_EVENTS
from app.repositories import m365_apps as repo
from app.services import m365_apps as service
from app.services.m365 import M365Error
from app.services.reporting import substitute_query_context, uses_company_context, validate_select_query
from app.services.reporting_secrets import SENSITIVE_COLUMN_PATTERN

ROOT = Path(__file__).resolve().parent.parent
MIGRATION = ROOT / "migrations/707_m365_apps.sql"
NOW = datetime(2027, 1, 2, 6, 0)
HOUR = timedelta(hours=1)
TENANT, OTHER_TENANT = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"
BAD_ID = "99999999-9999-9999-9999-999999999999"


def graph_app(name, *, app_id=None, owner=OTHER_TENANT, object_id=None, **changes):
    return {"id": object_id or f"obj-{name}", "appId": app_id or f"app-{name}", "displayName": name,
            "appOwnerOrganizationId": owner, "servicePrincipalType": "Application", "accountEnabled": True,
            "verifiedPublisher": {}, "disabledByMicrosoftStatus": None, **changes}


@pytest.fixture
def portal(tmp_path, monkeypatch):
    """The real SQL and migration on SQLite. Microsoft, tickets and notifications are faked."""
    db = Database()
    monkeypatch.setattr(db, "_use_sqlite", True)
    monkeypatch.setattr(db, "_get_sqlite_path", lambda: tmp_path / "test.db")
    monkeypatch.setattr(repo, "db", db)
    monkeypatch.setattr(service, "db", db)

    class Portal:
        now = NOW

        def __init__(self):
            self.db = db
            self.apps = {1: [graph_app("Mail Sync")], 3: [graph_app("Mail Sync")]}
            self.tenants = {1: TENANT, 3: OTHER_TENANT}
            self.tickets, self.replies, self.notes, self.asked = [], [], [], []
            self.open_tickets, self.ticket_error, self.error, self.signed_out = {}, False, None, False

        async def check(self, after=HOUR, company_id=1, **options):
            self.now += after
            return await service.check_company(company_id, **options)

        async def list(self, match_type, value, reason=None):
            entry_id = await repo.add_entry(match_type, value, reason, created_by=7, now=self.now)
            await service.report_all_companies()
            return entry_id

        def run(self, work):
            async def main():
                await db.connect()
                try:
                    await db.execute("CREATE TABLE companies (id INTEGER PRIMARY KEY, name TEXT, archived INTEGER)", ())
                    await db.execute("CREATE TABLE company_m365_credentials (company_id INTEGER)", ())
                    await db.execute(
                        "CREATE TABLE reporting_queries (slug TEXT UNIQUE, name TEXT, description TEXT, category TEXT, "
                        "sql_query TEXT, is_system INTEGER)", ())
                    await db.execute("INSERT INTO companies VALUES (1, 'Acme', 0), (2, 'Old', 1), (3, 'Beta', NULL)", ())
                    await db.execute("INSERT INTO company_m365_credentials VALUES (1), (2), (3)", ())
                    for _ in range(2):  # running it again changes nothing
                        for statement in db._split_sql_statements(MIGRATION.read_text()):
                            sql = db._adapt_sql_for_sqlite(statement).replace("INSERT IGNORE", "INSERT OR IGNORE")
                            await db.execute(sql, ())
                    return await work()
                finally:
                    await db.disconnect()

            return asyncio.run(main())

    state = Portal()

    async def token(company_id, *, force_client_credentials=False):
        if state.signed_out:
            raise M365Error("no")
        return company_id

    async def get_all(token, url):
        state.asked.append(url)
        if state.error:
            raise state.error
        return state.apps[token]

    async def csp_tenant(company_id):
        return state.tenants[company_id]

    async def create_ticket(**fields):
        if state.ticket_error:
            raise RuntimeError("tickets are down")
        state.tickets.append(fields)
        ticket_id = 100 + len(state.tickets)
        state.open_tickets[fields["external_reference"]] = {"id": ticket_id}
        return {"id": ticket_id}

    async def find_open(reference):
        return state.open_tickets.get(reference)

    async def create_reply(**fields):
        state.replies.append(fields)

    async def emit(**fields):
        state.notes.append(fields)

    async def admins():
        return [7]

    async def company(company_id):
        return {"name": {1: "Acme", 3: "Beta"}[company_id]}

    from app.services import tickets as tickets_service

    monkeypatch.setattr(service, "_utcnow", lambda: state.now)
    monkeypatch.setattr(service.m365_service, "acquire_access_token", token)
    monkeypatch.setattr(service.m365_service, "_graph_get_all", get_all)
    monkeypatch.setattr(service.companies_repo, "get_company_csp_tenant_id", csp_tenant)
    monkeypatch.setattr(service.companies_repo, "get_company_by_id", company)
    monkeypatch.setattr(tickets_service, "create_ticket", create_ticket)
    monkeypatch.setattr(service.tickets_repo, "find_open_ticket_by_external_reference", find_open)
    monkeypatch.setattr(service.tickets_repo, "create_reply", create_reply)
    monkeypatch.setattr(service.notifications, "emit_notification", emit)
    monkeypatch.setattr(service.users_repo, "list_active_super_admin_ids", admins)
    return state


# ------------------------------------------------------------------- new apps


def test_the_first_check_is_quiet_and_a_new_app_opens_one_ticket(portal):
    async def work():
        await portal.check(timedelta(0))
        assert portal.tickets == [] and portal.notes == []
        portal.apps[1].append(graph_app("Invoice\nHelper", app_id=BAD_ID.upper(),
                                        verifiedPublisher={"displayName": "Helper Ltd"}))
        await portal.check()
        await portal.check()
        return await repo.list_apps(1)

    apps = {app["name"]: app for app in portal.run(work)}
    ticket, = portal.tickets
    assert ticket["subject"] == "New Microsoft 365 app: Invoice Helper"
    assert ticket["company_id"] == 1 and ticket["priority"] == "normal"
    assert ticket["external_reference"] == f"m365-new-app:1:{BAD_ID}"
    assert f"- App ID: {BAD_ID}" in ticket["description"] and "- Verified publisher: Helper Ltd" in ticket["description"]
    assert apps["Invoice Helper"]["ticket_id"] == 101 and not apps["Invoice Helper"]["already_there"]
    assert apps["Mail Sync"]["already_there"] and apps["Mail Sync"]["ticket_id"] is None


def test_microsofts_own_apps_and_azure_identities_are_not_new(portal):
    async def work():
        await portal.check(timedelta(0))
        portal.apps[1] += [
            graph_app("Teams", owner=next(iter(service.MICROSOFT_TENANTS)).upper()),
            graph_app("vm-1", owner=None, servicePrincipalType="ManagedIdentity"),
            graph_app("Our script", owner=TENANT), graph_app("Old thing", owner=None),
        ]
        await portal.check()
        return {app["name"]: app["origin"] for app in await repo.list_apps(1)}

    assert portal.run(work) == {"Mail Sync": "external", "Teams": "microsoft", "vm-1": "managed_identity",
                                "Our script": "own", "Old thing": "unknown"}
    assert sorted(ticket["subject"] for ticket in portal.tickets) == [
        "New Microsoft 365 app: Old thing", "New Microsoft 365 app: Our script"]


@pytest.mark.parametrize("setting,error,notes", [("notify", False, 1), ("off", False, 0), ("ticket", True, 1)])
def test_who_is_told_without_a_ticket(portal, setting, error, notes):
    async def work():
        portal.ticket_error = error
        await repo.save_new_apps_setting(1, "ticket", NOW)
        await repo.save_new_apps_setting(1, setting, NOW)
        await portal.check(timedelta(0))
        portal.apps[1].append(graph_app("Extra"))
        await portal.check()
        await portal.check()

    portal.run(work)
    assert portal.tickets == [] and len(portal.notes) == notes
    for note in portal.notes:
        assert note["message"] == "New Microsoft 365 app at Acme: Extra."
        assert note["event_type"] in DEFAULT_NOTIFICATION_EVENTS
        assert note["metadata"]["url"] == "/m365/apps?company=1"


def test_many_new_apps_share_a_ticket(portal):
    async def work():
        await portal.check(timedelta(0))
        portal.apps[1] += [graph_app(f"App {number}") for number in range(6)]
        await portal.check()

    portal.run(work)
    ticket, = portal.tickets
    assert ticket["subject"] == "6 new Microsoft 365 apps"


def test_an_app_that_goes_and_comes_back_is_new_again(portal):
    extra = graph_app("Extra")

    async def work():
        portal.apps[1].append(extra)
        await portal.check(timedelta(0))
        portal.apps[1].remove(extra)
        await portal.check()
        gone = [app["name"] for app in await repo.list_apps(1)]
        portal.apps[1].append({**extra, "displayName": "Extra 2", "accountEnabled": False})
        await portal.check()
        return gone, await repo.list_apps(1)

    gone, apps = portal.run(work)
    assert gone == ["Mail Sync"]
    assert [(app["name"], app["enabled"], app["already_there"]) for app in apps] == [("Extra 2", 0, 0), ("Mail Sync", 1, 1)]
    assert [ticket["subject"] for ticket in portal.tickets] == ["New Microsoft 365 app: Extra 2"]


def test_moving_to_another_tenant_starts_again_quietly(portal):
    async def work():
        await portal.check(timedelta(0))
        portal.tenants[1], portal.apps[1] = OTHER_TENANT, [graph_app("Different")]
        await portal.check()
        return [(app["name"], app["already_there"]) for app in await repo.list_apps(1)]

    assert portal.run(work) == [("Different", 1)] and portal.tickets == []


# --------------------------------------------------------------------- checks


@pytest.mark.parametrize("problem,state", [
    ({"error": M365Error("no", http_status=403)}, "blocked"), ({"error": M365Error("no", http_status=500)}, "failed"),
    ({"apps": {1: []}}, "failed"), ({"signed_out": True}, "disconnected"),
])
def test_a_check_that_fails_keeps_the_apps(portal, problem, state):
    async def work():
        await portal.check(timedelta(0))
        before = {name: getattr(portal, name) for name in problem}
        for name, value in problem.items():
            setattr(portal, name, value)
        await portal.check()
        failed = await repo.get_check(1), len(await repo.list_apps(1))
        for name, value in before.items():
            setattr(portal, name, value)
        portal.apps[1].append(graph_app("Extra"))
        await portal.check(timedelta(hours=24))
        return failed

    check, count = portal.run(work)
    assert (check["state"], service.when(check["read_at"]), count) == (state, NOW, 1)
    assert len(portal.tickets) == 1  # what was added meanwhile is still found


def test_a_tenant_is_read_hourly_unless_asked(portal):
    async def work():
        for after, options in ((timedelta(0), {}), (timedelta(minutes=15), {}), (timedelta(minutes=15), {"force": True})):
            await portal.check(after, **options)

    portal.run(work)
    assert len(portal.asked) == 2


def test_a_company_already_being_checked_is_left_alone(portal, monkeypatch):
    @asynccontextmanager
    async def busy(name, timeout):
        yield False

    async def work():
        monkeypatch.setattr(service.db, "acquire_lock", busy)
        return await portal.check(timedelta(0))

    assert portal.run(work) is False and portal.asked == []


def test_every_connected_company_is_checked_and_one_failing_does_not_stop_the_rest(portal, monkeypatch):
    checked = []

    async def check_company(company_id):
        checked.append(company_id)
        if company_id == 1:
            raise RuntimeError("broken")
        return True

    monkeypatch.setattr(service, "check_company", check_company)
    assert portal.run(service.run_due_checks) == 1 and checked == [1, 3]


def test_removed_apps_are_deleted_later(portal):
    async def work():
        portal.apps[1].append(graph_app("Extra"))
        await portal.check(timedelta(0))
        portal.apps[1].pop()
        await portal.check()
        kept = len(await repo.list_apps(1, include_removed=True))
        await repo.prune_removed(portal.now + HOUR)
        return kept, len(await repo.list_apps(1, include_removed=True))

    assert portal.run(work) == (2, 1)


# ----------------------------------------------------------------- alert list


def test_listing_an_app_opens_a_ticket_for_every_tenant_it_is_active_in(portal):
    portal.apps = {1: [graph_app("Mail Sync", app_id=BAD_ID), graph_app("Fine")],
                   3: [graph_app("Renamed", app_id=BAD_ID.upper())]}

    async def work():
        await portal.check(timedelta(0))
        await portal.check(company_id=3)
        assert portal.tickets == []
        await portal.list("app_id", BAD_ID, "Stolen signing key.")
        await service.report_all_companies()
        await portal.check()
        return await repo.list_listed_apps()

    rows = portal.run(work)
    assert [(ticket["company_id"], ticket["priority"], ticket["external_reference"]) for ticket in portal.tickets] == [
        (1, "urgent", f"m365-app-alert:1:{BAD_ID}"), (3, "urgent", f"m365-app-alert:3:{BAD_ID}")]
    assert portal.tickets[0]["subject"] == "Microsoft 365 app on the alert list: Mail Sync"
    assert f"- On the list because: App ID is {BAD_ID}. Stolen signing key." in portal.tickets[0]["description"]
    assert [(row["company_name"], row["alert_ticket_id"]) for row in rows] == [("Acme", 101), ("Beta", 102)]


def test_a_listed_app_added_later_opens_only_the_alert(portal):
    async def work():
        await repo.save_new_apps_setting(1, "off", NOW)  # the alert list doesn't depend on it
        await portal.check(timedelta(0))
        await portal.list("contains", "HELPER")
        portal.apps[1].append(graph_app("Invoice helper"))
        await portal.check()
        await repo.save_new_apps_setting(1, "ticket", NOW)
        await portal.check()

    portal.run(work)
    assert [ticket["subject"] for ticket in portal.tickets] == ["Microsoft 365 app on the alert list: Invoice helper"]


def test_a_listed_app_found_by_the_first_check_is_reported(portal):
    async def work():
        await portal.list("name", "mail sync")
        await portal.check(timedelta(0))

    portal.run(work)
    assert len(portal.tickets) == 1


@pytest.mark.parametrize("off", [{"accountEnabled": False},
                                 {"disabledByMicrosoftStatus": "DisabledDueToViolationOfServicesAgreement"}])
def test_an_app_nobody_can_use_is_reported_once_it_is_on(portal, off):
    async def work():
        portal.apps[1] = [graph_app("Bad", **off)]
        await portal.check(timedelta(0))
        await portal.list("name", "Bad")
        before = len(portal.tickets)
        portal.apps[1] = [graph_app("Bad")]
        await portal.check()
        first = len(portal.tickets)
        portal.apps[1] = [graph_app("Bad", **off)]
        await portal.check()
        portal.open_tickets.clear()  # closed once it was off
        portal.apps[1] = [graph_app("Bad")]
        await portal.check()
        return before, first, len(portal.tickets)

    assert portal.run(work) == (0, 1, 2)


def test_an_open_ticket_gets_a_note_when_another_entry_matches(portal):
    async def work():
        await portal.check(timedelta(0))
        await portal.list("name", "Mail Sync")
        await portal.list("contains", "sync")

    portal.run(work)
    assert len(portal.tickets) == 1 and len(portal.replies) == 1
    assert portal.replies[0]["ticket_id"] == 101 and portal.replies[0]["is_internal"]


def test_a_ticket_that_could_not_be_opened_is_tried_again(portal):
    async def work():
        await portal.check(timedelta(0))
        portal.ticket_error = True
        await portal.list("name", "Mail Sync")
        await service.report_all_companies()
        portal.ticket_error = False
        await service.report_all_companies()

    portal.run(work)
    assert len(portal.tickets) == 1
    assert [note["message"] for note in portal.notes] == [
        "Microsoft 365 apps on the alert list at Acme: Mail Sync. A ticket couldn't be opened."]


def test_an_entry_finds_only_what_it_says(portal):
    portal.apps = {1: [graph_app("100% Sync", app_id=BAD_ID), graph_app("1000 Sync")], 3: [graph_app("100% sync pro")]}

    async def work():
        await portal.check(timedelta(0))
        await portal.check(company_id=3)
        found = {}
        for match in (("contains", "100% sync"), ("name", "100% SYNC"), ("app_id", BAD_ID.upper()), ("name", "sync")):
            preview = [row["name"] for row in await repo.find_matches(*match)]
            entry_id = await repo.add_entry(*match, None, created_by=7, now=NOW)
            assert [row["name"] for row in await repo.list_listed_apps()] == preview
            assert [row["name"] for row in await repo.list_listed_apps_of(3)] == [name for name in preview if "pro" in name]
            await repo.delete_entry(entry_id)
            found[match] = preview
        searches = [[row["name"] for row in await repo.search_all_companies(text)] for text in ("PRO", BAD_ID, "obj-1000 sync")]
        return list(found.values()), searches

    found, searches = portal.run(work)
    assert found == [["100% Sync", "100% sync pro"], ["100% Sync"], ["100% Sync"], []]
    assert searches == [["100% sync pro"], ["100% Sync"], ["1000 Sync"]]


def test_removing_an_entry_forgets_its_alerts(portal):
    async def work():
        await portal.check(timedelta(0))
        entry_id = await portal.list("name", "Mail Sync")
        reported = len(await repo.list_alerts(1))
        await repo.update_entry(entry_id, "name", "Something else", None)
        await service.report_all_companies()
        changed = len(await repo.list_alerts(1))
        await repo.delete_entry(entry_id)
        return reported, changed, await repo.list_entries()

    assert portal.run(work) == (1, 0, [])


# -------------------------------------------------------------------- reports


def test_reports(portal):
    async def work():
        portal.apps[1] += [graph_app("Aaa", owner=next(iter(service.MICROSOFT_TENANTS))), graph_app("App Name Pro"),
                           graph_app("Zeros", app_id="00000000-0000-0000-0000-000000000000")]
        await portal.check(timedelta(0))
        await portal.check(company_id=3)
        portal.apps[3] = [graph_app("Kept")]
        await portal.check(company_id=3)
        results = {}
        for query in await portal.db.fetch_all("SELECT * FROM reporting_queries", ()):
            sql = query["sql_query"]
            assert validate_select_query(sql) == sql and query["category"] == "Microsoft 365" and query["is_system"] == 1
            assert uses_company_context(sql) == query["slug"].endswith("-company-scoped")
            rows = await portal.db.fetch_all(substitute_query_context(sql, company_id=1), ())
            assert not any(SENSITIVE_COLUMN_PATTERN.search(column) for row in rows for column in row)
            results[query["slug"]] = [row["app"] for row in rows]
            if uses_company_context(sql):
                assert await portal.db.fetch_all(substitute_query_context(sql), ()) == []
        return results

    acme = ["App Name Pro", "Mail Sync", "Zeros"]
    assert portal.run(work) == {
        "m365-apps-all": [*acme, "Kept", "Aaa"], "m365-apps-all-company-scoped": [*acme, "Aaa"],
        "m365-apps-by-name": ["App Name Pro"], "m365-apps-by-name-company-scoped": ["App Name Pro"],
        "m365-apps-by-id": ["Zeros"], "m365-apps-by-id-company-scoped": ["Zeros"],
    }


def test_migration_header():
    assert MIGRATION.read_text().startswith("-- phase: expand\n")
