"""The scripts a patch policy runs on each device before and after patching.

A policy stores ``{"pre": script, "post": script}`` (``rmm_patch_policies.scripts_json``),
either of which may be missing. Each script holds ``script_id``, ``script_name``,
``timeout_seconds`` and ``entries_encrypted`` (its values, encrypted as for
schedules); the pre script also ``on_failure``: ``skip`` leaves the policy's
updates for the next run, ``continue`` installs them anyway.

They run inside the patch job (``rmm_builtin/patch.ps1``), so patching never
starts before the pre script finishes and a restart waits for the post script.
:func:`attach` adds the current script content and this device's values as the
device collects the job; the queued job only names the policies.
"""

from __future__ import annotations

import base64
import json
from typing import Any, Mapping

from app.repositories import rmm as rmm_repo
from app.security.encryption import encrypt_secret
from app.services import rmm_action_steps, rmm_automation, rmm_scripts
from app.services.rmm_scripts import RunRequestError

PHASES = {"pre": "Before patching", "post": "After patching"}
FAILURE_MODES = {"skip": "Skip this policy's updates", "continue": "Install the updates anyway"}
DEFAULT_TIMEOUT_MINUTES = 10
MAX_TIMEOUT_MINUTES = 60
# Windows limits one environment variable to 32,767 characters.
MAX_VALUES_LENGTH = 30_000
VALUES_ENV = "MYPORTAL_PATCH_SCRIPT_VALUES"


def field_prefix(phase: str) -> str:
    """The form field names of one script start with this."""

    return f"{phase}_script_"


def problem(script: Mapping[str, Any]) -> str | None:
    """Why ``script`` cannot run as part of patching, or ``None`` when it can."""

    if script.get("language") != "powershell" or "windows" not in (script.get("platforms") or []):
        return "Choose a PowerShell script that is enabled for Windows."
    if script.get("default_run_as") == "user":
        return "This script runs as the logged-in user. Patching runs as System, so choose another script."
    if script.get("files"):
        return "Scripts with associated files cannot run as part of patching. Choose another script."
    return None


def valid(scripts: Any) -> bool:
    """Whether saved scripts are usable. A policy with damaged ones must not patch without them."""

    if scripts is None:
        return True
    if not isinstance(scripts, dict) or not scripts or not set(scripts) <= set(PHASES):
        return False
    for phase, step in scripts.items():
        if not isinstance(step, dict) or not isinstance(step.get("script_id"), int):
            return False
        seconds = step.get("timeout_seconds")
        if not isinstance(seconds, int) or not 60 <= seconds <= MAX_TIMEOUT_MINUTES * 60:
            return False
        if phase == "pre" and step.get("on_failure") not in FAILURE_MODES:
            return False
    return True


async def choices(company_id: int) -> list[dict[str, Any]]:
    """The scripts a policy can use, with the fields to fill in for each."""

    return [{"id": int(script["id"]), "name": script["name"], "path": script["path"],
             "common": script.get("company_id") is None, "fields": rmm_scripts.script_fields(script)}
            for script in await rmm_repo.list_scripts(company_id=company_id) if problem(script) is None]


async def parse(payload: Mapping[str, Any], *, company_id: int | None,
                existing: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """The scripts chosen in the policy form, or ``None`` when there are none.

    ``company_id`` limits them to that company's and Common ones (None: only
    Common). ``existing`` is the saved policy's scripts: a secret left blank
    keeps its saved value. Raises :class:`RunRequestError`."""

    errors: dict[str, str] = {}
    result: dict[str, Any] = {}
    for phase, label in PHASES.items():
        prefix = field_prefix(phase)
        if not str(payload.get(prefix + "id") or "").strip():
            continue
        try:
            script = await rmm_automation._scoped_script(payload.get(prefix + "id"), company_id)
        except RunRequestError as exc:
            errors[prefix + "id"] = f"{label}: " + " ".join(exc.errors.values())
            continue
        reason = problem(script)
        if reason:
            errors[prefix + "id"] = f"{label}: {reason}"
            continue
        try:
            minutes = int(str(payload.get(prefix + "timeout_minutes") or DEFAULT_TIMEOUT_MINUTES))
            if not 1 <= minutes <= MAX_TIMEOUT_MINUTES:
                raise ValueError
        except ValueError:
            errors[prefix + "timeout_minutes"] = f"{label}: enter a time limit from 1 to {MAX_TIMEOUT_MINUTES} minutes."
            continue
        previous = (existing or {}).get(phase) or {}
        saved = previous.get("entries_encrypted") if previous.get("script_id") == int(script["id"]) else None
        entries = rmm_action_steps.script_entries(payload, prefix + "entry:", script, saved, True)
        try:
            rmm_scripts.validate_entries(script, entries)
        except RunRequestError as exc:
            for key in exc.errors:
                errors[f"{prefix}entry:{key}"] = f"{label}: {script['name']} needs a value for {key.split(':', 1)[1]}."
            continue
        step = {"script_id": int(script["id"]), "script_name": str(script["name"]), "timeout_seconds": minutes * 60,
                "entries_encrypted": encrypt_secret(json.dumps(entries)) if entries else None}
        if phase == "pre":
            step["on_failure"] = str(payload.get(prefix + "on_failure") or "skip")
            if step["on_failure"] not in FAILURE_MODES:
                errors[prefix + "on_failure"] = f"{label}: choose what happens if the script fails."
        result[phase] = step
    if errors:
        raise RunRequestError(errors)
    return result or None


async def form_state(scripts: Mapping[str, Any] | None, posted: Mapping[str, Any] | None = None,
                     *, copied: bool = False) -> dict[str, dict[str, Any]]:
    """Each phase's script for the editor. Saved secrets are never sent back.

    ``posted`` shows a form again after an error, with what was typed.
    ``copied`` marks a duplicate, whose secrets have to be entered again."""

    state = {}
    for phase, label in PHASES.items():
        prefix = field_prefix(phase)
        step = (scripts or {}).get(phase) if isinstance(scripts, Mapping) else None
        step = step if isinstance(step, Mapping) else {}
        script_id = step.get("script_id")
        minutes: Any = int(step.get("timeout_seconds") or DEFAULT_TIMEOUT_MINUTES * 60) // 60
        on_failure = step.get("on_failure") or "skip"
        if posted is not None:
            raw = str(posted.get(prefix + "id") or "")
            script_id = int(raw) if raw.isdigit() and len(raw) < 12 else None
            minutes = str(posted.get(prefix + "timeout_minutes") or "")[:8]
            on_failure = posted.get(prefix + "on_failure") or "skip"
        script = await rmm_repo.get_script(int(script_id)) if script_id else None
        if script and posted is not None and problem(script):
            script = None
        fields = rmm_action_steps.script_values(
            step if script_id and step.get("script_id") == script_id else {"entries_encrypted": None}, script)
        for field in fields:
            field["copied"] = bool(copied and field["sensitive"] and field["value_set"])
            if field["copied"]:
                field["value_set"] = False
            if posted is not None:
                field["value"] = str(posted.get(f"{prefix}entry:{field['key']}") or "")[:65535]
        state[phase] = {"label": label, "script_id": script_id, "timeout_minutes": minutes, "on_failure": on_failure,
                        "script_name": step.get("script_name") if step.get("script_id") == script_id else None,
                        "fields": fields}
    return state


def summary(scripts: Any) -> dict[str, Any] | None:
    """The scripts without their values, for the policy list and the audit log."""

    if not scripts or not valid(scripts):
        return None
    return {phase: {key: step.get(key) for key in ("script_id", "script_name", "timeout_seconds", "on_failure")
                    if key in step} for phase, step in scripts.items()}


def total_seconds(policies: list[dict[str, Any]]) -> int:
    """The longest the scripts of ``policies`` can take together."""

    return sum(int(step["timeout_seconds"]) for policy in policies for step in (policy.get("scripts") or {}).values())


def run_inputs(policies: list[dict[str, Any]]) -> list[dict[str, str]]:
    """The scripts as shown in run history."""

    inputs = []
    for phase, label in PHASES.items():
        names = [str(policy["scripts"][phase]["script_name"]) for policy in policies if phase in (policy.get("scripts") or {})]
        if names:
            inputs.append({"key": f"{phase}_scripts", "label": f"{label}, run", "value": ", ".join(names)})
    return inputs


async def _resolve(step: Mapping[str, Any], company_id: int, context: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    script = await rmm_repo.get_script(int(step["script_id"]), with_content=True)
    if not script or not rmm_repo.script_available_to(script, company_id):
        raise RunRequestError({"script": "The script is no longer available. Choose another in the patch policy."})
    reason = problem(script)
    if reason:
        raise RunRequestError({"script": reason})
    entries = rmm_scripts.validate_entries(script, rmm_automation.decrypt_entries(step.get("entries_encrypted")))
    values = await rmm_scripts.resolve_entries(script, entries, context)
    return str(script.get("content") or ""), {"parameters": values["parameters"], "env": values["env"]}


async def attach(agent: Mapping[str, Any], policies: list[dict[str, Any]], job: dict[str, Any]) -> None:
    """Add the scripts of ``policies`` to a patch job being collected by ``agent``.

    Content goes in the job's script and values in its environment, which keeps
    secrets out of PowerShell's script logging. A script that cannot run is sent
    with its ``error``, which the device reports as that script failing."""

    policies = [policy for policy in policies if policy.get("scripts")]
    if not policies:
        return
    company_id = int(agent["company_id"])
    asset_id = int(agent["asset_id"]) if agent.get("asset_id") is not None else None
    context = await rmm_scripts.build_template_context(company_id, asset_id)
    sent: list[dict[str, Any]] = []
    values: list[dict[str, Any]] = []
    for policy in policies:
        for phase in PHASES:
            step = policy["scripts"].get(phase)
            if not step:
                continue
            content, resolved, error = "", {"parameters": {}, "env": {}}, None
            try:
                content, resolved = await _resolve(step, company_id, context)
                if len(json.dumps([*values, resolved])) > MAX_VALUES_LENGTH:
                    resolved = {"parameters": {}, "env": {}}
                    raise RunRequestError({"values": "The script's values are too long to send to the device."})
            except RunRequestError as exc:
                error = "; ".join(exc.errors.values())
            sent.append({"phase": phase, "name": step["script_name"], "policy": policy["name"], "kind": policy["kind"],
                         "package_id": policy["package_id"], "timeout_seconds": step["timeout_seconds"],
                         "on_failure": step.get("on_failure") or "continue", "content": content, "error": error})
            values.append(resolved)
    encoded = base64.b64encode(json.dumps(sent).encode("utf-8")).decode("ascii")
    job["script"] = f"$myPortalPatchScripts = '{encoded}'\n" + job["script"]
    job["env"][VALUES_ENV] = json.dumps(values)
