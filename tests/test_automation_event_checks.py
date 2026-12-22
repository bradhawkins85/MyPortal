"""Automation event checks explain why a ticket automation did or did not run."""

from pathlib import Path

import pytest

from app.services import automations as automations_service
from app.services import tickets as tickets_service


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def recorded(monkeypatch):
    calls: list[dict[str, object]] = []

    async def fake_record_event_checks(**kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(
        automations_service.automation_repo, "record_event_checks", fake_record_event_checks
    )
    monkeypatch.setattr(
        automations_service,
        "_schedule_background_execution",
        lambda coro, *, automation_id: coro.close(),
    )
    return calls


def _ticket_context(**ticket):
    return {
        "ticket": {"id": 42, **ticket},
        "ticket_update": {"actor_type": "requester"},
    }


def test_explain_mismatch_for_simple_match():
    reason = automations_service.explain_filter_mismatch(
        {"match": {"ticket.status": "open"}}, _ticket_context(status="pending")
    )
    assert reason == 'ticket.status is "open" was not true (value was "pending").'


def test_explain_mismatch_for_operator_and_empty_value():
    reason = automations_service.explain_filter_mismatch(
        {"contains": {"ticket.subject": "voicemail"}}, _ticket_context(subject=None)
    )
    assert reason == (
        'ticket.subject contains "voicemail" was not true (value was empty).'
    )


def test_explain_mismatch_reports_first_failing_all_condition():
    filters = {
        "all": [
            {"match": {"ticket.status": "open"}},
            {"match": {"ticket_update.actor_type": "technician"}},
        ]
    }
    reason = automations_service.explain_filter_mismatch(
        filters, _ticket_context(status="open")
    )
    assert "ticket_update.actor_type" in reason
    assert '"requester"' in reason


def test_explain_mismatch_lists_any_alternatives():
    filters = {
        "any": [
            {"match": {"ticket.status": "open"}},
            {"match": {"ticket.priority": "high"}},
        ]
    }
    reason = automations_service.explain_filter_mismatch(
        filters, _ticket_context(status="closed", priority="low")
    )
    assert reason.startswith("None of the alternative conditions matched:")
    assert "ticket.status" in reason and "ticket.priority" in reason


@pytest.mark.anyio
async def test_handle_event_records_each_automation_outcome(monkeypatch, recorded):
    async def fake_list(trigger_event, *, limit=None):
        if trigger_event == "tickets.updated":
            return [
                {"id": 1, "name": "Reopen", "trigger_filters": {"match": {"ticket.status": "pending"}}},
                {"id": 2, "name": "Escalate", "trigger_filters": {"match": {"ticket.status": "open"}}},
            ]
        return []

    async def no_gate(*_args, **_kwargs):
        return None

    monkeypatch.setattr(automations_service.automation_repo, "list_event_automations", fake_list)
    monkeypatch.setattr(automations_service, "_apply_business_hours_gate", no_gate)

    result = await automations_service.handle_event(
        "tickets.updated", _ticket_context(status="pending")
    )

    assert [entry["automation_id"] for entry in result] == [1]
    assert len(recorded) == 1
    call = recorded[0]
    assert call["event_name"] == "tickets.updated"
    assert call["ticket_id"] == 42
    assert call["actor_type"] == "requester"
    outcomes = {check["automation_id"]: check for check in call["checks"]}
    assert outcomes[1]["outcome"] == "queued"
    assert outcomes[2]["outcome"] == "conditions_not_met"
    assert outcomes[2]["automation_name"] == "Escalate"
    assert '"pending"' in outcomes[2]["reason"]


@pytest.mark.anyio
async def test_handle_event_records_when_no_automation_uses_trigger(monkeypatch, recorded):
    async def fake_list(trigger_event, *, limit=None):
        return []

    monkeypatch.setattr(automations_service.automation_repo, "list_event_automations", fake_list)

    await automations_service.handle_event("tickets.replied", _ticket_context())

    assert recorded[0]["checks"][0]["outcome"] == "no_automations"


@pytest.mark.anyio
async def test_handle_event_skips_recording_for_non_ticket_events(monkeypatch, recorded):
    async def fake_list(trigger_event, *, limit=None):
        return []

    monkeypatch.setattr(automations_service.automation_repo, "list_event_automations", fake_list)

    await automations_service.handle_event("webhook.delivered", {"webhook": {"id": 1}})

    assert recorded == []


@pytest.mark.anyio
async def test_handle_event_survives_recording_failure(monkeypatch):
    async def fake_list(trigger_event, *, limit=None):
        return [{"id": 3, "name": "Any", "trigger_filters": None}] if trigger_event == "tickets.updated" else []

    async def broken_record(**_kwargs):
        raise RuntimeError("table missing")

    async def no_gate(*_args, **_kwargs):
        return None

    monkeypatch.setattr(automations_service.automation_repo, "list_event_automations", fake_list)
    monkeypatch.setattr(automations_service.automation_repo, "record_event_checks", broken_record)
    monkeypatch.setattr(automations_service, "_apply_business_hours_gate", no_gate)
    monkeypatch.setattr(
        automations_service,
        "_schedule_background_execution",
        lambda coro, *, automation_id: coro.close(),
    )

    result = await automations_service.handle_event("tickets.updated", _ticket_context())

    assert result == [{"automation_id": 3, "status": "queued"}]


@pytest.mark.anyio
async def test_merged_ticket_event_is_recorded_as_not_sent(monkeypatch):
    not_sent: list[tuple[str, int, str]] = []

    async def fake_not_sent(event_name, ticket_id, reason):
        not_sent.append((event_name, ticket_id, reason))

    async def fail_handle_event(*_args, **_kwargs):
        raise AssertionError("merged tickets must not run automations")

    monkeypatch.setattr(tickets_service.automations_service, "record_event_not_sent", fake_not_sent)
    monkeypatch.setattr(tickets_service.automations_service, "handle_event", fail_handle_event)

    await tickets_service.emit_ticket_replied_event({"id": 7, "merged_into_ticket_id": 8})

    assert not_sent and not_sent[0][0] == "tickets.replied"
    assert not_sent[0][1] == 7
    assert "merged" in not_sent[0][2]


def test_describe_event_check_adds_plain_labels():
    described = automations_service.describe_event_check(
        {"event_name": "ticket.updated", "outcome": "conditions_not_met"}
    )
    assert described["event_label"] == "Ticket updated"
    assert described["outcome_label"] == "Conditions not met"
    assert described["outcome_variant"] == "warning"


def test_automation_event_checks_migration():
    sql = (
        Path(__file__).parent.parent / "migrations" / "601_automation_event_checks.sql"
    ).read_text(encoding="utf-8")
    assert sql.startswith("-- phase: expand")
    assert "CREATE TABLE IF NOT EXISTS automation_event_checks" in sql
    assert "CREATE INDEX IF NOT EXISTS idx_automation_event_checks_ticket" in sql


@pytest.fixture
async def checks_db(monkeypatch):
    import aiosqlite

    from app.core.database import Database
    from app.repositories import automations as automation_repo

    connection = await aiosqlite.connect(":memory:")
    connection.row_factory = aiosqlite.Row
    await connection.execute("CREATE TABLE automations (id INTEGER PRIMARY KEY, name TEXT)")
    await connection.execute("INSERT INTO automations VALUES (1, 'Renamed automation')")
    database = Database()
    sql = (
        Path(__file__).parent.parent / "migrations" / "601_automation_event_checks.sql"
    ).read_text(encoding="utf-8")
    for statement in database._split_sql_statements(database._adapt_sql_for_sqlite(sql)):
        await connection.execute(statement)
    await connection.commit()
    monkeypatch.setattr(automation_repo.db, "_use_sqlite", True)
    monkeypatch.setattr(automation_repo.db, "_sqlite_conn", connection)
    yield automation_repo
    await connection.close()


@pytest.mark.anyio
async def test_event_checks_round_trip_and_prune(checks_db):
    from datetime import datetime, timedelta, timezone

    old = datetime.now(timezone.utc) - timedelta(days=40)
    await checks_db.record_event_checks(
        event_name="tickets.updated",
        ticket_id=42,
        actor_type="requester",
        checks=[{"automation_id": 1, "automation_name": "Old name", "outcome": "queued"}],
        checked_at=old,
    )
    await checks_db.record_event_checks(
        event_name="tickets.replied",
        ticket_id=42,
        actor_type="requester",
        checks=[
            {
                "automation_id": None,
                "automation_name": None,
                "outcome": "no_automations",
                "reason": "No active automation uses this trigger.",
            }
        ],
    )

    rows = await checks_db.list_event_checks_for_ticket(42)
    assert [row["event_name"] for row in rows] == ["tickets.replied", "tickets.updated"]
    assert rows[1]["automation_name"] == "Renamed automation"
    assert rows[0]["checked_at"].tzinfo is not None

    await checks_db.prune_event_checks(datetime.now(timezone.utc) - timedelta(days=30))
    rows = await checks_db.list_event_checks_for_ticket(42)
    assert [row["outcome"] for row in rows] == ["no_automations"]


async def _no_gate(*_args, **_kwargs):
    return None


@pytest.mark.anyio
async def test_automation_update_can_trigger_another_automation(monkeypatch, recorded):
    """An automation that changes a ticket can start a different automation."""

    async def fake_list(trigger_event, *, limit=None):
        if trigger_event == "tickets.updated":
            return [
                {"id": 3, "name": "Rename", "trigger_filters": {"match": {"ticket.status": "rename_ticket"}}},
            ]
        return []

    monkeypatch.setattr(automations_service.automation_repo, "list_event_automations", fake_list)
    monkeypatch.setattr(automations_service, "_apply_business_hours_gate", _no_gate)

    token = automations_service._automation_chain.set((1,))
    try:
        result = await automations_service.handle_event(
            "tickets.updated", _ticket_context(status="rename_ticket")
        )
    finally:
        automations_service._automation_chain.reset(token)

    assert result == [{"automation_id": 3, "status": "queued"}]


@pytest.mark.anyio
async def test_automation_is_not_retriggered_by_its_own_run_chain(monkeypatch, recorded):
    async def fake_list(trigger_event, *, limit=None):
        if trigger_event == "tickets.updated":
            return [{"id": 3, "name": "Rename", "trigger_filters": None}]
        return []

    monkeypatch.setattr(automations_service.automation_repo, "list_event_automations", fake_list)
    monkeypatch.setattr(automations_service, "_apply_business_hours_gate", _no_gate)

    token = automations_service._automation_chain.set((1, 3))
    try:
        result = await automations_service.handle_event("tickets.updated", _ticket_context())
    finally:
        automations_service._automation_chain.reset(token)

    assert result == [{"automation_id": 3, "status": "skipped", "reason": "automation_loop"}]
    assert recorded[0]["checks"][0]["outcome"] == "skipped_loop"


@pytest.mark.anyio
async def test_automation_chain_depth_is_capped(monkeypatch, recorded):
    async def fake_list(trigger_event, *, limit=None):
        if trigger_event == "tickets.updated":
            return [{"id": 99, "name": "Deep", "trigger_filters": None}]
        return []

    monkeypatch.setattr(automations_service.automation_repo, "list_event_automations", fake_list)
    monkeypatch.setattr(automations_service, "_apply_business_hours_gate", _no_gate)

    chain = tuple(range(1, automations_service.MAX_AUTOMATION_CHAIN_DEPTH + 1))
    token = automations_service._automation_chain.set(chain)
    try:
        result = await automations_service.handle_event("tickets.updated", _ticket_context())
    finally:
        automations_service._automation_chain.reset(token)

    assert result[0]["status"] == "skipped"
    assert recorded[0]["checks"][0]["outcome"] == "skipped_loop"


@pytest.mark.anyio
async def test_execute_automation_records_itself_in_the_chain(monkeypatch):
    seen: list[tuple[int, ...]] = []

    async def fake_inner(automation, *, context=None, due=False):
        seen.append(automations_service._automation_chain.get())
        return {"status": "ok"}

    monkeypatch.setattr(automations_service, "_execute_automation_inner", fake_inner)

    token = automations_service._automation_chain.set((1,))
    try:
        await automations_service._execute_automation({"id": 3})
        assert automations_service._automation_chain.get() == (1,)
    finally:
        automations_service._automation_chain.reset(token)

    assert seen == [(1, 3)]
