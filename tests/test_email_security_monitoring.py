"""Email domain security: alerts when a check gets worse, and lookalike domains."""

import asyncio
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from app.core.database import Database
from app.core.notifications import DEFAULT_NOTIFICATION_EVENTS
from app.repositories import email_security as repo
from app.services import email_lookalikes as lookalikes
from app.services import email_security as service
from app.services import email_security_alerts as alerts
from app.services import email_security_rules as rules
from app.services.email_security_rules import ABSENT, LOOKUP_ERROR, Answer

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 12, 28, 6, 0)


def check(key, status):
    return {"key": key, "name": rules.CHECK_NAMES[key], "status": status, "label": rules.STATUS_LABELS[status],
            "summary": f"{key} is {status}."}


def known(**statuses):
    return {"known": {"version": rules.RULES_VERSION, "statuses": statuses}}


# --------------------------------------------------------------------- compare


@pytest.mark.parametrize("before,after,dropped", [
    ("pass", "fail", True), ("pass", "warning", True), ("warning", "fail", True), ("pass", "advice", True),
    ("fail", "pass", False), ("fail", "fail", False), ("fail", "warning", False),
    ("na", "fail", False), ("pass", "na", False), ("pass", "unknown", False),
])
def test_only_drops_are_reported(before, after, dropped):
    assert bool(alerts.compare(known(spf=before), [check("spf", after)])[1]) is dropped


def test_a_fault_in_between_does_not_hide_a_drop():
    remembered, dropped = alerts.compare(known(spf="pass"), [check("spf", "unknown")])
    assert remembered["statuses"] == {"spf": "pass"} and not dropped
    assert alerts.compare({"known": remembered}, [check("spf", "fail")])[1]


def test_first_results_and_changed_rules_never_alert():
    old = {"known": {"version": rules.RULES_VERSION - 1, "statuses": {"spf": "pass"}}}
    for previous in (None, {}, {"checks": [check("spf", "pass")]}, old, known(mx="pass")):
        assert alerts.compare(previous, [check("spf", "fail")])[1] == []


# ---------------------------------------------------------------------- report


@pytest.fixture
def outbox(monkeypatch):
    from app.services import tickets as tickets_service

    state = {"tickets": [], "notes": [], "notifications": [], "open": None, "ticket_on_fail": True, "broken": False}

    async def settings(company_id):
        return {"ticket_on_fail": state["ticket_on_fail"], "watch_lookalikes": False}

    async def company(company_id):
        return {"name": "Acme"}

    async def admins():
        return [1, 2]

    async def find(reference):
        return state["open"]

    async def reply(**kwargs):
        state["notes"].append(kwargs)

    async def ticket(**kwargs):
        if state["broken"]:
            raise RuntimeError("boom")
        state["tickets"].append(kwargs)
        return {"id": 9}

    async def emit(**kwargs):
        if kwargs["user_id"] == 1:
            raise RuntimeError("mail server down")
        state["notifications"].append(kwargs)

    monkeypatch.setattr(alerts.repo, "get_settings", settings)
    monkeypatch.setattr(alerts.companies_repo, "get_company_by_id", company)
    monkeypatch.setattr(alerts.users_repo, "list_active_super_admin_ids", admins)
    monkeypatch.setattr(alerts.tickets_repo, "find_open_ticket_by_external_reference", find)
    monkeypatch.setattr(alerts.tickets_repo, "create_reply", reply)
    monkeypatch.setattr(tickets_service, "create_ticket", ticket)
    monkeypatch.setattr(alerts.notifications, "emit_notification", emit)
    return state


FAILED, WARNED = check("spf", "fail"), check("dmarc", "warning")


def report(*dropped):
    asyncio.run(alerts.report_drops(42, "example.com", list(dropped)))


def test_a_fail_opens_a_ticket_and_smaller_drops_notify(outbox):
    report(FAILED, WARNED)
    ticket, = outbox["tickets"]
    assert ticket["company_id"] == 42 and ticket["subject"] == "Email security problem on example.com: SPF"
    assert ticket["external_reference"] == "email-security:42:example.com"
    assert "spf is fail." in ticket["description"] and "dmarc" not in ticket["description"]
    notification, = outbox["notifications"]  # One admin's failure doesn't stop the other's.
    assert "Acme" in notification["message"] and "DMARC" in notification["message"] and "SPF" not in notification["message"]


def test_an_open_ticket_gets_a_note_instead(outbox):
    outbox["open"] = {"id": 5}
    report(FAILED)
    assert outbox["tickets"] == [] and outbox["notifications"] == []
    assert outbox["notes"][0]["ticket_id"] == 5 and outbox["notes"][0]["is_internal"] is True


@pytest.mark.parametrize("change", [{"ticket_on_fail": False}, {"broken": True}])
def test_a_fail_is_notified_when_no_ticket_is_opened(outbox, change):
    outbox.update(change)
    report(FAILED)
    assert outbox["tickets"] == [] and "SPF" in outbox["notifications"][0]["message"]


def test_checking_a_company_reports_drops_after_saving(monkeypatch):
    events = []

    async def results(company_id):
        return [{"domain": "Example.com", "result": known(spf="pass")}]

    async def check_domain(domain, context, resolver, registry):
        return {"status": "fail", "checks": [check("spf", "fail")], "policy": None}

    async def context(company_id):
        return service.CompanyContext()

    async def save(company_id, domain, *, result, **kwargs):
        events.append(("saved", result["known"]["statuses"]))

    async def drops(company_id, domain, dropped):
        events.append(("reported", company_id, domain, [item["name"] for item in dropped]))

    monkeypatch.setattr(service.repo, "list_domains", results)
    monkeypatch.setattr(service.repo, "save_result", save)
    monkeypatch.setattr(service, "check_domain", check_domain)
    monkeypatch.setattr(service, "_load_context", context)
    monkeypatch.setattr(service.alerts, "report_drops", drops)
    asyncio.run(service.check_company(42, ["example.com"]))
    assert events == [("saved", {"spf": "fail"}), ("reported", 42, "example.com", ["SPF"])]


def test_both_events_can_be_configured():
    for event in (alerts.CHECK_DROPPED, alerts.LOOKALIKE_FOUND):
        assert DEFAULT_NOTIFICATION_EVENTS[event]["allow_channel_email"] is True


# ------------------------------------------------------------------ lookalikes


def test_candidates():
    names = lookalikes.candidates("morning.com.au")
    assert names[0] == "morning.com"
    for name in ("rnorning.com.au", "m0rning.com.au", "omrning.com.au", "mornin.com.au", "morrning.com.au",
                 "morn-ing.com.au", "morning.au"):
        assert name in names
    assert "morning.com.au" not in names
    assert len(names) == len(set(names)) <= lookalikes.MAX_CANDIDATES


def test_short_names_only_try_other_endings():
    assert {name.partition(".")[0] for name in lookalikes.candidates("abc.com")} == {"abc"}
    assert lookalikes.candidates("localhost") == []


class FakeResolver:
    def __init__(self, zone, failing=()):
        self.zone, self.failing = zone, failing

    async def lookup(self, name, record_type="TXT"):
        if self.failing == "all" or name in self.failing:
            return LOOKUP_ERROR
        values = self.zone.get((name, record_type))
        return Answer("found", tuple(values)) if values else ABSENT


def registered(name, mail=True):
    return {(name, "NS"): ["ns1.test."], **({(name, "MX"): ["0 mx.test."]} if mail else {})}


@pytest.fixture
def database(tmp_path, monkeypatch):
    """The real SQL against SQLite, with only the tables these queries need."""
    db = Database()
    monkeypatch.setattr(db, "_use_sqlite", True)
    monkeypatch.setattr(db, "_get_sqlite_path", lambda: tmp_path / "test.db")
    monkeypatch.setattr(repo, "db", db)
    tables = (
        "CREATE TABLE companies (id INTEGER PRIMARY KEY, archived INTEGER)",
        "CREATE TABLE company_email_domains (company_id INTEGER, domain TEXT)",
        "CREATE TABLE email_security_settings (company_id INTEGER PRIMARY KEY, ticket_on_fail INTEGER, "
        "watch_lookalikes INTEGER, updated_at TEXT)",
        "CREATE TABLE email_lookalike_scans (id INTEGER PRIMARY KEY, company_id INTEGER, domain TEXT, scanned_at TEXT)",
        "CREATE TABLE email_lookalike_domains (id INTEGER PRIMARY KEY, company_id INTEGER, domain TEXT, lookalike TEXT, "
        "receives_mail INTEGER DEFAULT 0, ignored INTEGER DEFAULT 0, first_seen_at TEXT, "
        "UNIQUE (company_id, domain, lookalike))",
        "INSERT INTO companies VALUES (1, 0), (2, 1), (3, 0)",
        "INSERT INTO company_email_domains VALUES (1, 'morning.com'), (1, 'mail.morning.com'), (2, 'old.com'), (3, 'other.com')",
    )

    def run(work):
        async def main():
            await db.connect()
            for statement in tables:
                await db.execute(statement, ())
            try:
                return await work()
            finally:
                await db.disconnect()

        return asyncio.run(main())

    return run


def test_scans_remember_ignore_and_forget(database, monkeypatch):
    sent = []

    async def notify(event_type, message, metadata):
        sent.append(message)

    async def company_name(company_id):
        return "Acme"

    monkeypatch.setattr(alerts, "notify", notify)
    monkeypatch.setattr(alerts, "company_name", company_name)

    async def scan(zone, failing=()):
        await lookalikes.scan_domain(1, "morning.com", {"morning.com", "morning.net"}, FakeResolver(zone, failing))
        return {row["lookalike"]: (bool(row["receives_mail"]), bool(row["ignored"]))
                for row in await repo.list_company_lookalikes(1)}

    async def work():
        first = registered("m0rning.com")
        ours = registered("morning.net")
        assert await scan(first, "all") == {} and not await repo.was_scanned(1, "morning.com")
        assert await scan({**first, **ours}) == {"m0rning.com": (True, False)}
        assert sent == []  # The first scan only sets the starting point.
        quiet = {**first, **registered("morning.org", mail=False)}
        assert await scan(quiet) == {"m0rning.com": (True, False), "morning.org": (False, False)}
        assert sent == []
        await scan({**first, **registered("morning.org")})
        assert len(sent) == 1 and "morning.org" in sent[0] and "m0rning.com" not in sent[0]
        row = (await repo.list_lookalikes(1, "morning.com"))[0]
        assert await repo.set_lookalike_ignored(3, row["id"], True) is None
        assert await repo.set_lookalike_ignored(1, row["id"], True) == "m0rning.com"
        assert await scan({}, ["m0rning.com"]) == {"m0rning.com": (True, True)}  # A failed lookup changes nothing.
        assert await scan({}) == {}

    database(work)


def test_active_companies_are_scanned_weekly_unless_turned_off(database, monkeypatch):
    scanned = []

    async def scan(company_id, domain, own, resolver):
        scanned.append((company_id, domain))
        await repo.record_scan(company_id, domain, service._utcnow())

    monkeypatch.setattr(lookalikes, "scan_domain", scan)

    async def work():
        assert await repo.get_settings(1) == {"ticket_on_fail": True, "watch_lookalikes": True}
        assert await repo.watched_domains() == {1: ["mail.morning.com", "morning.com"], 3: ["other.com"]}
        await repo.save_settings(3, ticket_on_fail=True, watch_lookalikes=False, now=NOW)
        await repo.save_settings(1, ticket_on_fail=False, watch_lookalikes=True, now=NOW)
        assert await repo.get_settings(1) == {"ticket_on_fail": False, "watch_lookalikes": True}
        assert await lookalikes.run_due_scans() == 1
        assert await lookalikes.run_due_scans() == 0
        await repo.record_scan(1, "morning.com", service._utcnow() - timedelta(days=8))
        await repo.add_lookalike(1, "morning.com", "m0rning.com", receives_mail=True, now=NOW)
        assert await lookalikes.run_due_scans() == 1
        assert await repo.last_scan(1)
        await repo.save_settings(1, ticket_on_fail=True, watch_lookalikes=False, now=NOW)
        await repo.db.execute("DELETE FROM company_email_domains WHERE company_id = 1", ())
        await lookalikes.run_due_scans()
        return await repo.list_company_lookalikes(1), await repo.last_scan(1)

    assert database(work) == ([], None)
    assert scanned == [(1, "morning.com")] * 2


def test_migration():
    sql = next((ROOT / "migrations").glob("*_email_security_monitoring.sql")).read_text(encoding="utf-8")
    assert sql.startswith("-- phase: expand")
    for table in ("email_security_settings", "email_lookalike_scans", "email_lookalike_domains"):
        assert f"CREATE TABLE IF NOT EXISTS {table}" in sql
