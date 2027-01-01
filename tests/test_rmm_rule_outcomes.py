"""What a rule for every company last did stays with the company and device it did it for."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from app.features.rmm import event_log_routes
from app.repositories import rmm as rmm_repo
from app.repositories import rmm_checks as checks_repo
from app.repositories import rmm_event_log_rules as event_rules_repo
from app.repositories import rmm_rule_outcomes as outcomes
from app.repositories import rmm_script_result_rules as result_rules_repo
from app.services import rmm_checks as checks
from app.services import rmm_event_log_rules as event_rules
from app.services import rmm_event_logs as event_logs
from app.services import rmm_script_result_rules as result_rules
from app.services import rmm_scripts
from tests.test_rmm_checks import _clock, stats_db, tickets  # noqa: F401 - fixtures
from tests.test_rmm_event_log_rules import _entry
from tests.test_rmm_event_logs import event_db  # noqa: F401 - fixture
from tests.test_rmm_scripts import _environment, anyio_backend, sqlite_db  # noqa: F401 - fixtures

DISK = [{"field": "event_id", "operator": "is", "value": "7"}]
SUPER = {"user_id": 9, "is_super_admin": True, "company_id": 1, "rule_id": None}


async def _device(company_id, asset_id, hostname):
    result = await rmm_scripts.enrol_agent(
        tray_device={"id": asset_id, "company_id": company_id, "asset_id": asset_id},
        payload={"agent_uid": f"agent-uid-{asset_id:04d}", "hostname": hostname, "os": "windows",
                 "shells": ["powershell"], "current_auth_token": None},
        client_ip="203.0.113.5",
    )
    return await rmm_scripts.authenticate_agent(result["auth_token"])


async def _devices():
    return (await _device(1, 10, "CONTOSO-A"), await _device(1, 11, "CONTOSO-B"), await _device(2, 20, "OTHER-PC"))


async def _asset_rules(company_id, asset_id):
    context = await event_log_routes.asset_event_log_context(company_id, asset_id, can_edit=True, is_super_admin=True)
    return {rule["name"]: rule for rule in context["rules"]}


@pytest.mark.anyio
async def test_event_log_rule_outcomes_stay_with_their_company_and_device(sqlite_db, event_db, tickets):
    first, second, other = await _devices()
    form = {"name": "Disk errors", "scope": "global", "action": "create_ticket", "is_enabled": "1"}
    rule_id = await event_rules.save_rule(form=form, conditions=DISK, **SUPER)

    await event_logs.ingest(other, [_entry(1, event_id=7), _entry(2, event_id=7)])
    # Nothing about the other company's device reaches this one, on the asset or the rules page.
    for rule in [(await _asset_rules(1, 10))["Disk errors"], *await event_rules_repo.list_rules_for_company(1)]:
        assert (rule["last_run_summary"], rule["match_count"], rule["last_matched_at"]) == (None, 0, None)
    assert (await _asset_rules(2, 20))["Disk errors"]["last_run_summary"] == "Raised ticket #100 for OTHER-PC."

    await event_logs.ingest(first, [_entry(3, event_id=7)])
    await event_logs.ingest(first, [_entry(4, event_id=7)])
    assert (await _asset_rules(1, 10))["Disk errors"]["last_run_summary"] == "Updated ticket #101 for CONTOSO-A."
    assert (await _asset_rules(1, 11))["Disk errors"]["last_run_summary"] is None  # another device of the company
    [mine] = await event_rules_repo.list_rules_for_company(1)
    [theirs] = await event_rules_repo.list_rules_for_company(2)
    assert mine["last_run_summary"] == "Updated ticket #101 for CONTOSO-A." and mine["match_count"] == 2
    assert theirs["last_run_summary"] == "Raised ticket #100 for OTHER-PC." and theirs["match_count"] == 2
    assert mine["last_matched_at"] and (await event_rules_repo.get_rule(rule_id))["match_count"] == 4

    # A device that moves company leaves what was done for the old one behind.
    await sqlite_db.execute("UPDATE assets SET company_id = 1 WHERE id = 20")
    await sqlite_db.execute("UPDATE rmm_agents SET company_id = 1 WHERE asset_id = 20")
    assert (await _asset_rules(1, 20))["Disk errors"]["last_run_summary"] is None

    # Making the rule one company's own does not bring the others' outcomes with it.
    await event_rules.save_rule(form={**form, "scope": "company"}, conditions=DISK, **{**SUPER, "rule_id": rule_id})
    [mine] = await event_rules_repo.list_rules_for_company(1)
    assert mine["last_run_summary"] == "Updated ticket #101 for CONTOSO-A."

    await event_rules_repo.delete_rule(rule_id)
    assert await sqlite_db.fetch_all("SELECT * FROM rmm_rule_outcomes") == []


@pytest.mark.anyio
async def test_a_device_rule_shows_its_outcome_without_an_agent(sqlite_db, event_db, tickets):
    first, _second, _other = await _devices()
    await event_rules.save_rule(form={"name": "Mine", "scope": "asset", "asset_id": "10", "action": "create_ticket",
                                      "is_enabled": "1"}, conditions=DISK, **SUPER)
    await event_logs.ingest(first, [_entry(1, event_id=7)])
    await sqlite_db.execute("UPDATE rmm_agents SET status = 'revoked'")
    assert (await _asset_rules(1, 10))["Mine"]["last_run_summary"] == "Raised ticket #100 for CONTOSO-A."


@pytest.mark.anyio
async def test_drop_rules_count_and_run_now_per_company(sqlite_db, event_db):
    first, _second, other = await _devices()
    await event_logs.ingest(first, [_entry(1, event_id=7)])
    await event_logs.ingest(other, [_entry(2, event_id=7), _entry(3, event_id=7)])
    rule_id = await event_rules.save_rule(
        form={"name": "Noise", "scope": "global", "action": "drop", "is_enabled": "1"}, conditions=DISK, **SUPER)
    assert await event_rules.drop_stored(await event_rules_repo.get_rule(rule_id), delete=True) == 3
    [mine] = await event_rules_repo.list_rules_for_company(1)
    [theirs] = await event_rules_repo.list_rules_for_company(2)
    assert (mine["last_run_summary"], mine["match_count"]) == ("Run now deleted 1 stored event.", 1)
    assert (theirs["last_run_summary"], theirs["match_count"]) == ("Run now deleted 2 stored events.", 2)

    await event_logs.ingest(other, [_entry(4, event_id=7)])
    assert [rule["match_count"] for company in (1, 2)
            for rule in await event_rules_repo.list_rules_for_company(company)] == [1, 3]


@pytest.mark.anyio
async def test_waiting_scripts_are_counted_for_the_company_only(sqlite_db):
    first, _second, other = await _devices()
    rule_id = await event_rules.save_rule(
        form={"name": "Everywhere", "scope": "global", "action": "drop"}, conditions=DISK, **SUPER)
    run_at = datetime(2026, 10, 12, 9, 0)
    for agent in (first, other):
        await event_rules_repo.add_pending(rule_id, agent["id"], run_at, None)
        await event_rules_repo.add_pending(rule_id, agent["id"], run_at, None, action_key="a1")
    pending = (await event_rules_repo.list_pending_for_rules([rule_id], company_id=2))[rule_id]
    assert [item["agent_id"] for item in pending] == [other["id"]] * 2


@pytest.mark.anyio
async def test_script_result_rule_outcomes_stay_with_their_company(sqlite_db, tickets):
    _first, _second, other = await _devices()
    await result_rules.save_rule(
        form={"name": "Failed", "scope": "global", "action": "create_ticket", "is_enabled": "1"},
        conditions=[{"field": "exit_code", "name": "", "operator": "is_not", "value": "0"}], **SUPER)
    run = {"id": 1, "script_id": None, "company_id": 2, "asset_id": 20, "run_source": "manual"}
    result = {"run_id": 1, "script": "Check", "status": "failed", "exit_code": 3, "output": "", "errors": "",
              "error_message": "", "values": {}}
    assert await result_rules.apply(other, run, result) == 1
    [mine] = await result_rules_repo.list_rules_for_company(1)
    [theirs] = await result_rules_repo.list_rules_for_company(2)
    assert (mine["last_run_summary"], mine["match_count"], mine["last_matched_at"]) == (None, 0, None)
    assert theirs["last_run_summary"] == "Raised ticket #100 for OTHER-PC." and theirs["match_count"] == 1


@pytest.mark.anyio
async def test_check_outcomes_stay_with_their_company(sqlite_db, stats_db, tickets, monkeypatch):
    _first, _second, other = await _devices()
    check_id = await checks.save_check(
        check_id=None, company_id=1, user_id=9, is_super_admin=True,
        form={"name": "Busy CPU", "scope": "global", "check_type": "cpu", "cpu_threshold": "80",
              "duration_minutes": "0", "action": "create_ticket", "is_enabled": "1"})
    start = datetime(2026, 10, 12, 9, 0)
    now = _clock(monkeypatch, start)
    await checks.ingest_report(other, {"cpu_percent": 95})
    [mine] = await checks_repo.list_checks_for_company(1)
    [theirs] = await checks_repo.list_checks_for_company(2)
    assert (mine["last_summary"], mine["last_failed_at"]) == (None, None)
    assert "OTHER-PC" in theirs["last_summary"] and theirs["last_failed_at"]
    assert [check["last_summary"] for check in await checks_repo.list_checks_for_device(1, 10)] == [None]

    now["value"] = start + timedelta(minutes=5)
    await checks.ingest_report(other, {"cpu_percent": 5})
    assert (await checks_repo.list_checks_for_company(1))[0]["last_summary"] is None
    assert (await checks_repo.list_checks_for_company(2))[0]["last_summary"].startswith("Passing again on OTHER-PC")

    await checks_repo.delete_check(check_id)
    assert await sqlite_db.fetch_all("SELECT * FROM rmm_rule_outcomes") == []


@pytest.mark.anyio
async def test_outcomes_need_a_company_and_keep_kinds_apart(sqlite_db):
    await outcomes.record(outcomes.CHECK, 5, {"id": 1, "company_id": None}, summary="Nobody's")
    await outcomes.record(outcomes.CHECK, 5, {"id": 1, "company_id": 1}, summary="x" * 600)
    rows = await sqlite_db.fetch_all("SELECT * FROM rmm_rule_outcomes ORDER BY agent_id")
    assert [(row["company_id"], row["agent_id"], len(row["summary"])) for row in rows] == [(1, 0, 512), (1, 1, 512)]
    [rule] = await outcomes.for_company(outcomes.EVENT_LOG_RULE, [{"id": 5, "last_run_summary": "shared"}], 1)
    assert rule["last_run_summary"] is None
