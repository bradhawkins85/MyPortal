"""Out-of-office replies MyPortal holds and sends when they start."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.repositories import m365_oof_schedules as repo
from app.schemas.m365_out_of_office import OutOfOfficeCreate, OutOfOfficeDisable
from app.services import m365_oof_schedules as service
from app.services import m365_out_of_office as oof_service
from tests.migration_schema import FakeDatabase

NOW = datetime(2026, 12, 23, 9, tzinfo=timezone.utc)
CHRISTMAS = (datetime(2026, 12, 24, 1, tzinfo=timezone.utc), datetime(2027, 1, 5, 1, tzinfo=timezone.utc))
NEW_YEAR = (datetime(2027, 1, 2, 1, tzinfo=timezone.utc), datetime(2027, 1, 9, 1, tzinfo=timezone.utc))


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class Database(FakeDatabase):
    async def execute_rowcount(self, sql, params=None):
        return self.connection.execute(sql.replace("%s", "?"), tuple(params or ())).rowcount

    async def execute_many(self, sql, params_seq):
        self.connection.executemany(sql.replace("%s", "?"), [tuple(params) for params in params_seq])


class Tenant:
    """Stands in for Microsoft 365: what was sent, and who currently fails."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
        self.failing: dict[str, str] = {}
        self.mailboxes = ["amy@example.com", "ben@example.com"]

    async def get_mailboxes(self, company_id, mailbox_type):
        return [{"user_principal_name": name} for name in self.mailboxes]

    async def patch(self, token, mailboxes, setting):
        reply = setting["automaticRepliesSetting"]
        results = []
        for mailbox in mailboxes:
            error = self.failing.get(mailbox)
            if error is None:
                self.sent.append((mailbox.lower(), reply.get("internalReplyMessage") or reply["status"]))
            results.append({"mailbox": mailbox, "success": error is None, "error": error})
        return results


@pytest.fixture
def database(monkeypatch):
    fake = Database()
    fake.add("companies", id=7, name="Example Co")
    fake.add("users", id=3, email="tech@example.com")
    monkeypatch.setattr(repo, "db", fake)
    return fake


@pytest.fixture
def tenant(monkeypatch, database):
    fake = Tenant()
    monkeypatch.setattr(oof_service.m365_repo, "get_mailboxes", fake.get_mailboxes)
    monkeypatch.setattr(oof_service.companies_repo, "get_email_domains_for_company", AsyncMock(return_value=["example.com"]))
    monkeypatch.setattr(oof_service.m365_service, "acquire_access_token", AsyncMock(return_value="token"))
    monkeypatch.setattr(oof_service, "_patch_mailbox_settings", fake.patch)
    return fake


@pytest.fixture
def alerts(monkeypatch):
    emit = AsyncMock()
    monkeypatch.setattr(service.notifications_service, "emit_notification", emit)
    monkeypatch.setattr(service.companies_repo, "get_company_by_id", AsyncMock(return_value={"name": "Example Co"}))
    return emit


@pytest.fixture(autouse=True)
def audit(monkeypatch):
    record = AsyncMock()
    monkeypatch.setattr(service.audit_service, "record", record)
    return record


def _payload(message="Christmas", window=CHRISTMAS, mailboxes=("amy@example.com",), **extra):
    return OutOfOfficeCreate(
        mailboxes=list(mailboxes), start_time=window[0], end_time=window[1], internal_message=message, **extra
    )


async def _schedule(*args, company_id=7, now=NOW, **kwargs):
    return await service.create_schedule(company_id, 3, _payload(*args, **kwargs), now=now)


def _statuses(schedule):
    return {row["mailbox"]: row["status"] for row in schedule["mailboxes"]}


def test_migration_is_expand_and_idempotent():
    (path,) = Path("migrations").glob("*_m365_oof_schedules.sql")
    sql = path.read_text(encoding="utf-8")
    assert sql.startswith("-- phase: expand\n")
    assert sql.count("CREATE TABLE IF NOT EXISTS") == 2


@pytest.mark.anyio
async def test_nothing_is_sent_until_the_reply_starts(tenant, alerts):
    schedule = await _schedule(mailboxes=["Amy@example.com", "ben@example.com"])

    assert (await service.process_due(now=CHRISTMAS[0] - timedelta(minutes=1)))["applied"] == 0
    assert tenant.sent == []
    assert schedule["start_time"] == CHRISTMAS[0]
    assert _statuses(schedule) == {"amy@example.com": "pending", "ben@example.com": "pending"}

    assert (await service.process_due(now=CHRISTMAS[0]))["applied"] == 2
    assert tenant.sent == [("amy@example.com", "Christmas"), ("ben@example.com", "Christmas")]
    # Sent once only, and no longer listed as upcoming.
    await service.process_due(now=CHRISTMAS[0] + timedelta(minutes=1))
    assert len(tenant.sent) == 2
    assert await service.list_schedules(7) == []
    alerts.assert_not_awaited()


@pytest.mark.anyio
async def test_christmas_reply_then_a_different_one_for_one_person(tenant, alerts):
    await _schedule(mailboxes=["amy@example.com", "ben@example.com"])
    await _schedule("Back part-time", NEW_YEAR)

    await service.process_due(now=CHRISTMAS[0])
    await service.process_due(now=NEW_YEAR[0])

    assert tenant.sent == [
        ("amy@example.com", "Christmas"), ("ben@example.com", "Christmas"), ("amy@example.com", "Back part-time"),
    ]


@pytest.mark.anyio
async def test_after_downtime_only_the_newest_due_reply_is_sent(tenant, alerts):
    first = await _schedule(mailboxes=["amy@example.com", "ben@example.com"])
    await _schedule("Back part-time", NEW_YEAR)

    await service.process_due(now=NEW_YEAR[0] + timedelta(hours=1))

    assert sorted(tenant.sent) == [("amy@example.com", "Back part-time"), ("ben@example.com", "Christmas")]
    assert _statuses(await repo.get(7, first["id"])) == {"amy@example.com": "superseded", "ben@example.com": "applied"}


@pytest.mark.anyio
async def test_a_late_retry_never_overwrites_a_newer_reply(tenant, alerts):
    older = await _schedule()
    await _schedule("Newer", (CHRISTMAS[0] + timedelta(minutes=1), CHRISTMAS[1]))
    tenant.failing = {"amy@example.com": "throttled"}
    await service.process_due(now=CHRISTMAS[0])
    tenant.failing = {}
    await service.process_due(now=CHRISTMAS[0] + timedelta(minutes=2))
    await service.process_due(now=CHRISTMAS[0] + timedelta(hours=1))

    assert tenant.sent == [("amy@example.com", "Newer")]
    assert _statuses(await repo.get(7, older["id"])) == {"amy@example.com": "superseded"}


@pytest.mark.anyio
@pytest.mark.parametrize("fix", ["set", "disable"])
async def test_a_change_made_by_hand_stops_the_retry_but_keeps_later_replies(tenant, alerts, monkeypatch, fix):
    await _schedule()
    await _schedule("Back part-time", NEW_YEAR)
    tenant.failing = {"amy@example.com": "throttled"}
    await service.process_due(now=CHRISTMAS[0])
    tenant.failing = {}
    monkeypatch.setattr(oof_service, "_utcnow", lambda: CHRISTMAS[0] + timedelta(seconds=30))

    if fix == "set":
        await oof_service.set_automatic_replies(7, _payload("By hand"))
    else:
        await oof_service.disable_automatic_replies(7, OutOfOfficeDisable(mailboxes=["Amy@example.com"]))
    tenant.sent.clear()
    await service.process_due(now=CHRISTMAS[0] + timedelta(hours=3))
    assert tenant.sent == []

    await service.process_due(now=NEW_YEAR[0])
    assert tenant.sent == [("amy@example.com", "Back part-time")]


@pytest.mark.anyio
async def test_a_removed_mailbox_fails_alone_after_retries_and_notifies_once(tenant, alerts):
    schedule = await _schedule(mailboxes=["amy@example.com", "ben@example.com"])
    tenant.mailboxes = ["amy@example.com"]

    when = CHRISTMAS[0]
    for _ in range(len(service.RETRY_DELAYS) + 3):
        await service.process_due(now=when)
        when += timedelta(hours=1)

    assert tenant.sent == [("amy@example.com", "Christmas")]
    (open_schedule,) = await service.list_schedules(7)
    assert _statuses(open_schedule) == {"amy@example.com": "applied", "ben@example.com": "failed"}
    alerts.assert_awaited_once()
    assert alerts.await_args.kwargs["event_type"] == service.FAILURE_EVENT
    assert alerts.await_args.kwargs["user_id"] == 3
    assert "ben@example.com" in alerts.await_args.kwargs["message"]

    tenant.mailboxes = ["amy@example.com", "ben@example.com"]
    await service.retry_schedule(7, 3, schedule["id"], now=when)
    await service.process_due(now=when)
    assert tenant.sent[-1] == ("ben@example.com", "Christmas")
    assert await service.list_schedules(7) == []


@pytest.mark.anyio
async def test_retries_wait_longer_each_time(tenant, alerts):
    await _schedule()
    tenant.failing = {"amy@example.com": "throttled"}
    await service.process_due(now=CHRISTMAS[0])
    tenant.failing = {}
    await service.process_due(now=CHRISTMAS[0] + timedelta(seconds=30))
    assert tenant.sent == []
    await service.process_due(now=CHRISTMAS[0] + timedelta(minutes=1))
    assert tenant.sent == [("amy@example.com", "Christmas")]
    alerts.assert_not_awaited()


@pytest.mark.anyio
async def test_token_failure_is_retried_and_does_not_block_other_companies(tenant, alerts, monkeypatch):
    await _schedule()
    await _schedule("Other company", company_id=8)

    async def token(company_id, **_):
        if company_id == 7:
            raise RuntimeError("boom")
        return "token"

    monkeypatch.setattr(oof_service.m365_service, "acquire_access_token", token)
    result = await service.process_due(now=CHRISTMAS[0])
    assert tenant.sent == [("amy@example.com", "Other company")]
    assert result == {"applied": 1, "retrying": 1, "failed": 0, "missed": 0}


@pytest.mark.anyio
async def test_reply_that_already_ended_is_reported_not_sent(tenant, alerts):
    await _schedule()
    result = await service.process_due(now=CHRISTMAS[1])
    assert tenant.sent == []
    assert result["missed"] == 1
    alerts.assert_awaited_once()
    (missed,) = await service.list_schedules(7)
    assert _statuses(missed) == {"amy@example.com": "missed"}
    with pytest.raises(ValueError, match="already ended"):
        await service.retry_schedule(7, 3, missed["id"], now=CHRISTMAS[1])
    await service.cancel_schedule(7, 3, missed["id"])
    assert await service.list_schedules(7) == []


@pytest.mark.anyio
async def test_edit_replaces_people_and_details_until_it_starts(tenant, alerts, audit):
    schedule = await _schedule()
    updated = await service.update_schedule(
        7, 4, schedule["id"], _payload("Changed", NEW_YEAR, ["ben@example.com"]), now=NOW
    )
    assert _statuses(updated) == {"ben@example.com": "pending"}
    assert (updated["internal_message"], updated["start_time"], updated["scheduled_by"]) == ("Changed", NEW_YEAR[0], 4)
    with pytest.raises(ValueError, match="already started"):
        await service.update_schedule(7, 4, schedule["id"], _payload("Late", NEW_YEAR), now=NEW_YEAR[0])
    assert all("Changed" not in str(call.kwargs) for call in audit.await_args_list)


@pytest.mark.anyio
async def test_start_must_be_in_the_future_and_mailboxes_known(tenant):
    with pytest.raises(ValueError, match="in the future"):
        await _schedule(now=CHRISTMAS[0])
    with pytest.raises(ValueError, match="Unknown user mailbox"):
        await _schedule(mailboxes=["stranger@example.com"])


@pytest.mark.anyio
async def test_cancelled_reply_is_never_sent(tenant, alerts):
    schedule = await _schedule()
    await service.cancel_schedule(7, 3, schedule["id"])
    await service.process_due(now=CHRISTMAS[0])
    assert tenant.sent == []
    assert await service.list_schedules(7) == []


@pytest.mark.anyio
async def test_another_companys_schedule_is_not_found(tenant):
    schedule = await _schedule()
    with pytest.raises(LookupError):
        await service.get_schedule(8, schedule["id"])
    with pytest.raises(LookupError):
        await service.cancel_schedule(8, 3, schedule["id"])
    with pytest.raises(LookupError):
        await service.retry_schedule(8, 3, schedule["id"], now=NOW)
    with pytest.raises(LookupError):
        await service.update_schedule(8, 3, schedule["id"], _payload(), now=NOW)
    assert await service.list_schedules(8) == []
    assert _statuses(await service.get_schedule(7, schedule["id"])) == {"amy@example.com": "pending"}


@pytest.mark.anyio
async def test_leaver_is_removed_from_every_queued_reply(tenant, alerts):
    await _schedule(mailboxes=["amy@example.com", "ben@example.com"])
    await _schedule("Back part-time", NEW_YEAR)
    assert await service.cancel_for_mailboxes(7, ["Amy@Example.com", "", None]) == 2
    await service.process_due(now=NEW_YEAR[0])
    assert tenant.sent == [("ben@example.com", "Christmas")]
