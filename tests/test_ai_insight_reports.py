"""Every AI report's lookups against the tables the migrations create."""
from __future__ import annotations

import inspect
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from app.repositories import ai_insight_sources as records
from app.repositories import ai_insights as repo
from app.services import ai_insights, ai_options
from app.services.ai_insights import common, core, devices, helpdesk, knowledge, schedule

from migration_schema import FakeDatabase

pytestmark = pytest.mark.anyio
NOW = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
OPTED_OUT = 9


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def db(monkeypatch):
    from app.repositories import companies, service_agreements, slas, tickets
    from app.services import ai_consent

    fake = FakeDatabase()
    for module in (records, repo, tickets, slas, service_agreements, companies):
        monkeypatch.setattr(module, "db", fake)

    async def opted_out(user_ids):
        return {OPTED_OUT} & {int(value) for value in user_ids if value is not None}

    monkeypatch.setattr(ai_consent, "opted_out_user_ids", opted_out)
    return fake


def _ago(**period):
    return str(NOW - timedelta(**period))


def _ticket(db, subject, **values):
    return db.add("tickets", **{
        "subject": subject, "description": subject, "status": "open", "priority": "normal", "company_id": 1,
        "requester_id": 5, "created_at": _ago(hours=2), "updated_at": _ago(hours=1), **values})


def _params(function, value_by_name):
    return {name: value_by_name[name] for name in inspect.signature(function).parameters if name in value_by_name}


async def test_every_lookup_names_real_tables_and_columns(db):
    values = {
        "ticket_ids": [1, 2], "article_ids": [1], "template_ids": [1], "words": ["a", "b"], "public_only": True, "company_id": 1,
        "technician_id": 1, "ticket_id": 1, "since": NOW, "before": NOW, "start": NOW, "end": NOW, "until": NOW, "minutes": 5}
    looked = 0
    for name, function in inspect.getmembers(records, inspect.iscoroutinefunction):
        if name == "_all":
            continue
        await function(**_params(function, values))
        await function(**{key: value for key, value in _params(function, values).items()
                          if inspect.signature(function).parameters[key].default is inspect.Parameter.empty})
        looked += 1
    assert looked > 35


@pytest.mark.parametrize("key", list(core.REPORTS))
async def test_an_empty_portal_has_nothing_to_report(db, key):
    db.add("companies", id=1, name="Acme")
    evidence = await core.REPORTS[key].gather(core.Subject(id=1, user={"id": 1}, request="replace the server"))
    assert evidence.sources == [], [source.label for source in evidence.sources]


async def test_handover_leaves_out_people_who_opted_out(db):
    db.add("companies", id=1, name="Acme")
    _ticket(db, "Server down", priority="urgent")
    _ticket(db, "Private matter", requester_id=OPTED_OUT)
    evidence = await core.REPORTS["handover"].gather(core.Subject())
    assert [source.label for source in evidence.sources] == ["#1 Server down"]
    assert evidence.sources[0].company_id == 1


async def test_a_customers_update_never_holds_internal_notes(db):
    ticket_id = _ticket(db, "Printer", ai_summary="INTERNAL summary of notes")
    db.add("ticket_replies", ticket_id=ticket_id, author_id=2, body="Part ordered", is_internal=0, created_at=_ago(hours=1))
    db.add("ticket_replies", ticket_id=ticket_id, author_id=2, body="INTERNAL customer is difficult", is_internal=1, created_at=_ago(minutes=5))
    for key in ("progress_update", "business_review"):
        evidence = await core.REPORTS[key].gather(core.Subject(id=1))
        assert "INTERNAL" not in json.dumps([dict(source.data) for source in evidence.sources], default=str)
    evidence = await core.REPORTS["progress_update"].gather(core.Subject(id=1))
    assert evidence.sources[0].data["last_reply"] == "Part ordered"


async def test_a_briefing_puts_waiting_customers_first(db):
    _ticket(db, "Quiet", assigned_user_id=3)
    waiting = _ticket(db, "Waiting", assigned_user_id=3, updated_at=_ago(hours=9))
    db.add("ticket_replies", ticket_id=waiting, author_id=5, body="Any news?", is_internal=0, created_at=_ago(hours=9))
    evidence = await core.REPORTS["briefing"].gather(core.Subject(user={"id": 3}))
    assert evidence.sources[0].label.endswith("Waiting")
    assert ("Customers waiting on me", 1) in evidence.figures


def _backup(job, status, days, message=""):
    return {"backup_job_id": job, "status": status, "event_date": str((NOW - timedelta(days=days)).date()), "status_message": message,
            "job_name": f"Job {job}", "company_id": 1, "company_name": "Acme"}


def test_only_backups_whose_latest_result_is_bad_are_listed():
    listed = devices.failing_backups([
        _backup(1, "fail", 3, "old"), _backup(1, "pass", 0),
        _backup(2, "pass", 4), _backup(2, "fail", 1, "Disk full"), _backup(2, "fail", 0, "Disk full"),
        _backup(3, "unknown", 0)])
    assert [source.id for source in listed] == ["backupjob:2", "backupjob:3"]
    assert listed[0].data["last_success"] == str((NOW - timedelta(days=4)).date())
    assert listed[0].data["messages"] == ["Disk full"]


def test_a_computers_warning_signs_are_plain_facts():
    signs = devices.device_worries({"disk_total_bytes": 256 * 1024**3, "system_disk_free_bytes": 5 * 1024**3, "ram_bytes": 4 * 1024**3,
                                    "warranty_end_date": "2020-01-01"}, 4, NOW)
    assert signs == ["only 5 GB free on the system disk", "warranty ended 2020-01-01", "4 GB of memory", "4 tickets in 90 days"]
    assert devices.device_worries({}, 0, NOW) == []


async def test_vulnerabilities_under_attack_come_first(db):
    for cve, score, product in (("CVE-1", 9.8, "browser"), ("CVE-2", 7.0, "vpn")):
        db.add("vuln_cves", cve_id=cve, cvss_score=score)
        db.add("vuln_findings", agent_id=1, company_id=1, cve_id=cve, vendor="v", product=product, status="open", first_seen_at=_ago(days=3))
    db.add("vuln_kev", cve_id="CVE-2", known_ransomware=1, due_date="2026-01-01")
    evidence = await core.REPORTS["patch_priority"].gather(core.Subject())
    assert [source.label for source in evidence.sources] == ["vpn (v)", "browser (v)"]
    assert evidence.sources[0].data["used_by_ransomware"] is True


@pytest.mark.parametrize("message, unusual", [
    ('<a href="https://evil.example/login">https://www.bank.com</a>', "the text shows bank.com but the link goes to evil.example"),
    ('<a href="https://www.bank.com/x">bank.com</a>', None),
    ('<a href="https://login.bank.com/x">www.bank.com</a>', None),
    ('<a href="https://notbank.com/x">bank.com</a>', "the text shows bank.com but the link goes to notbank.com"),
    ("see https://10.1.2.3/pay now", "goes to a bare IP address"),
    ("https://bank.com@evil.example/", "hides the real address behind an @ sign"),
    ("https://xn--bnk-ela.com/", "uses look-alike characters in its name"),
])
def test_link_tricks_are_found_without_opening_links(message, unusual):
    facts = helpdesk.link_facts(message)
    assert len(facts) == 1 and facts[0]["unusual"] == ([unusual] if unusual else [])


def test_articles_about_the_same_thing_are_paired():
    articles = [{"id": 1, "title": "Set up VPN client on laptop"}, {"id": 2, "title": "VPN client laptop setup"}, {"id": 3, "title": "Order toner"}]
    assert knowledge.similar_articles(articles) == [(1, 2)]


async def test_unbilled_time_is_found_and_recent_work_is_left_alone(db, monkeypatch):
    from app.services import service_agreements

    monkeypatch.setattr(service_agreements, "list_summaries", AsyncMock(return_value=[]))
    old = _ticket(db, "Migration", status="closed", closed_at=_ago(days=20))
    new = _ticket(db, "Yesterday", status="closed", closed_at=_ago(days=1))
    for ticket_id in (old, new):
        db.add("ticket_replies", ticket_id=ticket_id, minutes_spent=90, is_billable=1, body="work", created_at=_ago(days=1))
    evidence = await core.REPORTS["billing_gaps"].gather(core.Subject())
    assert [source.id for source in evidence.sources] == [f"ticket:{old}"]
    assert ("Unbilled hours", 1.5) in evidence.figures


async def test_scheduled_reports_are_written_once_and_tell_super_admins(db, monkeypatch):
    from app.repositories import users
    from app.services import business_hours, notifications

    monkeypatch.setattr(business_hours, "resolve_zone", lambda _name: _always_nine())
    monkeypatch.setattr(ai_options, "values", AsyncMock(return_value={"daily_reports": ["handover", "gone"], "weekly_reports": []}))
    monkeypatch.setattr(users, "list_active_users_for_admin", AsyncMock(return_value=[{"id": 1, "is_super_admin": 1}, {"id": 2, "is_super_admin": 0}]))
    emit = AsyncMock()
    monkeypatch.setattr(notifications, "emit_notification", emit)
    waits = []

    async def write(report, subject, *, someone_waits=True):
        waits.append(someone_waits)
        return "ready", {"findings": [{"title": "Server down", "importance": "high"}]}, None, "m"

    monkeypatch.setattr(core, "write", write)
    assert await schedule.run_due() == 1
    assert await schedule.run_due() == 0
    assert waits == [False]  # nobody waits for it, so it stops when the budget is used up
    emit.assert_awaited_once()
    assert emit.await_args.kwargs["user_id"] == 1 and "Server down" in emit.await_args.kwargs["message"]


def _always_nine():
    now = datetime.now(timezone.utc)
    return timezone(timedelta(hours=(9 - now.hour + 11) % 24 - 11))


def test_only_reports_about_the_whole_portal_can_be_scheduled():
    for option in ai_options.OPTIONS:
        if option.key in schedule.EVERY:
            for key, label in option.choices:
                assert ai_insights.REPORTS[key].scope == "portal" and ai_insights.REPORTS[key].label == label


def test_merged_keeps_the_first_order():
    first, second = core.Source("a", "A", "p", {}), core.Source("b", "B", "p", {})
    assert [source.id for source in common.merged([first], [second, first])] == ["a", "b"]
