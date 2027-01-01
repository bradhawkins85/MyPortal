"""Scheduled and onboarding RMM scripts.

Both build on the manual flow in :mod:`app.services.rmm_scripts`: the values a
technician enters are saved (encrypted) with the schedule or onboarding step,
and are resolved per device each time a run is queued.

* **Schedules** run a script on a cron schedule, one time at a chosen date
  and time, or straight away when saved ("run now"), separate from MyPortal's
  own scheduled tasks. A one-time schedule turns itself off once it has run; a
  run-now schedule is saved already off, so it can be run again later. :func:`automation_loop` checks for due schedules every
  :data:`TICK_SECONDS` on one instance at a time. A device that still has an
  unfinished run from the same schedule is skipped rather than given a second.
* **Onboarding** runs a company's ordered list of scripts the first time one of
  its devices' RMM agent enrols and sends its first inventory snapshot. Each step
  selects all devices, matching tags or advanced device rules. Devices outside the selection skip the step. Steps run
  one at a time; the next is queued only once the previous one has finished. A
  failed step stops the sequence unless that step is set to continue on
  failure. A step set to skip existing assets runs only on devices enrolled
  after that option was turned on. :func:`advance_onboarding` moves a sequence
  on when a result arrives, and the loop re-checks running sequences so a run that expires or is
  cancelled still moves its sequence on. A step can install Chocolatey
  packages instead of running a script; those steps run on Windows devices
  only, through the built-in patch job (see :func:`register_package_steps`).
  Steps with no company run for every company, before each company's own
  steps; their device rules (such as "Company name is not …") decide where
  they apply. Only scripts in Common/ can be used for them.
"""

from __future__ import annotations

import asyncio
import json
import random
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Iterable, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import CroniterBadDateError, croniter

from app.core.config import get_settings
from app.core.logging import log_info, log_warning
from app.repositories import assets as assets_repo
from app.repositories import rmm as rmm_repo
from app.repositories import rmm_automation as automation_repo
from app.repositories import rmm_inventory as inventory_repo
from app.repositories import tags as tags_repo
from app.security.encryption import decrypt_secret, encrypt_secret
from app.services import cron_expression, rmm_device_targeting, rmm_scripts
from app.services.rmm_scripts import RunRequestError
from app.services.singleton_jobs import singleton_run

TICK_SECONDS = 30

TARGET_MODES = ("all", "tags", "assets", "rules")
MAX_SCHEDULE_ASSETS = rmm_scripts.MAX_TARGETS_PER_RUN
MAX_SCHEDULE_TAGS = 50

_FINISH_WORDS = {
    "failed": "failed",
    "timed_out": "timed out",
    "cancelled": "was cancelled",
    "aborted": "was aborted",
    "expired": "expired before the device collected it",
}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


# --------------------------------------------------------------------------- #
# Saved values
# --------------------------------------------------------------------------- #


def decrypt_entries(blob: Any) -> dict[str, str]:
    if not blob:
        return {}
    try:
        values = json.loads(decrypt_secret(str(blob), allow_plaintext=False))
    except Exception:  # noqa: BLE001 - a corrupt value is treated as empty
        log_warning("Saved RMM script values could not be decrypted")
        return {}
    return {str(key): str(value) for key, value in values.items()} if isinstance(values, dict) else {}


def editable_values(script: Mapping[str, Any], entries: Mapping[str, str]) -> dict[str, str]:
    """Saved values for the editor. Typed secrets come back masked; saving the
    mask unchanged keeps the stored secret."""

    values: dict[str, str] = {}
    for field_def in rmm_scripts.script_fields(script):
        value = entries.get(field_def["key"], "")
        if value and field_def.get("sensitive") and "{{" not in value:
            value = rmm_scripts.SENSITIVE_MASK
        if value:
            values[field_def["key"]] = value
    return values


def _merge_entries(
    script: Mapping[str, Any], submitted: Mapping[str, Any], previous: Mapping[str, str]
) -> dict[str, str]:
    merged = {str(key): "" if value is None else str(value) for key, value in submitted.items()}
    for field_def in rmm_scripts.script_fields(script):
        key = field_def["key"]
        if field_def.get("sensitive") and merged.get(key) == rmm_scripts.SENSITIVE_MASK:
            merged[key] = previous.get(key, "")
    entries = rmm_scripts.validate_entries(script, merged)
    return {key: value for key, value in entries.items() if value}


async def _scoped_script(script_id: Any, company_id: int | None) -> dict[str, Any]:
    try:
        script = await rmm_repo.get_script(int(script_id))
    except (TypeError, ValueError):
        script = None
    if company_id is None:
        if not script or not script.get("is_active"):
            raise RunRequestError({"script": "Choose a script."})
        if script.get("company_id") is not None:
            raise RunRequestError({"script": "Only scripts in Common/ can run for every company."})
        return script
    if not rmm_repo.script_available_to(script, company_id):
        raise RunRequestError({"script": "Choose a script."})
    return script  # type: ignore[return-value]


# --------------------------------------------------------------------------- #
# Cron
# --------------------------------------------------------------------------- #


def default_timezone() -> str:
    return str(get_settings().default_timezone or "UTC")


def validate_timezone(name: Any) -> str:
    text = str(name or "").strip() or default_timezone()
    try:
        ZoneInfo(text)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise RunRequestError({"timezone": "Enter a time zone such as Australia/Sydney or UTC."}) from exc
    return text


def validate_cron(expression: Any) -> str:
    try:
        return cron_expression.validate(str(expression or ""))
    except ValueError as exc:
        raise RunRequestError({"cron": f"Check the schedule: {exc}."}) from exc


def next_runs(expression: str, tz_name: str, *, after: datetime | None = None, count: int = 1) -> list[datetime]:
    """The next ``count`` times (naive UTC) the cron expression fires in ``tz_name``."""

    zone = ZoneInfo(tz_name)
    start = (after or _utcnow()).replace(tzinfo=timezone.utc).astimezone(zone)
    times: list[datetime] = []
    try:
        iterator = croniter(cron_expression.for_croniter(expression), start)
        for _ in range(count):
            times.append(iterator.get_next(datetime).astimezone(timezone.utc).replace(tzinfo=None))
    except (CroniterBadDateError, ValueError, KeyError):
        # No (further) times exist, e.g. a date that never occurs: return what we have.
        return times
    return times


def next_run_after(expression: str, tz_name: str, after: datetime | None = None) -> datetime | None:
    times = next_runs(expression, tz_name, after=after)
    return times[0] if times else None


def parse_run_once(value: Any, tz_name: str) -> datetime:
    """A one-time schedule's date and time as naive UTC.

    A value without an offset (what a ``datetime-local`` input sends) is read in
    ``tz_name``, the schedule's time zone."""

    text = str(value or "").strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00")) if text else None
    except ValueError:
        parsed = None
    if parsed is None:
        raise RunRequestError({"run_once_at": "Choose the date and time to run the script."})
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=ZoneInfo(tz_name))
    return parsed.astimezone(timezone.utc).replace(tzinfo=None, second=0, microsecond=0)


def run_once_local(value: Any, tz_name: str) -> str | None:
    """A stored one-time run (naive UTC) as ``YYYY-MM-DDTHH:MM`` in ``tz_name``, for the editor."""

    moment = _naive_utc(value)
    if moment is None:
        return None
    try:
        zone = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        zone = ZoneInfo("UTC")
    return moment.replace(tzinfo=timezone.utc).astimezone(zone).strftime("%Y-%m-%dT%H:%M")


def schedule_next_run(schedule: Mapping[str, Any], after: datetime | None = None) -> datetime | None:
    """When an enabled schedule next runs: its one-time run if still ahead, else the cron's next time."""

    if schedule.get("run_once_at"):
        run_once = _naive_utc(schedule["run_once_at"])
        return run_once if run_once is not None and run_once > (after or _utcnow()) else None
    return next_run_after(str(schedule["cron"]), str(schedule["timezone"]), after=after)


# --------------------------------------------------------------------------- #
# Schedules
# --------------------------------------------------------------------------- #


def _int_list(values: Iterable[Any] | None, limit: int, key: str, label: str) -> list[int]:
    try:
        cleaned = list(dict.fromkeys(int(value) for value in values or []))
    except (TypeError, ValueError) as exc:
        raise RunRequestError({key: f"Choose {label} from the list."}) from exc
    if len(cleaned) > limit:
        raise RunRequestError({key: f"Choose at most {limit} {label}."})
    return cleaned


async def save_schedule(
    *,
    schedule_id: int | None,
    company_id: int | None,
    payload: Mapping[str, Any],
    user_id: int | None,
) -> int:
    """Create or update a schedule. ``company_id`` None makes it run for every company."""

    errors: dict[str, str] = {}
    name = str(payload.get("name") or "").strip()[:255]
    if not name:
        errors["name"] = "Give the schedule a name."
    script = await _scoped_script(payload.get("script_id"), company_id)
    tz_name = validate_timezone(payload.get("timezone"))
    enabled = bool(payload.get("enabled", True))
    run_once_at: datetime | None = None
    frequency = str(payload.get("frequency") or "recurring")
    if frequency == "now":
        # Run straight away (the caller runs it): saved as a one-time run that has already happened.
        cron = ""
        run_once_at = _utcnow().replace(second=0, microsecond=0)
        enabled = False
    elif frequency == "once":
        cron = ""
        run_once_at = parse_run_once(payload.get("run_once_at"), tz_name)
        if enabled and run_once_at <= _utcnow():
            errors["run_once_at"] = "Choose a date and time in the future."
    else:
        cron = validate_cron(payload.get("cron"))
    target_mode = str(payload.get("target_mode") or "all")
    if target_mode not in TARGET_MODES or (target_mode == "assets" and company_id is None):
        errors["target_mode"] = "Choose which devices to run on."
    target_rules = rmm_device_targeting.parse_rules(payload, errors)
    asset_ids = _int_list(payload.get("asset_ids"), MAX_SCHEDULE_ASSETS, "assets", "devices")
    tag_ids = _int_list(payload.get("tag_ids"), MAX_SCHEDULE_TAGS, "tags", "tags")
    if target_mode == "assets":
        for asset_id in asset_ids:
            asset = await assets_repo.get_asset_by_id(asset_id)
            if not asset or int(asset.get("company_id") or 0) != int(company_id or 0):
                errors["assets"] = "Choose devices from this company."
                break
        if not asset_ids:
            errors["assets"] = "Choose at least one device."
    else:
        asset_ids = []
    if target_mode == "tags":
        tag_ids = await tags_repo.existing_tag_ids(tag_ids)
        if not tag_ids:
            errors["tags"] = "Choose at least one tag."
    else:
        tag_ids = []

    previous: dict[str, str] = {}
    if schedule_id is not None:
        existing = await automation_repo.get_schedule(schedule_id, with_secrets=True)
        if existing and int(existing["script_id"]) == int(script["id"]):
            previous = decrypt_entries(existing.get("entries_encrypted"))
    try:
        entries = _merge_entries(script, payload.get("values") or {}, previous)
    except RunRequestError as exc:
        errors.update(exc.errors)
        entries = {}
    run_as = "system"
    try:
        run_as = rmm_scripts.script_run_as(script, payload.get("run_as"))
    except RunRequestError as exc:
        errors.update(exc.errors)
    if errors:
        raise RunRequestError(errors)

    values = {
        "name": name,
        "company_id": company_id,
        "script_id": int(script["id"]),
        "cron": cron,
        "timezone": tz_name,
        "target_mode": target_mode,
        "target_rules": target_rules,
        "asset_ids": asset_ids,
        "tag_ids": tag_ids,
        "entries_encrypted": encrypt_secret(json.dumps(entries)),
        "inputs": rmm_scripts.stored_inputs(script, entries),
        "timeout_seconds": rmm_scripts.clamp_timeout(
            payload.get("timeout_seconds"), int(script.get("default_timeout_seconds") or 600)
        ),
        "queue_timeout_seconds": rmm_scripts.queue_timeout_override(payload.get("queue_timeout_seconds")),
        "run_as": run_as,
        "is_enabled": enabled,
        "run_once_at": run_once_at,
        "next_run_at": schedule_next_run({"cron": cron, "timezone": tz_name, "run_once_at": run_once_at}) if enabled else None,
        "created_by_user_id": user_id,
    }
    if schedule_id is None:
        return await automation_repo.create_schedule(values)
    await automation_repo.update_schedule(schedule_id, values)
    return schedule_id


async def set_schedule_enabled(schedule: Mapping[str, Any], enabled: bool) -> None:
    next_at = schedule_next_run(schedule) if enabled else None
    if enabled and next_at is None and schedule.get("run_once_at"):
        raise RunRequestError({"run_once_at": "This one-time schedule's time has passed. Edit it to choose a new time."})
    await automation_repo.set_schedule_enabled(int(schedule["id"]), enabled, next_at)


async def schedule_targets(schedule: Mapping[str, Any], script: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Agents the schedule runs on: in scope, allowed the script, and matching its device selection."""

    company_id = schedule.get("company_id")
    agents = await automation_repo.list_active_agents(company_id=int(company_id) if company_id is not None else None)
    agents = [agent for agent in agents if rmm_repo.script_available_to(dict(script), int(agent["company_id"]))
              and rmm_scripts.platform_allowed(script, agent)]
    mode = schedule.get("target_mode") or "all"
    if mode == "rules" or schedule.get("target_rules") is not None:
        return await rmm_device_targeting.filter_agents(agents, schedule.get("target_rules"))
    if mode not in TARGET_MODES:
        return []
    if mode == "assets":
        wanted = {int(item) for item in schedule.get("asset_ids") or []}
        return [agent for agent in agents if agent.get("asset_id") is not None and int(agent["asset_id"]) in wanted]
    if mode == "tags":
        tagged = set(
            await tags_repo.list_asset_ids_with_tags(
                schedule.get("tag_ids") or [], company_id=int(company_id) if company_id is not None else None
            )
        )
        return [agent for agent in agents if agent.get("asset_id") is not None and int(agent["asset_id"]) in tagged]
    return agents


def _plural(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


async def run_schedule(
    schedule_id: int, *, requested_by_user_id: int | None = None, now: datetime | None = None
) -> dict[str, Any]:
    """Queue the schedule's script on each of its devices and record a summary."""

    now = now or _utcnow()
    schedule = await automation_repo.get_schedule(schedule_id, with_secrets=True)
    if not schedule:
        return {"queued": [], "problems": [], "summary": "Schedule not found."}
    script = await rmm_repo.get_script(int(schedule["script_id"]), with_content=True)
    if not script or not script.get("is_active"):
        summary = "Not run: the script is no longer in Gitea."
        await automation_repo.record_schedule_run(schedule_id, summary)
        return {"queued": [], "problems": [], "summary": summary}

    entries = decrypt_entries(schedule.get("entries_encrypted"))
    inputs = schedule.get("inputs") or []
    timeout = rmm_scripts.clamp_timeout(schedule.get("timeout_seconds"), 600)
    queue_wait = rmm_scripts.queue_timeout(schedule.get("queue_timeout_seconds"),
                                           int(script.get("default_queue_timeout_seconds") or 0))
    expires_at = now + timedelta(seconds=queue_wait) if queue_wait else None

    pending = await automation_repo.pending_schedule_agents(schedule_id)
    queued: list[dict[str, Any]] = []
    problems: list[dict[str, Any]] = []
    still_waiting = 0
    for agent in await schedule_targets(schedule, script):
        if int(agent["id"]) in pending:
            still_waiting += 1
            continue
        try:
            run_id = await rmm_scripts.queue_for_agent(
                script=script, agent=agent, entries=entries, inputs=inputs, timeout_seconds=timeout,
                requested_by_user_id=requested_by_user_id, run_source="schedule", schedule_id=schedule_id,
                expires_at=expires_at, queue_timeout_seconds=queue_wait,
                run_as=schedule.get("run_as") or "system",
            )
        except RunRequestError as exc:
            problems.append({
                "agent_id": agent["id"], "asset_id": agent.get("asset_id"), "hostname": agent.get("hostname"),
                "message": "; ".join(exc.errors.values()),
            })
            continue
        queued.append({"run_id": run_id, "agent_id": agent["id"], "asset_id": agent.get("asset_id")})

    parts = [f"Queued on {_plural(len(queued), 'device')}"]
    if still_waiting:
        parts.append(f"{still_waiting} still busy with the last run")
    if problems:
        parts.append(f"{len(problems)} could not run it ({problems[0]['message']})")
    summary = "; ".join(parts) + "."
    await automation_repo.record_schedule_run(schedule_id, summary)
    log_info("RMM schedule ran", schedule_id=schedule_id, queued=len(queued), problems=len(problems))
    return {"queued": queued, "problems": problems, "summary": summary}


async def run_due_schedules(now: datetime | None = None) -> int:
    """Run every schedule whose time has come. Missed times are not caught up:
    a schedule that was due several times while MyPortal was down runs once."""

    now = now or _utcnow()
    ran = 0
    for row in await automation_repo.due_schedule_ids(now):
        schedule = await automation_repo.get_schedule(int(row["id"]))
        if not schedule:
            continue
        once = bool(schedule.get("run_once_at"))
        new_next = None if once else next_run_after(str(schedule["cron"]), str(schedule["timezone"]), after=now)
        if not await automation_repo.claim_schedule(int(row["id"]), row["next_run_at"], new_next, turn_off=once):
            continue
        try:
            await run_schedule(int(row["id"]), now=now)
            ran += 1
        except Exception as exc:  # noqa: BLE001 - one bad schedule must not stop the rest
            log_warning("RMM schedule failed", schedule_id=row["id"], error=str(exc))
            await automation_repo.record_schedule_run(int(row["id"]), "Not run: an error occurred. See the logs.")
    return ran


# --------------------------------------------------------------------------- #
# Onboarding steps
# --------------------------------------------------------------------------- #

# Chocolatey steps are validated and queued by app.services.rmm_software_updates,
# registered by the feature pack so this module need not import it (it imports
# this one through rmm_patching).
PackageValidator = Callable[[Iterable[Any]], list[str]]
VersionValidator = Callable[[Any, list[str], str], "str | None"]
PackageQueuer = Callable[..., Awaitable[int | None]]
_PACKAGE_STEPS: dict[str, Any] = {}


def register_package_steps(*, validate: PackageValidator, queue: PackageQueuer,
                           validate_version: VersionValidator | None = None) -> None:
    _PACKAGE_STEPS.update(validate=validate, queue=queue, validate_version=validate_version)


def _target(payload: Mapping[str, Any], errors: dict[str, str], tag_ids: list[int]) -> tuple[str, Any, list[int]]:
    target_mode = str(payload.get("target_mode") or "tags")
    target_rules = rmm_device_targeting.parse_rules(payload, errors)
    if target_mode not in {"all", "tags", "rules"}:
        errors["target_mode"] = "Choose all devices, tags or device rules."
    if target_mode == "tags" and not tag_ids:
        errors["tags"] = "Choose at least one tag, such as Server or Workstation."
    return target_mode, target_rules, tag_ids if target_mode == "tags" else []


async def _skip_existing_before(payload: Mapping[str, Any], step_id: int | None) -> datetime | None:
    """The cutoff for "skip existing assets": kept from the saved step while the
    option stays on, so editing a step does not skip devices enrolled since."""

    if not payload.get("skip_existing_assets"):
        return None
    existing = await automation_repo.get_step(step_id) if step_id is not None else None
    if existing and existing.get("skip_existing_before") is not None:
        return existing["skip_existing_before"]
    return _utcnow().replace(microsecond=0)


async def _save_package_step(*, step_id: int | None, company_id: int | None, payload: Mapping[str, Any],
                             user_id: int | None) -> int:
    errors: dict[str, str] = {}
    if "validate" not in _PACKAGE_STEPS:
        raise RunRequestError({"package_ids": "Chocolatey steps are unavailable."})
    package_version = None
    try:
        package_ids = _PACKAGE_STEPS["validate"](payload.get("package_ids") or [])
        if _PACKAGE_STEPS.get("validate_version"):
            package_version = _PACKAGE_STEPS["validate_version"](payload.get("package_version"), package_ids, "install")
    except RunRequestError as exc:
        errors.update(exc.errors)
        package_ids = []
    tag_ids = await tags_repo.existing_tag_ids(
        _int_list(payload.get("tag_ids"), MAX_SCHEDULE_TAGS, "tags", "tags")
    )
    target_mode, target_rules, tag_ids = _target(payload, errors, tag_ids)
    if errors:
        raise RunRequestError(errors)
    values = {
        "company_id": company_id, "target_mode": target_mode, "target_rules": target_rules,
        "script_id": None, "tag_ids": tag_ids, "entries_encrypted": None,
        "inputs": [{"key": "applications", "label": "Applications", "value": ", ".join(package_ids)}]
        + ([{"key": "version", "label": "Version", "value": package_version}] if package_version else []),
        "timeout_seconds": 7200, "continue_on_failure": bool(payload.get("continue_on_failure")),
        "package_ids": package_ids, "package_version": package_version, "created_by_user_id": user_id,
        "skip_existing_before": await _skip_existing_before(payload, step_id),
    }
    if step_id is None:
        return await automation_repo.create_step(values)
    await automation_repo.update_step(step_id, values)
    return step_id


async def save_step(
    *,
    step_id: int | None,
    company_id: int | None,
    payload: Mapping[str, Any],
    user_id: int | None,
) -> int:
    """Create or update an onboarding step with all, tag or rule targeting.
    A payload with ``kind`` ``chocolatey`` installs ``package_ids`` instead.
    ``company_id`` None makes the step run for every company."""

    if payload.get("kind") == "chocolatey":
        return await _save_package_step(step_id=step_id, company_id=company_id, payload=payload, user_id=user_id)
    errors: dict[str, str] = {}
    script = await _scoped_script(payload.get("script_id"), company_id)
    tag_ids = await tags_repo.existing_tag_ids(
        _int_list(payload.get("tag_ids"), MAX_SCHEDULE_TAGS, "tags", "tags")
    )
    target_mode, target_rules, tag_ids = _target(payload, errors, tag_ids)
    previous: dict[str, str] = {}
    if step_id is not None:
        existing = await automation_repo.get_step(step_id, with_secrets=True)
        if existing and existing.get("script_id") is not None and int(existing["script_id"]) == int(script["id"]):
            previous = decrypt_entries(existing.get("entries_encrypted"))
    try:
        entries = _merge_entries(script, payload.get("values") or {}, previous)
    except RunRequestError as exc:
        errors.update(exc.errors)
        entries = {}
    run_as = "system"
    try:
        run_as = rmm_scripts.script_run_as(script, payload.get("run_as"))
    except RunRequestError as exc:
        errors.update(exc.errors)
    if errors:
        raise RunRequestError(errors)
    values = {
        "company_id": company_id,
        "target_mode": target_mode,
        "target_rules": target_rules,
        "script_id": int(script["id"]),
        "package_ids": [],
        "tag_ids": tag_ids,
        "entries_encrypted": encrypt_secret(json.dumps(entries)),
        "inputs": rmm_scripts.stored_inputs(script, entries),
        "timeout_seconds": rmm_scripts.clamp_timeout(
            payload.get("timeout_seconds"), int(script.get("default_timeout_seconds") or 600)
        ),
        "queue_timeout_seconds": rmm_scripts.queue_timeout_override(payload.get("queue_timeout_seconds")),
        "continue_on_failure": bool(payload.get("continue_on_failure")),
        "run_as": run_as,
        "skip_existing_before": await _skip_existing_before(payload, step_id),
        "created_by_user_id": user_id,
    }
    if step_id is None:
        return await automation_repo.create_step(values)
    await automation_repo.update_step(step_id, values)
    return step_id


async def reorder_steps(company_id: int | None, step_ids: Iterable[Any]) -> None:
    """Reorder a company's steps, or (``company_id`` None) the every-company steps."""

    current = [int(step["id"]) for step in await automation_repo.list_steps(company_id=company_id)]
    try:
        wanted = [int(step_id) for step_id in step_ids]
    except (TypeError, ValueError) as exc:
        raise RunRequestError({"order": "Refresh the page and try again."}) from exc
    if sorted(wanted) != sorted(current) or len(set(wanted)) != len(wanted):
        raise RunRequestError({"order": "The list changed since the page loaded. Refresh and try again."})
    await automation_repo.set_step_positions(wanted)


async def tag_names() -> dict[int, str]:
    return {int(tag["id"]): str(tag["name"]) for tag in await tags_repo.list_tags()}


def step_name(step: Mapping[str, Any]) -> str:
    if step.get("kind") == "chocolatey":
        version = f" {step['package_version']}" if step.get("package_version") else ""
        return "Install " + ", ".join(step.get("package_ids") or []) + version + " (Chocolatey)"
    return step.get("script_name") or "Script"


async def list_plan_steps(company_id: int) -> list[dict[str, Any]]:
    """The every-company steps, then the company's own, in the order they run."""

    return await automation_repo.list_steps(company_id=None) + await automation_repo.list_steps(company_id=company_id)


async def build_plan(company_id: int) -> list[dict[str, Any]]:
    """The every-company and company steps, in order, as a fresh onboarding plan."""

    names = await tag_names()
    return [
        {
            "step_id": int(step["id"]),
            "script_id": int(step["script_id"]) if step.get("script_id") is not None else None,
            "script_name": step_name(step),
            "tags": [names[tag_id] for tag_id in step.get("tag_ids") or [] if tag_id in names],
            "continue_on_failure": bool(step.get("continue_on_failure")),
            "scope": step.get("scope") or "company",
            "status": "pending",
            "run_id": None,
            "message": None,
        }
        for step in await list_plan_steps(company_id)
    ]


# --------------------------------------------------------------------------- #
# Onboarding runs
# --------------------------------------------------------------------------- #


class _StepSkipped(Exception):
    """The step does not apply to this device (its tags do not match, or it
    was deleted after the sequence started)."""


async def start_onboarding(
    agent: Mapping[str, Any], *, started_by_user_id: int | None = None, wait_for_inventory: bool = False,
) -> int | None:
    """Start the onboarding sequence on ``agent``'s device. Returns its id, or
    ``None`` when there are no steps. Raises ``ValueError`` if one is running.
    Automatic enrolment sets ``wait_for_inventory`` so target evaluation waits
    for the first saved snapshot; explicitly requested reruns start immediately.
    """

    if agent.get("company_id") is None:
        return None
    if await automation_repo.agent_has_running_onboarding(int(agent["id"])):
        raise ValueError("Onboarding is already running on this device.")
    plan = await build_plan(int(agent["company_id"]))
    if not plan:
        return None
    onboarding_id = await automation_repo.create_onboarding_run(
        agent_id=int(agent["id"]),
        company_id=int(agent["company_id"]),
        asset_id=int(agent["asset_id"]) if agent.get("asset_id") is not None else None,
        plan=plan,
        started_by_user_id=started_by_user_id,
        wait_for_inventory=wait_for_inventory,
    )
    log_info("RMM onboarding started", onboarding_run_id=onboarding_id, agent_id=agent["id"], steps=len(plan))
    await advance_onboarding(onboarding_id)
    return onboarding_id


async def on_agent_enrolled(agent_id: int) -> int | None:
    """Register automatic onboarding, pending the first inventory. Never blocks enrolment."""

    try:
        agent = await rmm_repo.get_agent(agent_id)
        return await start_onboarding(agent, wait_for_inventory=True) if agent else None
    except Exception as exc:  # noqa: BLE001 - logged; the agent is enrolled either way
        log_warning("RMM onboarding could not start", agent_id=agent_id, error=str(exc))
        return None


async def device_matches_tags(agent: Mapping[str, Any], tag_ids: list[int]) -> bool:
    """True when the agent's asset (or its company) carries any of ``tag_ids``.
    Automatic tags such as Server or Workstation are refreshed first, since a
    newly enrolled device may not have them yet."""

    asset_id = agent.get("asset_id")
    if asset_id is None or not tag_ids:
        return False
    try:
        await tags_repo.refresh_asset_auto_tags(int(asset_id))
    except Exception as exc:  # noqa: BLE001 - match on the tags it already has
        log_warning("Automatic tags could not be refreshed", asset_id=asset_id, error=str(exc))
    matching = await tags_repo.list_asset_ids_with_tags(tag_ids, company_id=int(agent["company_id"]))
    return int(asset_id) in matching


def _naive_utc(value: Any) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value


async def _existed_before(agent: Mapping[str, Any], cutoff: Any) -> bool:
    """True when the step skips existing devices and ``agent``'s device enrolled before ``cutoff``."""

    cutoff = _naive_utc(cutoff)
    if cutoff is None:
        return False
    enrolled = _naive_utc(await automation_repo.device_enrolled_at(int(agent["id"])))
    return enrolled is not None and enrolled < cutoff


async def _queue_step(onboarding: Mapping[str, Any], entry: Mapping[str, Any]) -> int:
    agent = await rmm_repo.get_agent(int(onboarding["agent_id"])) if onboarding.get("agent_id") else None
    if not agent or agent.get("status") != "active":
        raise RunRequestError({"device": "The device's RMM agent is no longer enrolled."})
    step = await automation_repo.get_step(int(entry["step_id"]), with_secrets=True)
    if not step:
        raise _StepSkipped("Removed from the onboarding list.")
    if await _existed_before(agent, step.get("skip_existing_before")):
        raise _StepSkipped("The device was enrolled before this step was set to skip existing devices.")
    mode = step.get("target_mode") or "tags"
    if mode == "rules" or step.get("target_rules") is not None:
        if not await rmm_device_targeting.device_matches(agent, step.get("target_rules")):
            raise _StepSkipped("The device does not match this step's device rules.")
    elif mode == "tags":
        if not await device_matches_tags(agent, step.get("tag_ids") or []):
            raise _StepSkipped("The device has none of this step's tags.")
    elif mode != "all":
        raise _StepSkipped("The step's device selection is invalid.")
    if step.get("kind") == "chocolatey":
        if str(agent.get("os") or "").lower() != "windows":
            raise _StepSkipped("Chocolatey packages install on Windows devices only.")
        if "queue" not in _PACKAGE_STEPS:
            raise RunRequestError({"package_ids": "Chocolatey steps are unavailable."})
        run_id = await _PACKAGE_STEPS["queue"](
            {**agent, "company_id": int(onboarding["company_id"])}, step.get("package_ids") or [], "install",
            onboarding.get("started_by_user_id"), onboarding_run_id=int(onboarding["id"]),
            **({"version": step["package_version"]} if step.get("package_version") else {}),
        )
        if run_id is None:
            raise _StepSkipped("No packages to install.")
        return run_id
    script = await rmm_repo.get_script(int(step["script_id"]), with_content=True)
    if not rmm_repo.script_available_to(script, int(onboarding["company_id"])):
        raise RunRequestError({"script": "The script is no longer available to this company."})
    if not rmm_scripts.platform_allowed(script, agent):
        raise _StepSkipped("The script is not enabled for the device's platform.")
    entries = rmm_scripts.validate_entries(script, decrypt_entries(step.get("entries_encrypted")))
    return await rmm_scripts.queue_for_agent(
        script=script,  # type: ignore[arg-type]
        agent={**agent, "company_id": int(onboarding["company_id"])},
        entries=entries,
        inputs=rmm_scripts.stored_inputs(script, entries),  # type: ignore[arg-type]
        timeout_seconds=rmm_scripts.clamp_timeout(step.get("timeout_seconds"), 600),
        queue_timeout_seconds=step.get("queue_timeout_seconds"),
        requested_by_user_id=onboarding.get("started_by_user_id"),
        run_source="onboarding",
        onboarding_run_id=int(onboarding["id"]),
        notify=False,
        run_as=step.get("run_as") or "system",
    )


def _stop_message(index: int, entry: Mapping[str, Any], outcome: str) -> str:
    return f"Step {index + 1} ({entry.get('script_name')}) {outcome}, so the remaining steps were not run."


def _mark_rest(plan: list[dict[str, Any]], start: int) -> None:
    for entry in plan[start:]:
        if entry.get("status") == "pending":
            entry["status"] = "not_run"


async def advance_onboarding(onboarding_run_id: int) -> None:
    """Record the current step's outcome and queue the next one, or finish.

    Safe to call at any time and from several workers: it does nothing while
    the current step is still running, and only one caller moves a sequence on.
    """

    onboarding = await automation_repo.get_onboarding_run(onboarding_run_id)
    if not onboarding or onboarding.get("status") != automation_repo.ONBOARDING_ACTIVE:
        return
    plan: list[dict[str, Any]] = list(onboarding.get("plan") or [])
    index = int(onboarding.get("current_index") if onboarding.get("current_index") is not None else -1)
    current_run_id = onboarding.get("current_run_id")
    # Persist this gate so the periodic reconciler cannot evaluate targets early.
    if index < 0 and onboarding.get("wait_for_inventory"):
        inventory = await inventory_repo.get_for_agent(int(onboarding["agent_id"]))
        if not inventory or inventory.get("received_at") is None:
            return
    failed = int(onboarding.get("failed_steps") or 0)

    if 0 <= index < len(plan) and current_run_id is not None:
        run = await rmm_repo.get_run(int(current_run_id))
        status = run["status"] if run else "cancelled"
        if status in rmm_repo.ACTIVE_RUN_STATUSES:
            return
        entry = plan[index]
        entry["status"] = status
        entry["message"] = (run or {}).get("error_message")
        if status != "completed":
            failed += 1
            if not entry.get("continue_on_failure"):
                _mark_rest(plan, index + 1)
                await automation_repo.finish_onboarding_run(
                    onboarding_run_id, status="failed", plan=plan, failed_steps=failed,
                    error_message=_stop_message(index, entry, _FINISH_WORDS.get(status, status)),
                    expected_index=index,
                )
                return

    next_index = index + 1
    while next_index < len(plan):
        entry = plan[next_index]
        try:
            run_id = await _queue_step(onboarding, entry)
        except _StepSkipped as exc:
            entry["status"], entry["message"] = "skipped", str(exc)
            next_index += 1
            continue
        except RunRequestError as exc:
            message = "; ".join(exc.errors.values())
            entry["status"], entry["message"] = "failed", message
            failed += 1
            if not entry.get("continue_on_failure"):
                _mark_rest(plan, next_index + 1)
                await automation_repo.finish_onboarding_run(
                    onboarding_run_id, status="failed", plan=plan, failed_steps=failed,
                    error_message=_stop_message(next_index, entry, f"could not run ({message})"),
                    expected_index=index,
                )
                return
            next_index += 1
            continue
        entry["status"], entry["run_id"] = "queued", run_id
        moved = await automation_repo.advance_onboarding_run(
            onboarding_run_id, expected_index=index, expected_run_id=current_run_id,
            new_index=next_index, new_run_id=run_id, plan=plan, failed_steps=failed,
        )
        if moved:
            rmm_scripts.notify_agent(int(onboarding["agent_id"]))
        else:
            # Another worker moved this sequence on first; drop the duplicate.
            await rmm_repo.cancel_run(run_id)
        return

    await automation_repo.finish_onboarding_run(
        onboarding_run_id, status="completed", plan=plan, failed_steps=failed,
        error_message=f"{_plural(failed, 'step')} failed." if failed else None,
        expected_index=index,
    )
    log_info("RMM onboarding finished", onboarding_run_id=onboarding_run_id, failed_steps=failed)


async def run_finished(run_id: int) -> None:
    """Move an onboarding sequence on after one of its runs finished."""

    run = await rmm_repo.get_run(run_id)
    if run and run.get("onboarding_run_id"):
        await advance_onboarding(int(run["onboarding_run_id"]))


async def cancel_onboarding(onboarding: Mapping[str, Any]) -> bool:
    plan = list(onboarding.get("plan") or [])
    _mark_rest(plan, 0)
    cancelled = await automation_repo.finish_onboarding_run(
        int(onboarding["id"]), status="cancelled", plan=plan, failed_steps=int(onboarding.get("failed_steps") or 0),
        error_message="Cancelled by a technician.",
    )
    if cancelled and onboarding.get("current_run_id"):
        await rmm_repo.cancel_run(int(onboarding["current_run_id"]))
    return cancelled


async def reconcile_onboarding(*, agent_id: int | None = None) -> None:
    for onboarding_id in await automation_repo.running_onboarding_ids(agent_id=agent_id):
        try:
            await advance_onboarding(onboarding_id)
        except Exception as exc:  # noqa: BLE001 - one bad sequence must not stop the rest
            log_warning("RMM onboarding check failed", onboarding_run_id=onboarding_id, error=str(exc))


# --------------------------------------------------------------------------- #
# Background loop
# --------------------------------------------------------------------------- #


# Other RMM jobs run on the same tick, registered by the feature pack so this
# module need not import them (they import it).
_TICK_JOBS: list[Callable[[], Awaitable[Any]]] = []


def register_tick_job(job: Callable[[], Awaitable[Any]]) -> None:
    if job not in _TICK_JOBS:
        _TICK_JOBS.append(job)


@singleton_run("rmm_automation", ttl_seconds=TICK_SECONDS * 3)
async def tick() -> None:
    await rmm_repo.expire_stale_runs()
    await reconcile_onboarding()
    await run_due_schedules()
    for job in list(_TICK_JOBS):
        try:
            await job()
        except Exception as exc:  # noqa: BLE001 - one failing job must not stop the ones after it
            log_warning("RMM background job failed", job=getattr(job, "__module__", repr(job)), error=str(exc))


async def automation_loop() -> None:
    """Run due schedules, move onboarding sequences on and run server-side
    checks, on one instance at a time."""

    await asyncio.sleep(10 + random.uniform(0, 10))  # nosec B311 - start-up jitter, not security
    while True:
        try:
            await tick()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pragma: no cover - logged and retried
            log_warning("RMM automation check failed", error=str(exc))
        await asyncio.sleep(TICK_SECONDS)
