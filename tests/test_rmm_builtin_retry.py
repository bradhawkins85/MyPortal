"""Retry for failed built-in runs (commands, deployments, patching…): sent again exactly as before."""
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from app.features.rmm import routes
from app.repositories import rmm as repo
from app.services import rmm_commands, rmm_scripts
from tests.test_rmm_scripts import sqlite_db, anyio_backend, _sync, _enrol  # noqa: F401


async def _failed_command(agent, *, command="Get-Date"):
    run_id = await rmm_commands.queue_command(
        agent=agent, language="powershell", command=command, run_as="system", timeout_seconds=60,
        requested_by_user_id=9,
    )
    assert [job["id"] for job in await rmm_scripts.claim_jobs(agent)] == [run_id]
    await rmm_scripts.record_result(agent, run_id, {"exit_code": 1, "stdout": "", "stderr": "boom"})
    return run_id


@pytest.mark.anyio
async def test_failed_command_is_retried_once_with_the_same_values(sqlite_db, monkeypatch):
    _, agent = await _enrol(sqlite_db)
    failed = await _failed_command(agent)
    run = await repo.get_run(failed)
    assert run["status"] == "failed" and run["can_replay"] is True

    retry = await rmm_scripts.retry_builtin_run(run, requested_by_user_id=9)
    new = await repo.get_run(retry)
    assert new["status"] == "queued" and new["run_source"] == "command"
    assert new["script_name"] == run["script_name"] and new["inputs"] == run["inputs"]
    assert [job["id"] for job in await rmm_scripts.claim_jobs(agent)] == [retry]
    stored = await sqlite_db.fetch_one("SELECT script_content FROM rmm_script_runs WHERE id = %s", (retry,))
    assert stored["script_content"] == "Get-Date"

    # The values moved to the new run: the old one cannot be retried again.
    old = await repo.get_run(failed)
    assert old["can_replay"] is False
    with pytest.raises(rmm_scripts.RunRequestError):
        await rmm_scripts.retry_builtin_run(old, requested_by_user_id=9)
    assert await repo.replay_run(failed, requested_by_user_id=9, expires_at=datetime.now()) is None


@pytest.mark.anyio
async def test_saved_script_runs_and_successes_drop_their_values(sqlite_db, monkeypatch):
    await _sync(monkeypatch, {"rmm/Common/a.ps1": "echo 1"})
    script = (await repo.list_scripts())[0]
    _, agent = await _enrol(sqlite_db)
    saved = await rmm_scripts.queue_for_agent(
        script=script, agent=agent, entries={}, inputs=[], timeout_seconds=60, requested_by_user_id=None,
    )
    await rmm_scripts.claim_jobs(agent)
    await rmm_scripts.record_result(agent, saved, {"exit_code": 1})
    assert (await repo.get_run(saved))["can_replay"] is False
    stored = await sqlite_db.fetch_one("SELECT payload_encrypted FROM rmm_script_runs WHERE id = %s", (saved,))
    assert stored["payload_encrypted"] is None

    ok = await rmm_commands.queue_command(
        agent=agent, language="powershell", command="hostname", run_as="system", timeout_seconds=60,
        requested_by_user_id=None,
    )
    await rmm_scripts.claim_jobs(agent)
    await rmm_scripts.record_result(agent, ok, {"exit_code": 0})
    stored = await sqlite_db.fetch_one("SELECT payload_encrypted FROM rmm_script_runs WHERE id = %s", (ok,))
    assert stored["payload_encrypted"] is None


@pytest.mark.anyio
async def test_kept_values_are_purged_after_the_retention_window(sqlite_db, monkeypatch):
    _, agent = await _enrol(sqlite_db)
    failed = await _failed_command(agent)
    await rmm_scripts.purge_replay_values()
    assert (await repo.get_run(failed))["can_replay"] is True
    later = datetime.now() + repo.REPLAY_RETENTION + timedelta(hours=2)
    await rmm_scripts.purge_replay_values(later)
    assert (await repo.get_run(failed))["can_replay"] is False
    # The tick job runs the purge at most hourly.
    monkeypatch.setattr(rmm_scripts, "_last_replay_purge", None)
    purge = AsyncMock()
    monkeypatch.setattr(repo, "purge_replay_values", purge)
    await rmm_scripts.purge_replay_values(later)
    await rmm_scripts.purge_replay_values(later + timedelta(minutes=30))
    assert purge.await_count == 1


@pytest.mark.anyio
async def test_expired_and_aborted_built_in_runs_can_be_retried(sqlite_db, monkeypatch):
    _, agent = await _enrol(sqlite_db)
    expired = await rmm_commands.queue_command(
        agent=agent, language="powershell", command="whoami", run_as="system", timeout_seconds=60,
        requested_by_user_id=None,
    )
    await sqlite_db.execute(
        "UPDATE rmm_script_runs SET expires_at = %s WHERE id = %s", (datetime.now() - timedelta(days=1), expired)
    )
    assert await repo.expire_stale_runs() == 1
    assert (await repo.get_run(expired))["can_replay"] is True

    retry = await rmm_scripts.retry_builtin_run(await repo.get_run(expired), requested_by_user_id=None)
    assert [job["id"] for job in await rmm_scripts.claim_jobs(agent)] == [retry]
    assert await repo.abort_run(retry, error_message="Stopped")
    assert (await repo.get_run(retry))["can_replay"] is True


@pytest.mark.anyio
async def test_one_at_a_time_actions_are_not_retried_twice(sqlite_db, monkeypatch):
    _, agent = await _enrol(sqlite_db)
    failed = await _failed_command(agent)
    second = await _failed_command(agent, command="hostname")
    await sqlite_db.execute(
        "UPDATE rmm_script_runs SET run_source = 'tray_repair' WHERE id IN (%s, %s)", (failed, second)
    )
    run = await repo.get_run(failed)
    assert run["can_replay"] is True
    await rmm_scripts.retry_builtin_run(run, requested_by_user_id=None)
    with pytest.raises(rmm_scripts.RunRequestError) as exc:
        await rmm_scripts.retry_builtin_run(await repo.get_run(second), requested_by_user_id=None)
    assert "already waiting or running" in str(exc.value)


@pytest.mark.anyio
async def test_remote_control_runs_are_never_kept_for_retry(sqlite_db, monkeypatch):
    _, agent = await _enrol(sqlite_db)
    failed = await rmm_commands.queue_command(
        agent=agent, language="powershell", command="x", run_as="system", timeout_seconds=60,
        requested_by_user_id=None,
    )
    await sqlite_db.execute("UPDATE rmm_script_runs SET run_source = 'remote_control' WHERE id = %s", (failed,))
    await rmm_scripts.claim_jobs(agent)
    await rmm_scripts.record_result(agent, failed, {"exit_code": 1})
    stored = await sqlite_db.fetch_one("SELECT payload_encrypted FROM rmm_script_runs WHERE id = %s", (failed,))
    assert stored["payload_encrypted"] is None
    assert (await repo.get_run(failed))["can_replay"] is False


@pytest.mark.anyio
async def test_replay_api_queues_the_retry_and_audits(monkeypatch):
    monkeypatch.setattr(routes, "_context", AsyncMock(return_value=({"id": 9}, {}, 1, True)))
    run = {"id": 42, "company_id": 1, "agent_id": 3, "run_source": "software", "can_replay": True}
    monkeypatch.setattr(repo, "get_run", AsyncMock(side_effect=[run, {"id": 43, "company_id": 1}]))
    retry = AsyncMock(return_value=43)
    monkeypatch.setattr(rmm_scripts, "retry_builtin_run", retry)
    audit = AsyncMock()
    monkeypatch.setattr(routes.audit_service, "record", audit)

    result = await routes.replay_run_api(42, None, asset_id=None)
    assert result == {"run": {"id": 43, "company_id": 1}, "retried_run_id": 42}
    retry.assert_awaited_once_with(run, requested_by_user_id=9)
    assert audit.await_args.kwargs["action"] == "rmm.script.retry"
    assert audit.await_args.kwargs["metadata"]["retried_run_id"] == 42

    monkeypatch.setattr(repo, "get_run", AsyncMock(return_value=run))
    retry.side_effect = rmm_scripts.RunRequestError({"run": "no"})
    response = await routes.replay_run_api(42, None, asset_id=None)
    assert response.status_code == 409


def test_run_table_offers_retry_for_built_in_runs():
    from jinja2 import Environment, FileSystemLoader

    macros = Environment(loader=FileSystemLoader("app/templates")).get_template("rmm/_macros.html").module
    runs = [
        {"id": 1, "script_name": "Command (PowerShell)", "status": "failed", "queued_at": "x", "asset_id": 10,
         "can_replay": True, "run_source": "command"},
        {"id": 2, "script_name": "Uninstall", "status": "failed", "queued_at": "x", "asset_id": 10,
         "can_replay": True, "run_source": "agent_uninstall"},
        {"id": 3, "script_name": "Printer scan", "status": "failed", "queued_at": "x", "asset_id": 10,
         "can_replay": False, "run_source": "printer_scan"},
    ]
    html = str(macros.run_rows(runs, can_run=True))
    assert 'data-rmm-replay-run-id="1"' in html and 'data-rmm-replay-run-id="2"' in html
    assert 'data-rmm-replay-run-id="3"' not in html
    assert html.count("data-rmm-replay-confirm") == 1
    assert 'data-rmm-replay-run-id' not in str(macros.run_rows(runs, can_run=False))


def test_sql_that_keeps_values_lists_every_replayable_source():
    import inspect
    import re

    sources = set(repo.REPLAYABLE_RUN_SOURCES)
    for function in (repo.finish_run, repo.abort_run, repo.fail_lost_run, repo.expire_stale_runs):
        sql = "".join(re.findall(r'"([^"]*)"', inspect.getsource(function)))
        listed = re.search(r"run_source IN \(([^)]*)\)", sql)
        assert listed, function.__name__
        assert set(re.findall(r"'([^']+)'", listed.group(1))) == sources, function.__name__
