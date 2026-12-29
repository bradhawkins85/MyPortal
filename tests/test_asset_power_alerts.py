"""Power-on alerts: noticing that a device is back, and telling people."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from app.core.database import Database
from app.repositories import asset_power as power_repo
from app.repositories import asset_power_alerts as repo
from app.services import asset_power_alerts as service

ROOT = Path(__file__).resolve().parent.parent
MIGRATION = ROOT / "migrations" / "688_asset_power_on_alerts.sql"
T0 = datetime(2026, 12, 21, 8, 0, 0)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def conn(monkeypatch) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE asset_power_sessions (id INTEGER PRIMARY KEY AUTOINCREMENT, asset_id INTEGER,
            started_at TEXT, ended_at TEXT, console_user TEXT NOT NULL DEFAULT '');
        CREATE TABLE tray_devices (id INTEGER PRIMARY KEY, asset_id INTEGER, status TEXT,
            console_user TEXT, console_user_active INTEGER, last_seen_utc TEXT);
        """
    )
    # The real migration, through the same adaptation the SQLite fallback uses.
    conn.executescript(Database()._adapt_sql_for_sqlite(MIGRATION.read_text(encoding="utf-8")))

    def _params(params):
        return tuple(
            value.strftime("%Y-%m-%d %H:%M:%S") if isinstance(value, datetime) else value
            for value in (params or ())
        )

    async def execute(sql, params=None):
        conn.execute(sql, _params(params))

    async def fetch_one(sql, params=None):
        row = conn.execute(sql, _params(params)).fetchone()
        return dict(row) if row else None

    async def fetch_all(sql, params=None):
        return [dict(row) for row in conn.execute(sql, _params(params)).fetchall()]

    async def execute_rowcount(sql, params=None):
        return conn.execute(sql, _params(params)).rowcount

    monkeypatch.setattr(repo.db, "execute", execute)
    monkeypatch.setattr(repo.db, "fetch_one", fetch_one)
    monkeypatch.setattr(repo.db, "fetch_all", fetch_all)
    monkeypatch.setattr(repo.db, "execute_rowcount", execute_rowcount)
    monkeypatch.setattr(power_repo, "retention_days", lambda: 0)
    return conn


async def _save(mode="always", *, minutes=15, channels=("email",), recipients=(), asset_id=1):
    await repo.save(
        asset_id, mode=mode, min_offline_minutes=minutes, channels=list(channels),
        recipients=list(recipients), updated_by_user_id=9,
    )


def test_migration_is_additive_and_idempotent():
    sql = MIGRATION.read_text(encoding="utf-8")
    assert sql.startswith("-- phase: expand")
    assert sql.count("CREATE TABLE IF NOT EXISTS") == 3
    assert "CREATE INDEX IF NOT EXISTS" in sql


@pytest.mark.anyio
async def test_check_ins_report_only_a_device_coming_back(conn):
    first = await power_repo.record_check_in(1, T0, "bob")
    assert first == power_repo.Return(last_seen=None, seen=T0)
    assert await power_repo.record_check_in(1, T0 + timedelta(seconds=10), "bob") is None
    assert await power_repo.record_check_in(1, T0 + timedelta(minutes=2), "bob") is None
    # Someone signing out starts a new stretch, but the device never left.
    assert await power_repo.record_check_in(1, T0 + timedelta(minutes=3), "") is None
    back = await power_repo.record_check_in(1, T0 + timedelta(hours=2), "carol")
    assert back == power_repo.Return(last_seen=T0 + timedelta(minutes=3), seen=T0 + timedelta(hours=2))


@pytest.mark.anyio
async def test_settings_round_trip_and_delete(conn):
    assert await repo.get(1) is None
    await _save(channels=("in_app", "sms"), recipients=[
        {"user_id": 4}, {"staff_id": 7}, {"name": "Jane", "email": "jane@example.com", "mobile": None},
    ])
    await _save(asset_id=2, recipients=[{"user_id": 5}])
    saved = await repo.get(1)
    assert (saved["mode"], saved["min_offline_minutes"], saved["channels"]) == ("always", 15, ["in_app", "sms"])
    assert saved["last_result"] is None
    assert [(r["user_id"], r["staff_id"], r["email"]) for r in await repo.list_recipients(1)] == [
        (4, None, None), (None, 7, None), (None, None, "jane@example.com")]
    # Saving again replaces the people and keeps when it last fired.
    assert await repo.claim(1, seen=T0, min_offline_minutes=15)
    await _save("once", recipients=[{"user_id": 4}])
    assert len(await repo.list_recipients(1)) == 1
    assert (await repo.get(1))["last_triggered_at"]
    await repo.delete(1)
    assert await repo.get(1) is None and await repo.list_recipients(1) == []
    assert len(await repo.list_recipients(2)) == 1


@pytest.mark.anyio
async def test_only_one_worker_claims_a_return(conn):
    await _save()
    assert await repo.claim(1, seen=T0, min_offline_minutes=15) is True
    assert await repo.claim(1, seen=T0, min_offline_minutes=15) is False
    assert await repo.claim(1, seen=T0 + timedelta(seconds=2), min_offline_minutes=15) is False
    assert await repo.claim(1, seen=T0 + timedelta(hours=1), min_offline_minutes=15) is True
    await _save("off")
    assert await repo.claim(1, seen=T0 + timedelta(hours=9), min_offline_minutes=15) is False
    assert await repo.claim(77, seen=T0, min_offline_minutes=15) is False


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("mode", "sent", "after"),
    [("once", True, "off"), ("once", False, "once"), ("always", True, "always")],
)
async def test_next_time_only_turns_off_once_something_was_sent(conn, mode, sent, after):
    await _save(mode)
    await repo.claim(1, seen=T0, min_offline_minutes=15)
    await repo.finish(1, seen=T0, result={"channels": {"email": {"sent": 1}}}, sent=sent)
    saved = await repo.get(1)
    assert saved["mode"] == after
    assert saved["last_result"]["channels"]["email"]["sent"] == 1


@pytest.mark.anyio
async def test_uptime_ticks_extend_a_period_until_there_is_a_gap(conn):
    for seconds in (0, 60, 120):
        await repo.record_tick(T0 + timedelta(seconds=seconds))
    await repo.record_tick(T0 + timedelta(hours=1))
    rows = [tuple(row) for row in conn.execute("SELECT started_at, last_tick_at FROM portal_uptime_periods")]
    assert rows == [("2026-12-21 08:00:00", "2026-12-21 08:02:00"),
                    ("2026-12-21 09:00:00", "2026-12-21 09:00:00")]


def _period(conn, start, end):
    conn.execute("INSERT INTO portal_uptime_periods (started_at, last_tick_at) VALUES (?, ?)",
                 ((T0 + timedelta(minutes=start)).isoformat(" "), (T0 + timedelta(minutes=end)).isoformat(" ")))


@pytest.mark.anyio
async def test_time_offline_leaves_out_when_myportal_was_down(conn):
    at = lambda minutes: T0 + timedelta(minutes=minutes)  # noqa: E731
    assert await repo.offline_since(at(10)) == at(10)  # nothing recorded
    _period(conn, 0, 600)
    assert await repo.offline_since(at(10)) == at(10)  # no outage
    _period(conn, 660, 900)  # down from 600 to 660
    assert await repo.offline_since(at(10)) == at(10)  # already off before it
    assert await repo.offline_since(at(599)) == at(660)  # seen until it went down
    assert await repo.offline_since(at(700)) == at(700)  # seen since
    # MyPortal restarted twice in quick succession.
    _period(conn, 960, 962)
    _period(conn, 970, 1200)
    assert await repo.offline_since(at(899)) == at(970)


@pytest.mark.anyio
async def test_the_uptime_tick_is_scheduled_and_never_raises(monkeypatch):
    source = (ROOT / "app" / "services" / "scheduler.py").read_text(encoding="utf-8")
    assert '_run_portal_uptime_tick, "portal-uptime-tick", seconds=60' in source
    from app.services.scheduler import SchedulerService

    async def broken():
        raise RuntimeError("database away")

    monkeypatch.setattr(repo, "record_tick", broken)
    await SchedulerService._run_portal_uptime_tick(None)


# --------------------------------------------------------------------------- #
# Deciding and delivering
# --------------------------------------------------------------------------- #

NOW = datetime(2026, 12, 21, 23, 4, 0)  # 9:04 am in Brisbane
USERS = {
    4: {"id": 4, "email": "sam@example.com", "first_name": "Sam", "last_name": "Lee",
        "mobile_phone": "0400 000 001", "is_active": 1, "is_super_admin": 1},
    5: {"id": 5, "email": "kim@example.com", "first_name": "Kim", "last_name": "Ng",
        "mobile_phone": None, "is_active": 1, "is_super_admin": 0},
}
CONTACTS = {
    7: {"id": 7, "company_id": 3, "first_name": "Jo", "last_name": "Fox", "email": "jo@example.com",
        "mobile_phone": "0400 000 007", "enabled": 1, "is_ex_staff": 0},
}


@pytest.fixture
def sent(conn, monkeypatch):
    """The service with its lookups and channels faked; returns what was sent."""
    log: dict[str, list] = {"email": [], "sms": [], "in_app": [], "ntfy": []}
    users = {key: dict(value) for key, value in USERS.items()}
    contacts = {key: dict(value) for key, value in CONTACTS.items()}
    asset = {"id": 1, "company_id": 3, "name": "RECEPTION-PC", "archived_at": None}
    members = {5: {"menu_permissions": {"menu.assets": "read"}}}

    async def get_asset(asset_id):
        return dict(asset) if asset_id == 1 else None

    async def get_company(company_id):
        return {"id": company_id, "name": "Acme"}

    async def get_user(user_id):
        return users.get(user_id)

    async def get_member(user_id, company_id):
        return members.get(user_id) if company_id == 3 else None

    async def get_contact(staff_id):
        return contacts.get(staff_id)

    async def send_email(*, subject, recipients, html_body, text_body=None, **_):
        log["email"].append((recipients, subject, text_body, html_body))
        return True, None

    async def send_sms(*, message, phone_numbers, **_):
        log["sms"].append((phone_numbers, message))
        return True

    async def create_notification(**kwargs):
        log["in_app"].append(kwargs)
        return {}

    async def trigger_module(slug, payload, *, background):
        assert slug == "ntfy" and background is False
        log["ntfy"].append(payload)
        return {"status": "succeeded"}

    async def channel_status():
        return {key: {"label": key, "available": True, "reason": ""} for key in service.CHANNELS}

    monkeypatch.setattr(service.assets_repo, "get_asset_by_id", get_asset)
    monkeypatch.setattr(service.companies_repo, "get_company_by_id", get_company)
    monkeypatch.setattr(service.users_repo, "get_user_by_id", get_user)
    monkeypatch.setattr(service.user_companies_repo, "get_user_company", get_member)
    monkeypatch.setattr(service, "membership_menu_can", lambda user, member, key, write=False: bool(
        user.get("is_super_admin") or member))
    monkeypatch.setattr(service.staff_repo, "get_staff_by_id", get_contact)
    monkeypatch.setattr(service.email_service, "send_email", send_email)
    monkeypatch.setattr(service.sms_service, "send_sms", send_sms)
    monkeypatch.setattr(service.notifications_repo, "create_notification", create_notification)
    monkeypatch.setattr(service.modules_service, "trigger_module", trigger_module)
    monkeypatch.setattr(service, "channel_status", channel_status)
    monkeypatch.setattr(service, "_link", lambda asset_id: f"https://portal.example.com/assets/{asset_id}")
    monkeypatch.setattr(service, "portal_zone", lambda: ZoneInfo("Australia/Brisbane"))
    monkeypatch.setattr(service, "USER_WAIT", timedelta(0))

    async def record(**kwargs):
        log.setdefault("audit", []).append(kwargs)

    monkeypatch.setattr(service.audit_service, "record", record)
    return SimpleNamespace(log=log, users=users, contacts=contacts, asset=asset, members=members)


async def _deliver(last_seen=NOW - timedelta(days=3), device_id=1):
    await service.deliver(1, device_id, seen=NOW, offline_since=last_seen)


def test_messages_match_the_design():
    args = dict(seen=NOW, offline_since=NOW - timedelta(days=3), zone=ZoneInfo("Australia/Brisbane"))
    messages = service.build_messages("RECEPTION-PC", "Acme", signed_in="Jane", **args)
    assert messages.staff == "RECEPTION-PC (Acme) came online at 9:04 am after 3 days offline. Signed in: Jane."
    assert messages.outside == "RECEPTION-PC came online at 9:04 am."
    assert messages.ntfy == "RECEPTION-PC (Acme) came online at 9:04 am after 3 days offline."
    assert service.build_messages("PC", "Acme", signed_in="", **args).staff == (
        "PC (Acme) came online at 9:04 am after 3 days offline.")
    args["offline_since"] = None
    assert service.build_messages("PC", "", signed_in="", **args).staff == "PC came online at 9:04 am."


@pytest.mark.parametrize(
    ("away", "text"),
    [(timedelta(minutes=5), "5 minutes"), (timedelta(minutes=1), "1 minute"), (timedelta(minutes=119), "1 hour"),
     (timedelta(hours=23), "23 hours"), (timedelta(hours=47), "1 day"), (timedelta(days=12), "12 days")],
)
def test_time_away_reads_naturally(away, text):
    assert service.time_away(away) == text


@pytest.mark.anyio
async def test_each_audience_gets_only_its_own_message(sent):
    await _save("once", channels=service.CHANNELS, recipients=[
        {"user_id": 4}, {"staff_id": 7}, {"name": "Pat", "email": "pat@example.net", "mobile": "+61400000009"}])
    await repo.claim(1, seen=NOW, min_offline_minutes=15)

    await repo.db.execute("INSERT INTO tray_devices VALUES (1, 1, 'active', 'Jane', 1, ?)", (NOW + timedelta(seconds=2),))
    await _deliver()

    emails = {to[0]: text for to, _subject, text, _html in sent.log["email"]}
    assert set(emails) == {"sam@example.com", "jo@example.com", "pat@example.net"}
    assert "Signed in: Jane." in emails["sam@example.com"]
    assert "https://portal.example.com/assets/1" in emails["sam@example.com"]
    texts = {to[0]: text for to, text in sent.log["sms"]}
    assert "https://portal.example.com/assets/1" in texts["+61400000001"]
    outside = [emails["jo@example.com"], emails["pat@example.net"], texts["+61400000007"], texts["+61400000009"]]
    assert set(outside) == {"RECEPTION-PC came online at 9:04 am."}
    for to, subject, _text, html in sent.log["email"]:
        assert len(to) == 1  # nobody sees who else was told
        if to != ["sam@example.com"]:
            assert not any(word in subject + html for word in ("Jane", "Acme", "portal.example.com"))
    assert [n["user_id"] for n in sent.log["in_app"]] == [4]
    assert sent.log["in_app"][0]["metadata"] == {"asset_id": 1, "url": "/assets/1"}
    assert len(sent.log["ntfy"]) == 1
    assert "Jane" not in str(sent.log["ntfy"]) and "portal.example.com" not in str(sent.log["ntfy"])

    saved = await repo.get(1)
    assert saved["mode"] == "off"
    assert saved["last_result"]["channels"]["email"] == {"sent": 3, "failed": 0, "missing": 0}
    assert not any(value in str(sent.log["audit"]) for value in ("sam@", "pat@", "+614"))


@pytest.mark.anyio
async def test_the_name_from_before_shutdown_is_not_used(sent):
    await _save(channels=["in_app"], recipients=[{"user_id": 4}])
    # Last reported before the device went off, and never since.
    await repo.db.execute("INSERT INTO tray_devices VALUES (1, 1, 'active', 'Jane', 1, ?)", (NOW - timedelta(days=3),))
    await _deliver()
    assert "Signed in" not in sent.log["in_app"][0]["message"]


@pytest.mark.anyio
async def test_people_who_should_no_longer_hear_are_skipped(sent):
    await _save(channels=["email"], recipients=[{"user_id": 4}, {"user_id": 5}, {"staff_id": 7}, {"user_id": 99}])
    sent.users[4]["is_active"] = 0
    sent.members.clear()  # Kim no longer has access to this company's assets
    sent.contacts[7]["is_ex_staff"] = 1
    await _deliver()
    assert sent.log["email"] == []
    assert (await repo.get(1))["mode"] == "always"


@pytest.mark.anyio
async def test_a_contact_moved_to_another_company_is_skipped(sent):
    await _save(channels=["email"], recipients=[{"staff_id": 7}])
    sent.contacts[7]["company_id"] = 8
    await _deliver()
    assert sent.log["email"] == []


@pytest.mark.anyio
async def test_one_person_chosen_twice_is_told_once(sent):
    await _save(channels=["email", "sms"], recipients=[
        {"name": "Sam", "email": "SAM@example.com", "mobile": "+61400000001"}, {"user_id": 4}])
    await _deliver()
    assert len(sent.log["email"]) == 1 and len(sent.log["sms"]) == 1
    assert "(Acme)" in sent.log["email"][0][2]  # the fuller staff message wins


@pytest.mark.anyio
async def test_a_broken_channel_does_not_stop_the_others(sent, monkeypatch):
    await _save("once", channels=["sms", "email", "ntfy"], recipients=[{"user_id": 4}, {"user_id": 5}])

    async def broken(**_):
        raise RuntimeError("gateway down")

    async def ntfy_off(*_args, **_kwargs):
        return {"status": "skipped", "reason": "Module disabled"}

    monkeypatch.setattr(service.sms_service, "send_sms", broken)
    monkeypatch.setattr(service.modules_service, "trigger_module", ntfy_off)
    await repo.claim(1, seen=NOW, min_offline_minutes=15)
    await _deliver()
    saved = await repo.get(1)
    assert saved["mode"] == "off"
    assert saved["last_result"]["channels"] == {
        "sms": {"sent": 0, "failed": 1, "missing": 1},  # Kim has no mobile number
        "email": {"sent": 2, "failed": 0, "missing": 0},
        "ntfy": {"sent": 0, "failed": 1, "missing": 0},
    }


@pytest.mark.anyio
async def test_next_time_only_stays_on_when_nothing_was_sent(sent, monkeypatch):
    await _save("once", channels=["email"], recipients=[{"user_id": 4}])

    async def not_configured(**_):
        return False, None

    monkeypatch.setattr(service.email_service, "send_email", not_configured)
    await repo.claim(1, seen=NOW, min_offline_minutes=15)
    await _deliver()
    assert (await repo.get(1))["mode"] == "once"


@pytest.fixture
def queued(sent, monkeypatch):
    calls: list = []
    monkeypatch.setattr(service, "queue_background_task", lambda factory, **_: calls.append(factory))
    return calls


def _back(minutes_away):
    last = None if minutes_away is None else NOW - timedelta(minutes=minutes_away)
    return power_repo.Return(last_seen=last, seen=NOW)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("mode", "away", "alerts"),
    [("always", 14, 0), ("always", 15, 1), ("once", 600, 1), ("off", 600, 0), ("always", None, 1)],
)
async def test_only_a_long_enough_absence_alerts(queued, mode, away, alerts):
    await _save(mode, recipients=[{"user_id": 4}])
    await service.device_returned(1, 1, _back(away))
    await service.device_returned(1, 1, _back(away))  # another worker
    assert len(queued) == alerts


@pytest.mark.anyio
async def test_reconnecting_after_myportal_was_down_is_quiet(queued, conn):
    await _save(recipients=[{"user_id": 4}])
    # MyPortal ran until an hour ago. This check-in arrives before the first
    # tick of the restarted process.
    conn.execute("INSERT INTO portal_uptime_periods (started_at, last_tick_at) VALUES (?, ?)",
                 ("2026-12-01 00:00:00", (NOW - timedelta(minutes=60)).isoformat(" ")))
    await service.device_returned(1, 1, _back(60))
    assert queued == []
    # One that was already off well before that still alerts.
    await service.device_returned(1, 1, _back(600))
    assert len(queued) == 1


@pytest.mark.anyio
async def test_archived_assets_never_alert(queued, sent):
    await _save(recipients=[{"user_id": 4}])
    sent.asset["archived_at"] = "2026-12-01 00:00:00"
    await service.device_returned(1, 1, _back(600))
    assert queued == []


@pytest.mark.anyio
async def test_a_tray_check_in_raises_the_alert_and_never_fails(queued, conn, monkeypatch):
    await _save(recipients=[{"user_id": 4}])
    conn.execute("INSERT INTO tray_devices VALUES (1, 1, 'active', 'Jane', 1, NULL)")
    await power_repo.record_tray_check_in(1, NOW)
    assert len(queued) == 1

    async def broken(*_args):
        raise RuntimeError("no table yet")

    monkeypatch.setattr(service, "device_returned", broken)
    await power_repo.record_tray_check_in(1, NOW + timedelta(days=1))
    assert conn.execute("SELECT COUNT(*) FROM asset_power_sessions").fetchone()[0] == 2


# --------------------------------------------------------------------------- #
# Checking what was entered
# --------------------------------------------------------------------------- #


def _payload(**changes):
    return {"mode": "once", "min_offline_minutes": 60, "channels": ["email"], "user_ids": [4],
            "staff_ids": [], "contacts": [], **changes}


@pytest.mark.anyio
async def test_parse_tidies_what_was_entered(sent):
    parsed = await service.parse(_payload(
        channels=["sms", "email", "email"], user_ids=["4", 4], staff_ids=["7"],
        contacts=[{"name": " Pat ", "email": " Pat@Example.net ", "mobile": "0400 000 009"},
                  {"name": "", "email": "", "mobile": ""}]), company_id=3)
    assert parsed == {
        "mode": "once", "min_offline_minutes": 60, "channels": ["email", "sms"],
        "recipients": [{"user_id": 4}, {"staff_id": 7},
                       {"name": "Pat", "email": "Pat@example.net", "mobile": "+61400000009"}],
    }


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"mode": "sometimes"}, "mode"),
        ({"min_offline_minutes": 7}, "min_offline_minutes"),
        ({"channels": ["pigeon"]}, "channels"),
        ({"channels": []}, "channels"),
        ({"user_ids": []}, "recipients"),
        ({"channels": ["sms"], "user_ids": [5]}, "recipients"),  # nobody has a mobile
        ({"channels": ["in_app"], "user_ids": [], "staff_ids": [7]}, "recipients"),
        ({"channels": ["in_app", "ntfy"], "staff_ids": [7]}, "channels"),  # Jo would never hear
        ({"user_ids": [99]}, "recipients"),
        ({"staff_ids": [99]}, "recipients"),
        ({"contacts": [{"name": "Pat"}]}, "contacts"),
        ({"contacts": [{"email": "not an address"}]}, "contacts"),
        ({"contacts": [{"mobile": "12"}]}, "contacts"),
        ({"contacts": [{"email": f"p{n}@example.net"} for n in range(11)]}, "contacts"),
        ({"staff_ids": [7], "contacts": [{"email": f"p{n}@example.net"} for n in range(10)]}, "contacts"),
    ],
)
async def test_parse_refuses_what_cannot_work(sent, changes, field):
    with pytest.raises(service.AlertError) as error:
        await service.parse(_payload(**changes), company_id=3)
    assert error.value.field == field


@pytest.mark.anyio
async def test_parse_refuses_people_from_another_company(sent):
    with pytest.raises(service.AlertError):
        await service.parse(_payload(staff_ids=[7]), company_id=8)
    with pytest.raises(service.AlertError):
        await service.parse(_payload(user_ids=[5]), company_id=8)


@pytest.mark.anyio
async def test_turning_off_never_needs_a_recipient(sent):
    parsed = await service.parse(_payload(mode="off", user_ids=[], channels=[]), company_id=3)
    assert parsed["mode"] == "off" and parsed["recipients"] == []


@pytest.mark.anyio
async def test_a_channel_that_was_since_switched_off_can_still_be_saved(sent, monkeypatch):
    async def status():
        return {key: {"label": key, "available": key != "sms", "reason": "Not set up"} for key in service.CHANNELS}

    monkeypatch.setattr(service, "channel_status", status)
    parsed = await service.parse(_payload(channels=["email", "sms"]), company_id=3)
    assert parsed["channels"] == ["email", "sms"]
    with pytest.raises(service.AlertError) as error:
        await service.parse(_payload(channels=["sms"]), company_id=3)
    assert error.value.field == "channels"


@pytest.mark.anyio
async def test_channels_say_why_they_cannot_be_used(monkeypatch):
    async def get_module(slug, *, redact=True):
        return {"enabled": slug == "ntfy", "settings": {"topic": ""}}

    monkeypatch.setattr(service.modules_service, "get_module", get_module)
    monkeypatch.setattr(service, "get_settings", lambda: SimpleNamespace(
        smtp_host="mail.example.com", sms_endpoint=None, sms_auth=None))
    monkeypatch.setattr(service.sms_gate_sending, "is_enabled", lambda: False)
    status = await service.channel_status()
    assert {key: value["available"] for key, value in status.items()} == {
        "in_app": True, "email": True, "sms": False, "ntfy": False}
    assert status["sms"]["reason"] and status["ntfy"]["reason"]
