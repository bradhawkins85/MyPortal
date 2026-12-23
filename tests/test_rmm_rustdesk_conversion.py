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

        async def queue(agent, *, expires_at):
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


# --- RustDesk installations page ---------------------------------------------


async def _conversion_table(sqlite_db, monkeypatch):
    from app.core.database import db as real_db

    monkeypatch.setattr(real_repo, "db", sqlite_db)
    sql = real_db._adapt_sql_for_sqlite((ROOT / "migrations/633_rmm_rustdesk_conversions.sql").read_text())
    for statement in [part for part in sql.split(";") if part.strip()]:
        await sqlite_db.execute(statement)


@pytest.mark.anyio
async def test_installations_list_versions_and_kind(sqlite_db, monkeypatch):
    await _conversion_table(sqlite_db, monkeypatch)
    legacy, _ = await _enrol(None, tray_id=5, asset_id=10, uid="agent-uid-0001")
    choco, _ = await _enrol(None, tray_id=6, asset_id=11, uid="agent-uid-0002")
    without, _ = await _enrol(None, tray_id=7, asset_id=20, uid="agent-uid-0003")
    for agent_id, version in ((legacy["agent_id"], "1.4.9"), (choco["agent_id"], "1.4.10")):
        await sqlite_db.execute(
            "INSERT INTO rmm_device_software (agent_id, name, version) VALUES (%s, %s, %s)", (agent_id, "RustDesk", version),
        )
    await sqlite_db.execute("INSERT INTO rmm_device_software (agent_id, name) VALUES (%s, %s)", (without["agent_id"], "Notepad++"))
    await real_repo.seed(NOW)
    await real_repo.mark_done(choco["agent_id"], "converted")

    report = await conversion.list_installations()
    by_agent = {item["agent_id"]: item for item in report["devices"]}
    assert set(by_agent) == {legacy["agent_id"], choco["agent_id"]}
    assert by_agent[legacy["agent_id"]]["installation_label"] == "Legacy"
    assert by_agent[legacy["agent_id"]]["can_convert"] and by_agent[legacy["agent_id"]]["name"] == "PC-01"
    assert by_agent[choco["agent_id"]]["installation_label"] == "Chocolatey"
    assert not by_agent[choco["agent_id"]]["can_convert"]
    assert [group["version"] for group in report["versions"]] == ["1.4.10", "1.4.9"]
    assert (report["total"], report["chocolatey"], report["legacy"]) == (2, 1, 1)


@pytest.mark.anyio
async def test_convert_now_restarts_the_conversion_and_queues_it(sqlite_db, monkeypatch):
    await _conversion_table(sqlite_db, monkeypatch)
    agent, _ = await _enrol(None, tray_id=5, asset_id=10, uid="agent-uid-0001")
    mac, _ = await _enrol(None, tray_id=6, asset_id=11, uid="agent-uid-0002", os_name="macos")
    agent_id = agent["agent_id"]
    await real_repo.request_now([agent_id], NOW)
    await real_repo.mark_retry(agent_id, next_attempt_at=NOW + timedelta(hours=8), error="failed", count_attempt=True)
    queued = []

    async def queue(row, *, expires_at):
        queued.append(row["id"])
        return 4242

    monkeypatch.setattr(conversion, "_queue", queue)
    result = await conversion.convert_now([agent_id, mac["agent_id"], 999, agent_id], NOW)
    assert result == {"queued": [agent_id], "skipped": [mac["agent_id"], 999]}
    assert queued == [agent_id]
    row = await real_repo.get(agent_id)
    assert (row["status"], row["last_run_id"], row["attempts"], row["last_error"]) == ("running", 4242, 0, None)
    # A conversion already under way is left alone.
    result = await conversion.convert_now([agent_id], NOW)
    assert result == {"queued": [], "skipped": [agent_id]}
    assert queued == [agent_id]


def test_conversion_labels():
    describe = conversion._describe
    base = {"agent_id": 1, "os": "windows", "hostname": "PC"}
    assert describe({**base, "conversion_status": None})["conversion_label"] == "Not checked yet"
    assert describe({**base, "conversion_status": "pending", "last_error": "x"})["conversion_label"] == "Retrying"
    managed = describe({**base, "conversion_status": "done", "outcome": "managed"})
    assert managed["installation"] == "chocolatey" and managed["can_recheck"] and not managed["can_convert"]
    assert not describe({**base, "conversion_status": "pending"})["can_recheck"]
    assert not describe({**base, "os": "linux", "conversion_status": "done", "outcome": "managed"})["can_recheck"]
    kept = describe({**base, "conversion_status": "done", "outcome": "unmanaged-by-choice"})
    assert kept["installation"] == "legacy" and kept["can_convert"]
    assert not describe({**base, "os": "linux"})["can_convert"]
    assert not describe({**base, "conversion_status": "running"})["can_convert"]


def test_conversion_is_blocked_while_the_legacy_installer_is_configured(monkeypatch):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "rustdesk_installer_url", "")
    assert conversion.conversion_blocked_reason() is None
    monkeypatch.setattr(get_settings(), "rustdesk_installer_url", "https://downloads.example.com/rustdesk.exe")
    assert "RUSTDESK_INSTALLER_URL" in conversion.conversion_blocked_reason()


def test_installations_page_renders_rows_and_actions():
    from tests.test_rmm_scripts import _environment

    env = _environment()
    env.globals["static_url"] = lambda path: path
    item = conversion._describe({"agent_id": 3, "os": "windows", "hostname": "PC-01", "asset_name": "PC-01", "asset_id": 10,
                                 "company_name": "Contoso", "version": "1.4.9", "conversion_status": "pending"})
    done = conversion._describe({"agent_id": 4, "os": "windows", "hostname": "PC-02", "asset_id": 11, "version": "1.4.10",
                                 "conversion_status": "done", "outcome": "converted"})
    report = {"devices": [item, done], "versions": [{"version": "1.4.10", "total": 1, "chocolatey": 1, "legacy": 0},
                                                  {"version": "1.4.9", "total": 1, "chocolatey": 0, "legacy": 1}],
              "total": 2, "chocolatey": 1, "legacy": 1, "converting": 0}
    html = env.get_template("rmm/rustdesk_installs.html").render(report=report, blocked_reason=None, csrf_token="t")
    assert 'action="/rmm/remote-control/rustdesk-installs/convert"' in html
    assert 'name="agent_id" value="3" form="rdi-bulk-form"' in html
    # Devices already marked as Chocolatey can be selected and rechecked.
    assert 'name="agent_id" value="4" form="rdi-bulk-form"' in html
    assert "Convert or recheck selected" in html and "Convert to Chocolatey" in html
    assert html.count("Recheck Chocolatey install<") == 1 and "data-rdi-select-shown" in html
    assert 'data-rdi-version="1.4.9"' in html

    blocked = env.get_template("rmm/rustdesk_installs.html").render(report=report, blocked_reason="Blocked by env", csrf_token="t")
    assert "Blocked by env" in blocked and "Convert to Chocolatey<" not in blocked
    assert "Recheck Chocolatey install<" not in blocked


def test_remote_control_page_links_to_installations():
    template = (ROOT / "app/templates/rmm/remote_control.html").read_text()
    assert "/rmm/remote-control/rustdesk-installs" in template


# --- Convert to Chocolatey on the asset page --------------------------------


async def _asset_page(sqlite_db, monkeypatch, *, software="RustDesk", os_name="windows"):
    from unittest.mock import AsyncMock

    from app.core.config import get_settings
    from app.features.rmm import remote_control_routes, routes

    await _conversion_table(sqlite_db, monkeypatch)
    monkeypatch.setattr(get_settings(), "rustdesk_installer_url", "")
    agent, _ = await _enrol(None, tray_id=5, asset_id=10, uid="agent-uid-0001", os_name=os_name)
    await sqlite_db.execute("INSERT INTO rmm_device_software (agent_id, name) VALUES (%s, %s)", (agent["agent_id"], software))
    context = AsyncMock(return_value=({"id": None}, {}, 1, True))
    monkeypatch.setattr(remote_control_routes, "_context", context)
    audit = AsyncMock()
    monkeypatch.setattr(remote_control_routes.audit_service, "record", audit)
    monkeypatch.setattr(routes.rmm_remote_control, "enabled_providers",
                        AsyncMock(return_value=[{"provider": "rustdesk", "label": "RustDesk"}]))
    return agent["agent_id"], remote_control_routes, routes, context, audit


@pytest.mark.anyio
async def test_asset_page_offers_conversion_until_rustdesk_comes_from_chocolatey(sqlite_db, monkeypatch):
    agent_id, _api, routes, _context, _audit = await _asset_page(sqlite_db, monkeypatch)
    assert (await routes.asset_rmm_context(1, 10, can_run=True))["rustdesk_convert"] is True
    assert (await routes.asset_rmm_context(1, 10, can_run=False))["rustdesk_convert"] is False
    await real_repo.request_now([agent_id], NOW)
    await real_repo.mark_done(agent_id, "converted")
    context = await routes.asset_rmm_context(1, 10, can_run=True)
    assert context["rustdesk_convert"] is False and context["rustdesk_recheck"] is True
    assert (await routes.asset_rmm_context(1, 10, can_run=False))["rustdesk_recheck"] is False


@pytest.mark.anyio
async def test_device_marked_as_chocolatey_can_be_rechecked(sqlite_db, monkeypatch):
    agent_id, api, routes, _context, audit = await _asset_page(sqlite_db, monkeypatch)
    await real_repo.request_now([agent_id], NOW)
    await real_repo.mark_done(agent_id, "managed")
    result = await api.convert_asset_rustdesk(10, None)
    assert (await conversion.rmm_repo.get_run(result["run_id"]))["run_source"] == conversion.RUN_SOURCE
    assert (await real_repo.get(agent_id))["status"] == "running"
    assert audit.await_args.kwargs["metadata"]["recheck"] is True
    # Nothing is offered again until the recheck reports back.
    context = await routes.asset_rmm_context(1, 10, can_run=True)
    assert (context["rustdesk_convert"], context["rustdesk_recheck"]) == (False, False)


@pytest.mark.anyio
@pytest.mark.parametrize("software,os_name", [("Notepad++", "windows"), ("RustDesk", "macos")])
async def test_asset_without_a_windows_rustdesk_install_cannot_be_converted(sqlite_db, monkeypatch, software, os_name):
    _id, api, routes, _context, audit = await _asset_page(sqlite_db, monkeypatch, software=software, os_name=os_name)
    assert (await routes.asset_rmm_context(1, 10, can_run=True))["rustdesk_convert"] is False
    assert (await api.convert_asset_rustdesk(10, None)).status_code == 400
    audit.assert_not_awaited()


@pytest.mark.anyio
async def test_conversion_is_not_offered_while_the_legacy_installer_is_configured(sqlite_db, monkeypatch):
    from app.core.config import get_settings

    _id, api, routes, _context, _audit = await _asset_page(sqlite_db, monkeypatch)
    monkeypatch.setattr(get_settings(), "rustdesk_installer_url", "https://downloads.example.com/rustdesk.exe")
    assert (await routes.asset_rmm_context(1, 10, can_run=True))["rustdesk_convert"] is False
    response = await api.convert_asset_rustdesk(10, None)
    assert response.status_code == 400 and b"RUSTDESK_INSTALLER_URL" in response.body


@pytest.mark.anyio
async def test_convert_api_runs_the_built_in_script_once_and_is_audited(sqlite_db, monkeypatch):
    agent_id, api, _routes, context, audit = await _asset_page(sqlite_db, monkeypatch)
    result = await api.convert_asset_rustdesk(10, None)
    run = await conversion.rmm_repo.get_run(result["run_id"])
    assert (run["agent_id"], run["run_source"]) == (agent_id, conversion.RUN_SOURCE)
    assert context.await_args.kwargs == {"write": True, "api": True, "asset_id": 10}
    recorded = audit.await_args.kwargs
    assert (recorded["action"], recorded["entity_type"], recorded["entity_id"]) == ("rmm.remote_control.rustdesk_convert", "asset", 10)
    # Already converting: nothing more is queued.
    assert (await api.convert_asset_rustdesk(10, None)).status_code == 400
    assert audit.await_count == 1


@pytest.mark.anyio
async def test_convert_api_queues_behind_other_scripts_like_any_run(sqlite_db, monkeypatch):
    from app.services import rmm_tray_repair

    agent_id, api, _routes, _context, _audit = await _asset_page(sqlite_db, monkeypatch)
    agent = await conversion.rmm_repo.get_agent(agent_id)
    first = await rmm_tray_repair.queue_repair(agent=agent, requested_by_user_id=None)
    result = await api.convert_asset_rustdesk(10, None)
    run = await conversion.rmm_repo.get_run(result["run_id"])
    # It waits its turn, however long the scripts before it take.
    assert run["status"] == "queued" and run["expires_at"] is None
    assert [job["id"] for job in await conversion.rmm_scripts.claim_jobs(agent)] == [first]


@pytest.mark.anyio
async def test_convert_api_waits_for_an_open_rustdesk_session(sqlite_db, monkeypatch):
    _id, api, _routes, _context, _audit = await _asset_page(sqlite_db, monkeypatch)

    async def live(asset_id, now=None): return True

    monkeypatch.setattr(real_repo, "asset_has_live_session", live)
    result = await api.convert_asset_rustdesk(10, None)
    assert result["run_id"] is None and "RustDesk session" in result["message"]


@pytest.mark.anyio
async def test_convert_api_needs_an_agent_in_the_assets_company(sqlite_db, monkeypatch):
    from fastapi import HTTPException

    _id, api, _routes, context, _audit = await _asset_page(sqlite_db, monkeypatch)
    with pytest.raises(HTTPException) as exc:
        await api.convert_asset_rustdesk(99, None)
    assert exc.value.status_code == 404
    context.return_value = ({"id": None}, {}, 2, True)
    with pytest.raises(HTTPException) as exc:
        await api.convert_asset_rustdesk(10, None)
    assert exc.value.status_code == 404


def test_asset_page_loads_the_conversion_script():
    source = (ROOT / "app/templates/assets/detail.html").read_text()
    assert "{% if rmm.rustdesk_convert or rmm.rustdesk_recheck %}<script src=\"{{ static_url('/static/js/rmm_rustdesk_convert.js') }}\"" in source
    script = (ROOT / "app/static/js/rmm_rustdesk_convert.js").read_text()
    assert "/rustdesk-convert" in script and "data-rmm-rustdesk-convert" in script
