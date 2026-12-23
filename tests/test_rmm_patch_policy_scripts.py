"""Assigning pre and post scripts to patch policies, and sending them with the patch job."""
import base64
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from jinja2 import Environment, FileSystemLoader
from starlette.datastructures import FormData

from app.features.rmm import patch_routes
from app.repositories import rmm as rmm_repo, rmm_patching as repo
from app.services import rmm_patch_scripts as scripts, rmm_patching as patch, rmm_scripts
from app.services.rmm_scripts import RunRequestError
from tests.test_rmm_patching import patch_db, payload  # noqa: F401
from tests.test_rmm_scripts import _enrol, _sync, anyio_backend, sqlite_db  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
BACKUP = "param([Parameter(Mandatory=$true)][string]$Target, [string]$ApiPassword)\nWrite-Output 'backup ✓'\n"


@pytest.fixture
async def library(patch_db, monkeypatch):  # noqa: F811
    await _sync(monkeypatch, {"rmm/Common/Backup.ps1": BACKUP, "rmm/Common/Start.ps1": "Write-Output start\n",
                              "rmm/Common/clean.sh": "#!/bin/bash\necho hi\n", "rmm/Common/AsUser.ps1": "Write-Output u\n",
                              "rmm/Common/WithFile.ps1": "Write-Output f\n", "rmm/Common/Mac.ps1": "Write-Output m\n",
                              "rmm/Companies/Contoso/Local.ps1": "Write-Output local\n"})
    found = {script["name"]: script["id"] for script in await rmm_repo.list_scripts()}
    await rmm_repo.set_script_run_as(found["AsUser"], "user")
    await rmm_repo.set_script_files(found["WithFile"], [{"source_path": "Common/a", "destination": "C:\\a.txt"}])
    await rmm_repo.set_script_platforms(found["Mac"], ["darwin"])
    return found


def _form(found, **values):
    return {"pre_script_id": str(found["Backup"]), "pre_script_entry:param:Target": "{{asset.name}}",
            "pre_script_entry:param:ApiPassword": "s3cret", "pre_script_timeout_minutes": "15",
            "post_script_id": str(found["Start"]), **values}


async def _policy(found, saved=None, **values):
    data = await patch_routes.validated(payload(**_form(found, **values)), 1, True, saved)
    return await repo.get_policy(await repo.save(None, {**data, "updated_by_user_id": 9}))


async def _collect(agent):
    job, = await rmm_scripts.claim_jobs(agent)
    first = job["script"].split("\n", 1)[0]
    sent = json.loads(base64.b64decode(first.split("'")[1])) if first.startswith("$myPortalPatchScripts") else []
    return job, sent


@pytest.mark.anyio
async def test_only_scripts_that_can_run_while_patching_are_offered(library):
    assert {item["name"] for item in await scripts.choices(1)} == {"Backup", "Start", "Local"}
    assert {item["name"] for item in await scripts.choices(2)} == {"Backup", "Start"}
    for name in ("clean", "AsUser", "WithFile", "Mac"):
        with pytest.raises(RunRequestError) as exc:
            await scripts.parse({"post_script_id": library[name]}, company_id=1, existing=None)
        assert "post_script_id" in exc.value.errors
    # Company scripts stay with their company, and out of policies for every company.
    for company_id in (2, None):
        with pytest.raises(RunRequestError):
            await scripts.parse({"pre_script_id": library["Local"]}, company_id=company_id, existing=None)


@pytest.mark.anyio
async def test_problems_are_reported_together_with_the_policy_settings(library):
    form = payload(name="", **_form(library, **{"pre_script_entry:param:Target": " ", "post_script_timeout_minutes": "61"}))
    with pytest.raises(RunRequestError) as exc:
        await patch_routes.validated(form, 1, True, None)
    assert {"name", "pre_script_entry:param:Target", "post_script_timeout_minutes"} <= set(exc.value.errors)
    assert exc.value.errors["pre_script_entry:param:Target"] == "Before patching: Backup needs a value for Target."


@pytest.mark.anyio
async def test_secrets_are_encrypted_kept_when_blank_and_never_shown(library):
    policy = await _policy(library)
    assert "s3cret" not in json.dumps(policy["scripts"])
    assert policy["scripts"]["pre"]["timeout_seconds"] == 900 and policy["scripts"]["pre"]["on_failure"] == "skip"
    assert "entries_encrypted" not in json.dumps(scripts.summary(policy["scripts"]))
    fields = {f["name"]: f for f in (await scripts.form_state(policy["scripts"]))["pre"]["fields"]}
    assert fields["ApiPassword"]["value"] == "" and fields["ApiPassword"]["value_set"]
    assert fields["Target"]["value"] == "{{asset.name}}"

    kept = await _policy(library, policy["scripts"], **{"pre_script_entry:param:ApiPassword": ""})
    entries = scripts.rmm_automation.decrypt_entries(kept["scripts"]["pre"]["entries_encrypted"])
    assert entries["param:ApiPassword"] == "s3cret"
    copied = (await scripts.form_state(policy["scripts"], copied=True))["pre"]["fields"]
    assert [f["name"] for f in copied if f["copied"]] == ["ApiPassword"]


@pytest.mark.anyio
async def test_job_carries_current_scripts_and_this_devices_values(library):
    _, agent = await _enrol(patch.repo.db)
    policy = await _policy(library)
    run_id = await patch.queue(agent, [policy], {policy["id"]}, patch.utcnow() + patch.timedelta(minutes=15))
    run = await rmm_repo.get_run(run_id)
    assert {"key": "pre_scripts", "label": "Before patching, run", "value": "Backup"} in run["inputs"]
    await rmm_repo.db.execute("UPDATE rmm_scripts SET content = 'edited' WHERE id = %s", (library["Start"],))

    job, sent = await _collect(agent)
    assert job["timeout_seconds"] == 7200 + 900 + 600
    assert json.loads(job["env"]["MYPORTAL_PATCH_PLAN"])["script_seconds"] == 1500
    assert [(item["phase"], item["content"], item["error"]) for item in sent] == [
        ("pre", BACKUP, None), ("post", "edited", None)]
    values = json.loads(job["env"]["MYPORTAL_PATCH_SCRIPT_VALUES"])
    assert values[0]["parameters"] == {"Target": "PC-01", "ApiPassword": "s3cret"}
    assert "s3cret" not in job["script"] and "s3cret" not in base64.b64decode(job["script"].split("'")[1]).decode()
    assert job["sha256"] == hashlib.sha256(job["script"].encode()).hexdigest()
    assert "function Invoke-MyPortalPatchScripts" in job["script"]


@pytest.mark.anyio
async def test_removed_script_and_oversized_values_reach_the_device_as_failures(library):
    _, agent = await _enrol(patch.repo.db)
    policy = await _policy(library, **{"pre_script_entry:param:ApiPassword": "x" * 40_000})
    await patch.queue(agent, [policy], {policy["id"]}, patch.utcnow() + patch.timedelta(minutes=15))
    await rmm_repo.db.execute("UPDATE rmm_scripts SET is_active = 0 WHERE id = %s", (library["Start"],))
    job, sent = await _collect(agent)
    assert "too long" in sent[0]["error"] and "no longer available" in sent[1]["error"]
    assert len(job["env"]["MYPORTAL_PATCH_SCRIPT_VALUES"]) < 1000


@pytest.mark.anyio
async def test_policy_without_scripts_is_unchanged_and_damaged_scripts_stop_patching(library):
    _, agent = await _enrol(patch.repo.db)
    data = await patch_routes.validated(payload(), 1, True, None)
    policy = await repo.get_policy(await repo.save(None, {**data, "updated_by_user_id": 9}))
    assert policy["scripts"] is None
    await patch.queue(agent, [policy], {policy["id"]}, patch.utcnow() + patch.timedelta(minutes=15))
    job, sent = await _collect(agent)
    assert sent == [] and job["script"] == patch.script_content() and job["timeout_seconds"] == 7200
    for damaged in ("not json", "{}", '{"pre": {"script_id": 1}}'):
        await repo.db.execute("UPDATE rmm_patch_policies SET scripts_json = %s WHERE id = %s", (damaged, policy["id"]))
        assert await patch.effective(await repo.list_policies(1), agent) == []


def test_time_limits_stay_within_what_an_agent_accepts():
    policies = [{"scripts": {"pre": {"timeout_seconds": 3600}, "post": {"timeout_seconds": 3600}}}] * 3
    assert patch.JOB_TIMEOUT_SECONDS + patch.script_allowance({}, policies) == rmm_scripts.MAX_TIMEOUT_SECONDS
    assert patch.script_allowance({"feature_upgrade": {"target": "26H2"}}, policies) == 0


@pytest.mark.anyio
async def test_saving_the_form_audits_without_values_and_renders_the_editor(library, monkeypatch):
    audit = AsyncMock()
    monkeypatch.setattr(patch_routes, "_context", AsyncMock(return_value=({"id": 9}, {}, 1, True)))
    monkeypatch.setattr(patch_routes.audit, "record", audit)
    confirmation = AsyncMock()
    monkeypatch.setattr(patch_routes, "require_confirmation", confirmation)
    form = payload(**_form(library))
    form = FormData([(k, v) for k, v in form.items() if k != "categories"] + [("categories", "Security Updates")])
    response = await patch_routes.create(SimpleNamespace(form=AsyncMock(return_value=form)))
    assert response.status_code == 303
    confirmation.assert_awaited_once()
    metadata = json.dumps(audit.await_args.kwargs["metadata"], default=str)
    assert "Backup" in metadata and "entries_encrypted" not in metadata
    policy, = await repo.list_policies(1)

    template = Environment(loader=FileSystemLoader(ROOT / "app/templates"), autoescape=True).get_template("rmm/patching.html")
    context = {"editing": patch_routes.form_values(policy), "errors": {}, "csrf_token": "t", "can_edit": True,
               "categories": sorted(patch.CATEGORIES), "display_name_matches": patch.DISPLAY_NAME_MATCHES,
               "policies": [{**policy, "scripts_summary": scripts.summary(policy["scripts"])}],
               "script_states": await scripts.form_state(policy["scripts"]), "script_choices": await scripts.choices(1),
               "script_variables": [], "script_failure_modes": scripts.FAILURE_MODES, "script_max_minutes": 60}
    html = "".join(template.blocks["content"](template.new_context(context)))
    assert 'name="pre_script_entry:param:Target"' in html and "{{asset.name}}" in html
    assert "Saved: leave blank to keep it" in html and "s3cret" not in html
    assert f'data-patch-script-fields="{library["Backup"]}"' in html
    assert "Before: Backup" in html and "After: Start" in html
