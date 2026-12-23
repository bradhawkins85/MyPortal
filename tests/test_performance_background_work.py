"""Guards for background work and per-request overhead that used to repeat."""

import asyncio
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from redis.exceptions import RedisError

from app.core import request_stats
from app.repositories import audit_logs, email_match, licenses
from app.security.maintenance import MaintenanceMiddleware
from app.security.rate_limiter import SimpleRateLimiter
from app.services import automations, m365_jobs, rate_limit_store, singleton_jobs
from app.services.realtime import RefreshNotifier
from app.services.scheduler import SchedulerService

NOW = datetime(2026, 1, 10, tzinfo=timezone.utc)


# --- Automation scan -------------------------------------------------------


def _random_filter(rng: random.Random, depth: int = 0):
    kind = rng.choice(["match", "bare", "operator", "any", "all", "not"] if depth < 3 else ["match", "bare"])
    if kind in {"any", "all"}:
        return {kind: [_random_filter(rng, depth + 1) for _ in range(rng.randint(0, 3))]}
    if kind == "not":
        return {"not": _random_filter(rng, depth + 1)}
    conditions = {}
    for _ in range(rng.randint(0, 2)):
        field, values = rng.choice(
            [
                ("ticket.status", ["open", "closed"]),
                ("status", ["open", "closed"]),
                ("ticket.priority", ["high", ["high", "low"]]),
                ("ticket.age_hours", [1, 24, 72]),
                ("ticket.company_id", [1, 2, None]),
                ("ticket.company.name", ["Acme", "Other"]),
                ("ticket.requester_email", ["a@x.test"]),
                ("business_hours.global_open", [True, False]),
            ]
        )
        conditions[field] = rng.choice(values)
    if kind == "bare":
        return conditions
    return {rng.choice(["equals", "not_equals", "in", "greater_than", "contains"]) if kind == "operator" else "match": conditions}


def test_early_filter_never_disagrees_with_the_full_one():
    rng = random.Random(7)
    decided = {True: 0, False: 0}
    for _ in range(6000):
        filters = _random_filter(rng)
        ticket = automations._attach_ticket_age_context(
            {
                "id": 1,
                "status": rng.choice(["open", "closed"]),
                "priority": rng.choice(["high", "low"]),
                "company_id": rng.choice([1, 2, None]),
                "created_at": NOW - timedelta(hours=rng.choice([1, 24, 72])),
            },
            now=NOW,
        )
        early = automations._filters_match_stored_fields(filters, {"ticket": ticket})
        full = {
            "ticket": {**ticket, "company": {"name": rng.choice(["Acme", "Other"])}, "requester_email": "a@x.test"},
            "business_hours": {"global_open": rng.choice([True, False])},
        }
        if early is not None:
            assert early == automations._filters_match(filters, full), filters
            decided[early] += 1
    assert min(decided.values()) > 200


@pytest.mark.asyncio
async def test_scan_only_loads_details_for_tickets_that_can_match(monkeypatch):
    tickets = [{"id": 1, "status": "closed"}, {"id": 2, "status": "open"}, {"id": 3, "status": "closed"}]
    enrich = AsyncMock(side_effect=lambda ticket: ticket)
    monkeypatch.setattr(automations, "_list_ticket_automation_scan_candidates", AsyncMock(return_value=tickets))
    monkeypatch.setattr(automations.tickets_service, "_enrich_ticket_context", enrich)

    await automations._scan_tickets_for_automation(
        {"id": 5, "trigger_filters": {"match": {"ticket.status": "open"}}}, limit=10
    )

    assert [call.args[0]["id"] for call in enrich.await_args_list] == [2]


# --- Scheduled jobs --------------------------------------------------------


@pytest.mark.asyncio
async def test_shared_interval_job_runs_in_one_worker_and_frees_the_lease_in_time(monkeypatch):
    service = SchedulerService()
    added = {}
    monkeypatch.setattr(service._scheduler, "add_job", lambda func, trigger, **options: added.update(func=func, **options))
    acquire = AsyncMock(side_effect=[True, False])
    monkeypatch.setattr(singleton_jobs, "acquire", acquire)
    job = AsyncMock(__name__="job")

    service._add_shared_interval_job(job, "probe", seconds=60)
    await added["func"]()
    await added["func"]()

    job.assert_awaited_once()
    assert (added["id"], added["seconds"], added["max_instances"]) == ("probe", 60, 1)
    # Shorter than the interval, so a stopped worker never costs a run.
    assert acquire.await_args.args == ("probe", 54)


@pytest.mark.asyncio
async def test_idle_job_worker_slows_down_and_wakes_for_new_work(monkeypatch):
    polls = []

    async def run_once():
        polls.append(asyncio.get_running_loop().time())
        return False

    monkeypatch.setattr(m365_jobs, "run_once", run_once)
    monkeypatch.setattr(m365_jobs, "POLL_SECONDS", 0.01)
    monkeypatch.setattr(m365_jobs, "IDLE_POLL_SECONDS", 30)
    m365_jobs.start_worker()
    try:
        await asyncio.sleep(0.5)
        # 0.01 s, then half as long again each time; not fifty polls.
        assert 3 <= len(polls) <= 10
        before = len(polls)
        m365_jobs._wake.set()
        await asyncio.sleep(0.005)
        assert len(polls) > before
    finally:
        await asyncio.wait_for(m365_jobs.stop_worker(), 1)


# --- Per-request overhead --------------------------------------------------


@pytest.mark.asyncio
async def test_maintenance_state_is_reused_only_while_nothing_is_happening(monkeypatch):
    state = {"maintenance": False}
    reads = []

    def read():
        reads.append(1)
        return state

    monkeypatch.setattr("app.security.maintenance.get_public_upgrade_state", read)
    middleware = MaintenanceMiddleware(AsyncMock(), page_path="unused")

    for _ in range(5):
        assert not (await middleware._upgrade_state()).get("maintenance")
    assert len(reads) == 1

    state = {"maintenance": True}
    middleware._idle_until = 0.0
    assert (await middleware._upgrade_state())["maintenance"]
    assert (await middleware._upgrade_state())["maintenance"]
    assert len(reads) == 3


@pytest.mark.asyncio
async def test_rate_limiter_forgets_idle_visitors(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr("app.security.rate_limiter.time.monotonic", lambda: clock[0])
    limiter = SimpleRateLimiter(limit=2, window_seconds=60)

    for number in range(50):
        await limiter.check(f"visitor-{number}")
    clock[0] += 61
    await limiter.check("current")

    assert set(limiter._events) == {"current"}


@pytest.mark.asyncio
async def test_rate_limiter_returns_to_redis_after_an_outage(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr("app.security.rate_limiter.time.monotonic", lambda: clock[0])
    acquire = AsyncMock(side_effect=RedisError("down"))
    monkeypatch.setattr(rate_limit_store, "acquire_slot", acquire)
    limiter = SimpleRateLimiter(limit=2, window_seconds=60, redis_client=object())

    assert (await limiter.check("a"))[0]
    assert (await limiter.check("a"))[0]
    # Still limited, in memory, and without asking Redis every time.
    assert not (await limiter.check("a"))[0]
    acquire.assert_awaited_once()

    clock[0] += 31
    acquire.side_effect = None
    acquire.return_value = (True, None)
    assert await limiter.check("a") == (True, None)
    assert acquire.await_count == 2


@pytest.mark.asyncio
async def test_one_stalled_browser_does_not_hold_up_the_rest(monkeypatch):
    monkeypatch.setattr("app.services.realtime._SEND_TIMEOUT_SECONDS", 0.05)
    received = asyncio.Event()

    async def stall(_payload):
        await asyncio.sleep(30)

    async def receive(_payload):
        received.set()

    stalled, healthy = MagicMock(send_json=stall, close=AsyncMock()), MagicMock(send_json=receive)
    notifier = RefreshNotifier()
    notifier._connections = {stalled: None, healthy: None}

    results = await asyncio.gather(notifier._deliver(stalled, {}), notifier._deliver(healthy, {}))

    assert received.is_set()
    assert results == [False, True]
    assert list(notifier._connections) == [healthy]
    # Closed, so the browser knows to reconnect.
    stalled.close.assert_awaited_once()


def test_request_stats_count_only_inside_a_request():
    request_stats._current.set(None)
    request_stats.record_query(1.0)
    stats = request_stats.begin()
    request_stats.record_query(0.25)
    request_stats.record_query(0.5)
    assert (stats.queries, stats.database_seconds) == (2, 0.75)


# --- Queries ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("sqlite", "expected"),
    [(True, "LOWER(s.email) = LOWER(%s)"), (False, "s.email = %s")],
)
def test_email_match_leaves_the_column_bare_on_mysql(monkeypatch, sqlite, expected):
    monkeypatch.setattr(email_match.db, "is_sqlite", lambda: sqlite)
    assert email_match.email_match("s.email") == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("call", "expected"),
    [
        (lambda: licenses.list_company_licenses(7), (7, 7, 7)),
        (lambda: licenses.get_license_by_company_and_sku(7, "SKU"), (7, 7, 7, "SKU")),
        (lambda: licenses.get_license_by_id(3), (3, 3, 3)),
        (lambda: licenses.list_all_licenses(), ()),
    ],
)
async def test_licence_queries_bind_every_placeholder(monkeypatch, call, expected):
    fetch = AsyncMock(return_value=[])
    monkeypatch.setattr(licenses.db, "fetch_one", fetch)
    monkeypatch.setattr(licenses.db, "fetch_all", fetch)
    await call()
    sql, *params = fetch.await_args.args
    assert tuple(params[0] if params else ()) == expected
    assert sql.count("%s") == len(expected)


@pytest.mark.asyncio
async def test_audit_count_reads_users_only_when_searching(monkeypatch):
    fetch_one = AsyncMock(return_value={"total": 4})
    monkeypatch.setattr(audit_logs.db, "fetch_one", fetch_one)

    assert await audit_logs.count_audit_logs() == 4
    assert "users" not in fetch_one.await_args.args[0]
    await audit_logs.count_audit_logs(search="sam")
    sql, params = fetch_one.await_args.args
    assert "u.email LIKE %s" in sql and sql.count("%s") == len(params)


def test_staff_email_index_migration_exists():
    sql = (Path(__file__).resolve().parents[1] / "migrations/673_staff_email_index.sql").read_text()
    assert "CREATE INDEX IF NOT EXISTS idx_staff_email ON staff (email)" in sql
