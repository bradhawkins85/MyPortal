from datetime import datetime, timedelta

import pytest

from app.services import rmm_rustdesk_conversion as conversion

NOW = datetime(2026, 12, 9, 12, 0, 0)


class FakeRepo:
    def __init__(self, running=(), due=(), busy=False, live=False):
        self.running, self.due, self.busy, self.live = list(running), list(due), busy, live
        self.calls = []

    async def seed(self, now): self.calls.append(("seed",))
    async def list_running(self): return self.running
    async def list_due(self, now, limit): return self.due
    async def mark_running(self, agent_id, run_id): self.calls.append(("running", agent_id, run_id))
    async def mark_done(self, agent_id, outcome): self.calls.append(("done", agent_id, outcome))
    async def agent_has_active_run(self, agent_id): return self.busy
    async def asset_has_live_session(self, asset_id, now=None): return self.live

    async def mark_retry(self, agent_id, *, next_attempt_at, error, count_attempt):
        self.calls.append(("retry", agent_id, next_attempt_at, error, count_attempt))


@pytest.fixture
def wire(monkeypatch):
    def apply(repo, run=None, agent=None):
        monkeypatch.setattr(conversion, "repo", repo)

        async def get_run(run_id): return run

        async def get_agent(agent_id):
            return agent if agent is not None else {"id": agent_id, "status": "active", "os": "windows", "asset_id": 7, "company_id": 1}

        queued = []

        async def queue(agent):
            queued.append(agent["id"])
            return 900

        monkeypatch.setattr(conversion.rmm_repo, "get_run", get_run)
        monkeypatch.setattr(conversion.rmm_repo, "get_agent", get_agent)
        monkeypatch.setattr(conversion, "_queue", queue)
        return queued
    return apply


def test_backoff_doubles_up_to_a_day():
    assert conversion.retry_delay(1) == timedelta(minutes=15)
    assert conversion.retry_delay(2) == timedelta(minutes=30)
    assert conversion.retry_delay(4) == timedelta(hours=2)
    assert conversion.retry_delay(50) == timedelta(hours=24)


def test_outcome_reads_the_last_marker():
    assert conversion.outcome_of("x\nRUSTDESK_CONVERSION: converted\n") == "converted"
    assert conversion.outcome_of("no marker") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["managed", "converted", "absent"])
async def test_completed_run_with_a_marker_finishes_the_device(wire, outcome):
    repo = FakeRepo(running=[{"agent_id": 1, "last_run_id": 5, "attempts": 2}])
    wire(repo, run={"status": "completed", "stdout": f"RUSTDESK_CONVERSION: {outcome}"})
    await conversion.process(NOW)
    assert ("done", 1, outcome) in repo.calls


@pytest.mark.asyncio
async def test_failed_run_is_retried_later_with_a_longer_delay(wire):
    repo = FakeRepo(running=[{"agent_id": 1, "last_run_id": 5, "attempts": 2}])
    wire(repo, run={"status": "failed", "error_message": "Chocolatey returned 1603", "stdout": ""})
    await conversion.process(NOW)
    assert ("retry", 1, NOW + timedelta(hours=1), "Chocolatey returned 1603", True) in repo.calls


@pytest.mark.asyncio
async def test_completed_run_without_a_marker_counts_as_a_failure(wire):
    repo = FakeRepo(running=[{"agent_id": 1, "last_run_id": 5, "attempts": 0}])
    wire(repo, run={"status": "completed", "stdout": "hello"})
    await conversion.process(NOW)
    retry = next(call for call in repo.calls if call[0] == "retry")
    assert retry[2] == NOW + timedelta(minutes=15) and retry[4] is True


@pytest.mark.asyncio
async def test_expired_run_does_not_count_as_a_failure(wire):
    repo = FakeRepo(running=[{"agent_id": 1, "last_run_id": 5, "attempts": 3}])
    wire(repo, run={"status": "expired"})
    await conversion.process(NOW)
    retry = next(call for call in repo.calls if call[0] == "retry")
    assert retry[2] == NOW + conversion.OFFLINE_DELAY and retry[4] is False


@pytest.mark.asyncio
async def test_run_still_in_progress_is_left_alone(wire):
    repo = FakeRepo(running=[{"agent_id": 1, "last_run_id": 5, "attempts": 0}])
    wire(repo, run={"status": "running"})
    await conversion.process(NOW)
    assert [call[0] for call in repo.calls] == ["seed"]


@pytest.mark.asyncio
async def test_due_device_is_queued(wire):
    repo = FakeRepo(due=[{"agent_id": 1, "attempts": 0}])
    queued = wire(repo)
    await conversion.process(NOW)
    assert queued == [1] and ("running", 1, 900) in repo.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("busy,live", [(True, False), (False, True)])
async def test_busy_device_or_live_session_is_deferred_without_counting(wire, busy, live):
    repo = FakeRepo(due=[{"agent_id": 1, "attempts": 0}], busy=busy, live=live)
    queued = wire(repo)
    await conversion.process(NOW)
    retry = next(call for call in repo.calls if call[0] == "retry")
    assert queued == [] and retry[2] == NOW + conversion.BUSY_DELAY and retry[4] is False


@pytest.mark.asyncio
async def test_non_windows_or_inactive_agent_is_never_queued(wire):
    repo = FakeRepo(due=[{"agent_id": 1, "attempts": 0}])
    queued = wire(repo, agent={"id": 1, "status": "active", "os": "linux", "asset_id": 7, "company_id": 1})
    await conversion.process(NOW)
    assert queued == []


# --- queries, run against the same SQLite schema the RMM tests use -----------

from pathlib import Path  # noqa: E402

from app.repositories import rmm_rustdesk_conversions as real_repo  # noqa: E402
from tests.test_rmm_scripts import ROOT, _enrol, anyio_backend, sqlite_db  # noqa: E402,F401 - fixtures


@pytest.mark.anyio
async def test_seed_picks_windows_agents_with_rustdesk_once(sqlite_db, monkeypatch):
    from app.core.database import db as real_db

    monkeypatch.setattr(real_repo, "db", sqlite_db)
    sql = real_db._adapt_sql_for_sqlite((ROOT / "migrations/633_rmm_rustdesk_conversions.sql").read_text())
    for statement in [part for part in sql.split(";") if part.strip()]:
        await sqlite_db.execute(statement)
    first, _ = await _enrol(None, tray_id=5, asset_id=10, uid="agent-uid-0001")
    await _enrol(None, tray_id=6, asset_id=11, uid="agent-uid-0002")
    await sqlite_db.execute(
        "INSERT INTO rmm_device_software (agent_id, name) VALUES (%s, %s)", (first["agent_id"], "RustDesk"),
    )
    await real_repo.seed(NOW)
    await real_repo.seed(NOW)
    rows = await sqlite_db.fetch_all("SELECT agent_id, status FROM rmm_rustdesk_conversions", ())
    assert [(row["agent_id"], row["status"]) for row in rows] == [(first["agent_id"], "pending")]
    assert len(await real_repo.list_due(NOW + timedelta(seconds=1), 10)) == 1
    await real_repo.mark_retry(first["agent_id"], next_attempt_at=NOW + timedelta(hours=1), error="x", count_attempt=True)
    assert await real_repo.list_due(NOW + timedelta(seconds=1), 10) == []
    assert not await real_repo.agent_has_active_run(first["agent_id"])
    assert not await real_repo.asset_has_live_session(10, NOW)
