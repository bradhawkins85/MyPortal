"""The workflow engine's tables in a real SQLite database.

Mocked repositories cannot show whether a run is claimed twice, survives a
restart or finds its finished steps again; these tables can. Migration 660 is
applied from its file, so its SQL is checked too."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

from app.core.database import db
from app.repositories import staff as staff_repo
from app.services import staff_onboarding_workflows as workflows

RELIABILITY_MIGRATION = (
    Path(__file__).resolve().parent.parent / "migrations" / "660_workflow_reliability.sql"
)
_TIMES = (
    "created_at DEFAULT CURRENT_TIMESTAMP, updated_at DEFAULT CURRENT_TIMESTAMP"
)
_SCHEMA = f"""
CREATE TABLE companies (
  id INTEGER PRIMARY KEY, name, archived DEFAULT 0, company_onboarding_workflow_id,
  {_TIMES});
CREATE TABLE company_email_domains (id INTEGER PRIMARY KEY, company_id, domain);
CREATE TABLE staff_licenses (staff_id, license_id);
CREATE TABLE staff_verification_codes (
  id INTEGER PRIMARY KEY, staff_id, code, admin_name, created_at DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE staff (
  id INTEGER PRIMARY KEY, company_id, first_name, last_name, email, date_onboarded,
  enabled DEFAULT 1, street, city, state, postcode, country, department, job_title,
  org_company, manager_name, date_offboarded, account_action, mobile_phone,
  landline_phone, syncro_contact_id, source DEFAULT 'manual', m365_last_sign_in,
  m365_on_premises_sid, is_ex_staff DEFAULT 0, onboarding_status DEFAULT 'requested',
  onboarding_complete DEFAULT 0, onboarding_completed_at,
  approval_status DEFAULT 'pending', requested_by_user_id, requested_by_name,
  requested_by_email, requested_at, approved_by_user_id, approved_at, request_notes,
  approval_notes, offboarding_out_of_office, offboarding_email_forward_to,
  offboarding_mailbox_grant_emails, offboarding_ticket_id,
  offboarding_action_immediately DEFAULT 0, portal_user_id, {_TIMES});
CREATE TABLE staff_requests (
  id INTEGER PRIMARY KEY, company_id, first_name, last_name, email, mobile_phone,
  date_onboarded, department, enabled DEFAULT 1, job_title, request_notes,
  custom_fields_json, status DEFAULT 'pending', requested_by_user_id,
  requested_by_name, requested_by_email, requested_at, approved_by_user_id,
  approved_at, approval_notes, staff_id, {_TIMES});
CREATE TABLE company_onboarding_workflow_policies (
  id INTEGER PRIMARY KEY, company_id, direction DEFAULT 'onboarding',
  delay_type DEFAULT 'scheduled', workflow_key, workflow_name, sort_order DEFAULT 0,
  is_enabled DEFAULT 1, max_retries DEFAULT 0, config_json, {_TIMES});
CREATE TABLE staff_onboarding_workflow_executions (
  id INTEGER PRIMARY KEY, company_id, staff_id, workflow_key,
  direction DEFAULT 'onboarding', state DEFAULT 'requested', current_step,
  retries_used DEFAULT 0, last_error, helpdesk_ticket_id,
  requested_at DEFAULT CURRENT_TIMESTAMP, scheduled_for_utc, requested_timezone,
  started_at, completed_at, {_TIMES});
CREATE TABLE staff_onboarding_workflow_step_logs (
  id INTEGER PRIMARY KEY, execution_id, step_name, status, attempt DEFAULT 1,
  request_payload, response_payload, error_message,
  started_at DEFAULT CURRENT_TIMESTAMP, completed_at,
  created_at DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE staff_onboarding_external_checkpoints (
  id INTEGER PRIMARY KEY, execution_id, company_id, staff_id, step_name,
  confirmation_token_hash, webhook_public_id, webhook_post_key_hash,
  status DEFAULT 'pending', source, callback_timestamp, proof_reference_id,
  payload_hash, callback_payload_json, confirmed_by_api_key_id, confirmed_at, {_TIMES});
CREATE TABLE staff_workflow_script_runs (
  id INTEGER PRIMARY KEY, execution_id, company_id, staff_id, step_name, script_id,
  asset_id, run_id, attempts DEFAULT 0, status DEFAULT 'waiting', exit_code,
  error_message, next_attempt_at, deadline_at, completed_at, {_TIMES});
CREATE TABLE staff_workflow_suspensions (
  id INTEGER PRIMARY KEY, execution_id, company_id, staff_id, step_name, resume_at,
  status DEFAULT 'waiting', resumed_at, {_TIMES});
CREATE TABLE automation_deferred_runs (
  id INTEGER PRIMARY KEY, automation_id, event_name, company_id, ticket_id, context,
  run_after, status DEFAULT 'pending', error_message,
  created_at DEFAULT CURRENT_TIMESTAMP, processed_at);
"""


def use_sqlite(monkeypatch, path: Path) -> None:
    """Point the app's database at a SQLite file for one test."""
    monkeypatch.setattr(db, "_use_sqlite", True)
    monkeypatch.setattr(db, "_sqlite_conn", None)
    monkeypatch.setattr(db, "_connect_lock", asyncio.Lock())
    monkeypatch.setattr(db, "_get_sqlite_path", lambda: path)
    # Repositories write MySQL placeholders.
    for name in (
        "execute",
        "execute_returning_lastrowid",
        "execute_rowcount",
        "fetch_one",
        "fetch_all",
    ):
        original = getattr(db, name)

        def _with_placeholders(sql, params=None, *, _original=original):
            return _original(sql.replace("%s", "?"), params)

        monkeypatch.setattr(db, name, _with_placeholders)


def _find_in_set(value: Any, csv: str) -> int:
    """MySQL's function, which SQLite lacks."""
    items = csv.split(",")
    return items.index(str(value)) + 1 if str(value) in items else 0


async def create_schema() -> None:
    async with db.acquire() as conn:
        await conn.create_function("FIND_IN_SET", 2, _find_in_set)
        await conn.executescript(_SCHEMA)
        await db._ensure_migrations_table(conn)
        await db._apply_migration_file(
            conn, RELIABILITY_MIGRATION, db._migration_metadata(RELIABILITY_MIGRATION)
        )


class WorkflowWorld:
    """One company with workflows, and stand-ins for everything outside."""

    def __init__(self, monkeypatch) -> None:
        self.tickets: list[dict[str, Any]] = []
        self.emails: list[dict[str, Any]] = []
        # step type -> function(step) returning the step's result, or raising
        self.fakes: dict[str, Any] = {}
        self.ran: list[str] = []
        real_step = workflows._execute_policy_step

        async def _ticket(**kwargs: Any) -> int:
            self.tickets.append(kwargs)
            return 900 + len(self.tickets)

        async def _email(**kwargs: Any):
            self.emails.append(kwargs)
            return True, {}

        async def _step(*, step: dict[str, Any], **kwargs: Any) -> Any:
            self.ran.append(str(step.get("name") or kwargs.get("step_name")))
            fake = self.fakes.get(str(step.get("type")))
            if fake is None:
                return await real_step(step=step, **kwargs)
            result = fake(step)
            return await result if asyncio.iscoroutine(result) else result

        monkeypatch.setattr(workflows, "_create_failure_ticket", _ticket)
        monkeypatch.setattr(workflows.email_service, "send_email", _email)
        monkeypatch.setattr(workflows, "_execute_policy_step", _step)
        monkeypatch.setattr(workflows.audit_service, "log_action", AsyncMock())
        monkeypatch.setattr(
            workflows.staff_custom_fields_repo,
            "get_all_staff_field_values",
            AsyncMock(return_value={}),
        )

    async def company(self) -> int:
        return await db.execute_returning_lastrowid(
            "INSERT INTO companies (name) VALUES (?)", ("Example Co",)
        )

    async def staff(self, company_id: int, **values: Any) -> int:
        fields = {
            "company_id": company_id,
            "first_name": "Jane",
            "last_name": "Doe",
            "email": "jane@example.com",
            "onboarding_status": workflows.STATE_APPROVED,
            **values,
        }
        columns = ", ".join(fields)
        marks = ", ".join("?" for _ in fields)
        return await db.execute_returning_lastrowid(
            "INSERT INTO staff (" + columns + ") VALUES (" + marks + ")",
            tuple(fields.values()),
        )

    async def policy(
        self,
        company_id: int,
        *steps: dict[str, Any],
        key: str = "main",
        direction: str = "onboarding",
        **config: Any,
    ) -> None:
        steps_key = "offboarding_steps" if direction == "offboarding" else "steps"
        await db.execute(
            "INSERT INTO company_onboarding_workflow_policies"
            " (company_id, workflow_key, workflow_name, direction, config_json)"
            " VALUES (?, ?, ?, ?, ?)",
            (company_id, key, key, direction, json.dumps({steps_key: steps, **config})),
        )

    async def request(self, company_id: int, staff_id: int, **kwargs: Any) -> None:
        await workflows.enqueue_staff_onboarding_workflow(
            company_id=company_id, staff_id=staff_id, initiated_by_user_id=None, **kwargs
        )

    async def executions(self, staff_id: int) -> list[dict[str, Any]]:
        return await db.fetch_all(
            "SELECT * FROM staff_onboarding_workflow_executions"
            " WHERE staff_id = ? ORDER BY id",
            (staff_id,),
        )

    async def step_statuses(self, execution_id: int) -> list[tuple[str, str]]:
        rows = await db.fetch_all(
            "SELECT step_name, status FROM staff_onboarding_workflow_step_logs"
            " WHERE execution_id = ? ORDER BY id",
            (execution_id,),
        )
        return [
            (row["step_name"], row["status"])
            for row in rows
            if not row["step_name"].endswith(":context")
        ]

    async def staff_status(self, staff_id: int) -> str:
        return str((await staff_repo.get_staff_by_id(staff_id))["onboarding_status"])


def step(name: str, step_type: str, **config: Any) -> dict[str, Any]:
    return {
        "key": step_type,
        "name": name,
        "enabled": True,
        "config": {"type": step_type, "retry_policy": {"max_retries": 0}, **config},
    }


def note(name: str) -> dict[str, Any]:
    """A step that always works."""
    return step(name, "build_variable", output_var=name.lower().replace(" ", "_"), value="1")
