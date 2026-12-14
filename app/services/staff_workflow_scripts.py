"""Run Script steps for staff onboarding and offboarding workflows.

A *Run Script* step (``run_rmm_script``) runs one MyPortal RMM script on one
of the company's devices and holds the workflow until the script finishes, so
work that must happen on-premises (an Active Directory account, a home drive,
a printer mapping) is done before the rest of the workflow carries on.

The step queues an ordinary RMM run (``run_source = 'staff_workflow'``) that
shows in the device's run history, and the workflow pauses. Each wait is
tracked in ``staff_workflow_script_runs``; the scheduler's script runner
resumes the workflow once the run has finished, it is time to run the script
again, or the wait has run out. The run's exit code then decides the step:

* a **success** exit code (``0`` by default) completes the step;
* a **failure** exit code fails the step (its failure policy then applies);
* any other exit code, or a run that ended without one (the device never
  collected it), either fails the step or, when the step asks for it, runs
  the script again after a while until the time limit is reached.

:func:`advance` is called each time the workflow reaches the step and does
whatever is due: queue the first run, keep waiting, queue the next attempt or
judge the finished run.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

from app.core.logging import log_info
from app.repositories import assets as assets_repo
from app.repositories import rmm as rmm_repo
from app.repositories import staff_onboarding_workflows as workflow_repo

STEP_TYPE = "run_rmm_script"
RUN_SOURCE = "staff_workflow"
OTHER_CODES_FAIL = "fail"
OTHER_CODES_RETRY = "retry"
OTHER_CODES_CHOICES = (OTHER_CODES_FAIL, OTHER_CODES_RETRY)
DEFAULT_TIMEOUT_MINUTES = 60
MAX_TIMEOUT_MINUTES = 7 * 24 * 60
DEFAULT_RETRY_MINUTES = 5
MAX_RETRY_MINUTES = 24 * 60
OUTPUT_CHARS = 4000
_ACTIVE_RUN_STATUSES = frozenset(rmm_repo.ACTIVE_RUN_STATUSES)
# Runs a technician stopped are a deliberate "no"; they never count as "try again".
_STOPPED_RUN_STATUSES = frozenset({"cancelled", "aborted"})
_RUN_END_WORDS = {
    "expired": "expired before the device collected it",
    "timed_out": "ran longer than its timeout and was stopped",
    "cancelled": "was cancelled",
    "aborted": "was aborted",
}


class ScriptStepFailed(Exception):
    """The Run Script step failed; the message is shown to the admin."""

    def __init__(self, message: str, *, details: Mapping[str, Any] | None = None):
        super().__init__(message)
        self.details = dict(details or {})


@dataclass(frozen=True)
class ScriptStepConfig:
    script_id: int
    asset_id: int
    values: dict[str, Any]
    success_codes: frozenset[int]
    failure_codes: frozenset[int]
    other_codes: str
    retry_minutes: int
    timeout_minutes: int


def _utc_now_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _positive_int(value: Any) -> int | None:
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _bounded_minutes(value: Any, *, default: int, maximum: int) -> int:
    number = _positive_int(value)
    if number is None:
        return default
    return min(number, maximum)


def parse_exit_codes(raw: Any) -> list[int]:
    """Exit codes from ``"0, 3010"`` or a list; raises ``ValueError`` on a non-number."""

    if raw is None or raw == "":
        return []
    items = raw if isinstance(raw, (list, tuple, set)) else str(raw).replace(";", ",").split(",")
    codes: list[int] = []
    for item in items:
        text = str(item).strip()
        if not text:
            continue
        try:
            code = int(text)
        except ValueError:
            raise ValueError(f"{text!r} is not an exit code; use whole numbers such as 0 or 3010.") from None
        if code not in codes:
            codes.append(code)
    return codes


def parse_values(raw: Any) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        return {str(key): value for key, value in raw.items() if str(key).strip()}
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except ValueError:
            raise ScriptStepFailed("Script values must be name and value pairs.") from None
        if isinstance(parsed, Mapping):
            return parse_values(parsed)
        raise ScriptStepFailed("Script values must be name and value pairs.")
    return {}


def parse_config(step: Mapping[str, Any]) -> ScriptStepConfig:
    script_id = _positive_int(step.get("script_id"))
    if script_id is None:
        raise ScriptStepFailed("Choose the script this step runs.")
    asset_id = _positive_int(step.get("asset_id"))
    if asset_id is None:
        raise ScriptStepFailed("Choose the device the script runs on.")
    try:
        success_codes = parse_exit_codes(step.get("success_exit_codes"))
        failure_codes = parse_exit_codes(step.get("failure_exit_codes"))
    except ValueError as exc:
        raise ScriptStepFailed(str(exc)) from None
    if not success_codes:
        success_codes = [0]
    overlap = sorted(set(success_codes) & set(failure_codes))
    if overlap:
        raise ScriptStepFailed(
            f"Exit code {', '.join(str(code) for code in overlap)} cannot both continue and fail the workflow."
        )
    other_codes = str(step.get("other_exit_codes") or OTHER_CODES_FAIL).strip().lower()
    if other_codes not in OTHER_CODES_CHOICES:
        other_codes = OTHER_CODES_FAIL
    return ScriptStepConfig(
        script_id=script_id,
        asset_id=asset_id,
        values=parse_values(step.get("script_values_json")),
        success_codes=frozenset(success_codes),
        failure_codes=frozenset(failure_codes),
        other_codes=other_codes,
        retry_minutes=_bounded_minutes(
            step.get("retry_interval_minutes"), default=DEFAULT_RETRY_MINUTES, maximum=MAX_RETRY_MINUTES
        ),
        timeout_minutes=_bounded_minutes(
            step.get("timeout_minutes"), default=DEFAULT_TIMEOUT_MINUTES, maximum=MAX_TIMEOUT_MINUTES
        ),
    )


def exit_code_outcome(config: ScriptStepConfig, exit_code: int | None) -> str:
    """``success``, ``failure`` or ``other`` for a finished run's exit code."""

    if exit_code is not None and exit_code in config.success_codes:
        return "success"
    if exit_code is not None and exit_code in config.failure_codes:
        return "failure"
    return "other"


def _output_tail(text: Any) -> str:
    value = str(text or "").strip()
    if len(value) <= OUTPUT_CHARS:
        return value
    return "…" + value[-OUTPUT_CHARS:]


def _describe_codes(codes: frozenset[int]) -> str:
    return ", ".join(str(code) for code in sorted(codes))


# --------------------------------------------------------------------------- #
# Queueing a run
# --------------------------------------------------------------------------- #


async def _queue_run(
    *, record: Mapping[str, Any], config: ScriptStepConfig, company_id: int
) -> dict[str, Any]:
    from app.services import rmm_scripts, rmm_ticket_scripts
    from app.services.rmm_scripts import RunRequestError

    script = await rmm_ticket_scripts.find_script(config.script_id, company_id)
    if not script:
        raise ScriptStepFailed(
            "The chosen RMM script was not found, or is not available to this company. "
            "Sync scripts, then choose the script again."
        )
    asset = await assets_repo.get_asset_by_id(config.asset_id)
    if not asset or int(asset.get("company_id") or 0) != int(company_id):
        raise ScriptStepFailed("The chosen device was not found for this company. Choose the device again.")
    asset_name = asset.get("name") or f"asset {config.asset_id}"
    agent = await rmm_repo.get_asset_agent(config.asset_id)
    if not agent:
        raise ScriptStepFailed(f"{asset_name} does not have the MyPortal RMM agent installed.")
    try:
        entries = rmm_scripts.validate_entries(
            script, rmm_ticket_scripts.submitted_values(script, config.values)
        )
        run_id = await rmm_scripts.queue_for_agent(
            script=script,
            agent={**agent, "company_id": company_id, "asset_id": config.asset_id},
            entries=entries,
            inputs=rmm_scripts.stored_inputs(script, entries),
            timeout_seconds=rmm_scripts.clamp_timeout(
                None, int(script.get("default_timeout_seconds") or 600)
            ),
            requested_by_user_id=None,
            run_source=RUN_SOURCE,
        )
    except RunRequestError as exc:
        raise ScriptStepFailed(
            f"{script['name']} could not be run on {asset_name}: {'; '.join(exc.errors.values())}"
        ) from None
    await workflow_repo.record_script_step_attempt(int(record["id"]), run_id=run_id)
    log_info(
        "Staff workflow queued an RMM script",
        execution_id=record.get("execution_id"),
        step_name=record.get("step_name"),
        run_id=run_id,
    )
    return {
        "state": "waiting",
        "run_id": run_id,
        "message": f"Waiting for {script['name']} to finish on {asset_name}",
    }


# --------------------------------------------------------------------------- #
# Advancing the step
# --------------------------------------------------------------------------- #


async def _fail(
    record: Mapping[str, Any], message: str, *, exit_code: int | None = None,
    details: Mapping[str, Any] | None = None,
) -> ScriptStepFailed:
    """Record the step as failed and return the error to raise."""
    await workflow_repo.finish_script_step_run(
        int(record["id"]), status="failed", exit_code=exit_code, error_message=message[:2000]
    )
    return ScriptStepFailed(message, details={"run_id": record.get("run_id"), **(details or {})})


async def _stop_run_if_queued(run_id: Any) -> None:
    if run_id:
        await rmm_repo.cancel_run(int(run_id))


def _outputs(run: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "script_run_id": int(run["id"]),
        "script_name": run.get("script_name"),
        "script_asset_id": run.get("asset_id"),
        "script_exit_code": run.get("exit_code"),
        "script_status": run.get("status"),
        "script_output": _output_tail(run.get("stdout")),
    }


async def advance(
    *,
    execution_id: int,
    company_id: int,
    staff_id: int,
    step: Mapping[str, Any],
    step_name: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Do what is due for a Run Script step.

    Returns ``{"state": "waiting", "message": …}`` while the workflow must keep
    waiting, or ``{"state": "succeeded", "outputs": …}`` once the script
    finished with a success exit code. Raises :class:`ScriptStepFailed` when
    the step fails."""

    config = parse_config(step)
    now = now or _utc_now_naive()
    deadline = now + timedelta(minutes=config.timeout_minutes)
    record = await workflow_repo.get_script_step_run(execution_id, step_name)
    if record is None:
        record = await workflow_repo.create_script_step_run(
            execution_id=execution_id,
            company_id=company_id,
            staff_id=staff_id,
            step_name=step_name,
            script_id=config.script_id,
            asset_id=config.asset_id,
            deadline_at=deadline,
        )
        return await _queue_or_fail(record, config, company_id)

    status = str(record.get("status") or "")
    if status == "succeeded" and record.get("run_id"):
        run = await rmm_repo.get_run(int(record["run_id"]))
        if run:
            return {"state": "succeeded", "outputs": _outputs(run)}
    if status != "waiting":
        # The step is being run again (a resumed or retried workflow).
        await workflow_repo.restart_script_step_run(int(record["id"]), deadline_at=deadline)
        record = {**record, "status": "waiting", "run_id": None, "deadline_at": deadline}
        return await _queue_or_fail(record, config, company_id)

    deadline_at = record.get("deadline_at")
    timed_out = isinstance(deadline_at, datetime) and deadline_at <= now
    timeout_message = (
        f"The script did not finish with an expected exit code within {config.timeout_minutes} minutes."
    )
    run_id = record.get("run_id")
    if not run_id:
        if timed_out:
            raise await _fail(record, timeout_message, exit_code=record.get("exit_code"))
        next_attempt_at = record.get("next_attempt_at")
        if isinstance(next_attempt_at, datetime) and next_attempt_at > now:
            return {"state": "waiting", "message": "Waiting to run the script again"}
        return await _queue_or_fail(record, config, company_id)

    run = await rmm_repo.get_run(int(run_id))
    if run is None:
        raise await _fail(record, "The RMM script run was deleted before it finished.")
    run_status = str(run.get("status") or "")
    if run_status in _ACTIVE_RUN_STATUSES:
        if timed_out:
            await _stop_run_if_queued(run_id)
            raise await _fail(record, timeout_message)
        return {
            "state": "waiting",
            "message": f"Waiting for {run.get('script_name') or 'the script'} to finish on "
            f"{run.get('asset_name') or 'the device'}",
        }

    exit_code = run.get("exit_code")
    exit_code = int(exit_code) if exit_code is not None else None
    outcome = exit_code_outcome(config, exit_code)
    if run_status in _STOPPED_RUN_STATUSES:
        outcome = "failure"
    script_label = run.get("script_name") or "The script"
    if exit_code is None:
        ended = _RUN_END_WORDS.get(run_status, run_status.replace("_", " ") or "ended")
        reason = f"{script_label} {ended}"
        if run.get("error_message"):
            reason += f": {run['error_message']}"
    else:
        reason = f"{script_label} finished with exit code {exit_code}"

    if outcome == "success":
        await workflow_repo.finish_script_step_run(
            int(record["id"]), status="succeeded", exit_code=exit_code, error_message=None
        )
        return {"state": "succeeded", "outputs": _outputs(run)}
    details = {"exit_code": exit_code, "run_status": run_status, "output": _output_tail(run.get("stdout"))}
    if outcome == "failure":
        raise await _fail(record, f"{reason}, which fails this step.", exit_code=exit_code, details=details)
    retry_at = now + timedelta(minutes=config.retry_minutes)
    if config.other_codes == OTHER_CODES_RETRY and not timed_out and (
        not isinstance(deadline_at, datetime) or retry_at < deadline_at
    ):
        await workflow_repo.schedule_script_step_retry(
            int(record["id"]), next_attempt_at=retry_at, exit_code=exit_code, error_message=reason[:2000]
        )
        return {
            "state": "waiting",
            "message": f"{reason}; running it again in {config.retry_minutes} minutes",
        }
    if config.other_codes == OTHER_CODES_RETRY:
        raise await _fail(record, f"{reason}. {timeout_message}", exit_code=exit_code, details=details)
    raise await _fail(
        record,
        f"{reason}; the step continues only on exit code {_describe_codes(config.success_codes)}.",
        exit_code=exit_code,
        details=details,
    )


async def _queue_or_fail(
    record: Mapping[str, Any], config: ScriptStepConfig, company_id: int
) -> dict[str, Any]:
    try:
        return await _queue_run(record=record, config=config, company_id=company_id)
    except ScriptStepFailed as exc:
        await workflow_repo.finish_script_step_run(
            int(record["id"]), status="failed", exit_code=None, error_message=str(exc)[:2000]
        )
        raise


# --------------------------------------------------------------------------- #
# Designer choices
# --------------------------------------------------------------------------- #


async def designer_choices(company_id: int) -> dict[str, list[dict[str, str]]]:
    """The scripts and devices a Run Script step can use for ``company_id``."""

    scripts = await rmm_repo.list_scripts(company_id=company_id)
    agents = await rmm_repo.list_company_agents(company_id)
    script_options = [
        {
            "value": str(script["id"]),
            "label": (
                f"{script.get('name')} ({'Common' if script.get('company_id') is None else script.get('folder') or 'Company'})"
            ),
        }
        for script in scripts
    ]
    seen_assets: set[int] = set()
    asset_options: list[dict[str, str]] = []
    for agent in agents:
        asset_id = agent.get("asset_id")
        if asset_id is None or int(asset_id) in seen_assets:
            continue
        seen_assets.add(int(asset_id))
        name = agent.get("asset_name") or agent.get("hostname") or f"Asset {asset_id}"
        os_label = str(agent.get("os") or "").strip()
        asset_options.append(
            {"value": str(int(asset_id)), "label": f"{name} ({os_label})" if os_label else str(name)}
        )
    return {"scripts": script_options, "assets": asset_options}
