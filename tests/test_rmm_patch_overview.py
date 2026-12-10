"""Patch management overview: Windows Update status across devices, bulk scans and bulk installs."""
from __future__ import annotations

import json

import pytest

from app.repositories import rmm as rmm_repo
from app.repositories import rmm_windows_updates as repo
from app.services import rmm_patch_overview as overview
from app.services import rmm_scripts
from app.services.rmm_scripts import RunRequestError
from tests.test_rmm_scripts import _enrol, _environment, anyio_backend, sqlite_db  # noqa: F401 - fixtures
from tests.test_rmm_windows_updates import CU, EDGE, _finish_scan, _form_request, _output, _status

OTHER_CU = "4f5a6b7c-8d9e-4fa0-b1c2-d3e4f5a6b7c8"


async def _enrol_other_company(uid="agent-uid-0002"):
    result = await rmm_scripts.enrol_agent(
        tray_device={"id": 6, "company_id": 2, "asset_id": 20},
        payload={"agent_uid": uid, "hostname": "OTHER", "os": "windows", "shells": ["powershell"]},
        client_ip=None,
    )
    return await rmm_scripts.authenticate_agent(result["auth_token"])


async def _fleet(sqlite_db):
    """PC-01 (company 1) missing the cumulative update and Edge; OTHER-PC (company 2)
    missing another revision of the same KB; PC-02 (company 1) never scanned."""

    _, first = await _enrol(sqlite_db)
    _, second = await _enrol(sqlite_db, tray_id=7, asset_id=11, uid="agent-uid-0003")
    other = await _enrol_other_company()
    await _finish_scan(first, _status())
    await _finish_scan(other, _status(missing=[
        {"update_id": OTHER_CU, "title": "2026-10 Cumulative Update for x86 (KB5031356)", "kb": "KB5031356",
         "classification": "Security Updates", "severity": "Critical", "released": "2026-10-08"},
    ]))
    return first, second, other


@pytest.mark.anyio
async def test_overview_groups_updates_by_kb_and_explains_eligibility(sqlite_db):
    first, second, other = await _fleet(sqlite_db)

    company = await overview.overview(1)
    devices = {device["agent_id"]: device for device in company["devices"]}
    assert set(devices) == {first["id"], second["id"]}
    assert devices[first["id"]]["state"] == "important" and devices[first["id"]]["missing"] == 2
    assert devices[first["id"]]["important"] == 1 and devices[first["id"]]["name"] == "PC-01"
    assert devices[second["id"]]["state"] == "never" and devices[second["id"]]["missing"] == 0
    updates = {update["key"]: update for update in company["updates"]}
    assert set(updates) == {"KB5031356", f"id:{EDGE}"}
    assert updates["KB5031356"]["important"] and updates["KB5031356"]["eligible_count"] == 1
    edge = updates[f"id:{EDGE}"]
    assert edge["interactive"] and edge["eligible_count"] == 0 and edge["devices"][0]["reason"] == "interactive"
    assert company["counts"]["devices"] == 2 and company["counts"]["never"] == 1 and company["counts"]["important"] == 1

    everywhere = await overview.overview(None)
    assert {device["company_name"] for device in everywhere["devices"]} == {"Contoso", "Other"}
    cumulative = next(update for update in everywhere["updates"] if update["key"] == "KB5031356")
    assert cumulative["device_count"] == 2 and cumulative["title"] in {
        "2026-10 Cumulative Update (KB5031356)", "2026-10 Cumulative Update for x86 (KB5031356)"}

    # A block for company 1 makes its device ineligible; the other company is unaffected.
    await repo.create_block(company_id=1, asset_id=None, kb="KB5031356", update_id=None, title="KB5031356",
                            reason=None, user_id=None)
    everywhere = await overview.overview(None)
    cumulative = next(update for update in everywhere["updates"] if update["key"] == "KB5031356")
    reasons = {device["agent_id"]: device["reason"] for device in cumulative["devices"]}
    assert reasons == {first["id"]: "blocked", other["id"]: None} and cumulative["blocked_count"] == 1
    devices = {device["agent_id"]: device for device in (await overview.overview(1))["devices"]}
    assert devices[first["id"]]["state"] == "missing" and devices[first["id"]]["blocked"] == 1


@pytest.mark.anyio
async def test_queue_scans_counts_waiting_scans_and_problems(sqlite_db):
    _, first = await _enrol(sqlite_db)
    _, linux = await _enrol(sqlite_db, tray_id=8, asset_id=11, uid="agent-uid-0004", os_name="linux")
    result = await overview.queue_scans([first, linux], user_id=9)
    assert result["queued"] == 1 and len(result["problems"]) == 1 and result["already"] == 0
    again = await overview.queue_scans([first], user_id=9)
    assert again["queued"] == 0 and again["already"] == 1
    status = await overview.overview(1)
    assert status["counts"]["scan_pending"] == 1


@pytest.mark.anyio
async def test_queue_installs_installs_each_devices_matching_revision(sqlite_db):
    first, second, other = await _fleet(sqlite_db)
    agents = [first, second, other]

    with pytest.raises(RunRequestError):
        await overview.queue_installs(agents, ["KB5031356"], reboot_mode="sometimes", reboot_delay_minutes=15,
                                      user_id=9)
    result = await overview.queue_installs(agents, ["KB5031356", f"id:{EDGE}"], reboot_mode="never",
                                           reboot_delay_minutes=15, user_id=9)
    assert result["queued"] == 2 and result["not_needed"] == 1 and not result["problems"]
    plans = {}
    for agent in (first, other):
        [job] = await rmm_scripts.claim_jobs(agent)
        plans[agent["id"]] = json.loads(job["env"]["MYPORTAL_PATCH_PLAN"])["manual_windows"]["update_ids"]
    # Edge needs someone at the device, so only the cumulative update is installed.
    assert plans == {first["id"]: [CU], other["id"]: [OTHER_CU]}

    # A patch job is already waiting: the device is reported, not queued twice.
    await overview.queue_installs([first], ["KB5031356"], reboot_mode="never", reboot_delay_minutes=15, user_id=9)
    retry = await overview.queue_installs([first], ["KB5031356"], reboot_mode="never", reboot_delay_minutes=15,
                                          user_id=9)
    assert retry["queued"] == 0 and len(retry["problems"]) == 1

    await repo.create_block(company_id=2, asset_id=None, kb="KB5031356", update_id=None, title="KB5031356",
                            reason=None, user_id=None)
    blocked = await overview.queue_installs([other], ["KB5031356"], reboot_mode="never", reboot_delay_minutes=15,
                                            user_id=9)
    assert blocked["queued"] == 0 and len(blocked["skipped"]) == 1


def test_update_keys_and_choose_agents_validate_input():
    assert overview.update_keys(["kb5031356", " KB5031356 ", f"ID:{EDGE.upper()}", "nonsense"]) == [
        "KB5031356", f"id:{EDGE}"]
    for bad in ([], ["nonsense"], [f"KB{n}" for n in range(1000000, 1000000 + overview.MAX_UPDATE_KEYS + 1)]):
        with pytest.raises(RunRequestError):
            overview.update_keys(bad)
    agents = [{"id": 1}, {"id": 2}]
    assert overview.choose_agents(agents, [], every=True) == agents
    assert overview.choose_agents(agents, ["2", "3", "x"], every=False) == [{"id": 2}]
    with pytest.raises(RunRequestError):
        overview.choose_agents(agents, [], every=False)


@pytest.mark.anyio
async def test_routes_scope_bulk_actions_and_audit(sqlite_db, monkeypatch):
    from app.features.rmm import patch_routes as routes

    first, second, other = await _fleet(sqlite_db)
    audits = []
    user = {"id": 9}

    async def context(request, **kwargs):
        return user, {"id": 1, "name": "Contoso"}, 1, True

    async def audit(**kwargs):
        audits.append(kwargs)

    monkeypatch.setattr(routes, "_context", context)
    monkeypatch.setattr(routes.audit, "record", audit)

    # Every company needs a super admin; others get their own company.
    response = await routes.bulk_scan(_form_request("/scan", [("view", "all"), ("every", "1")]))
    assert response.headers["location"] == "/rmm/patching#patch-overview"
    assert audits[-1]["action"] == "rmm.windows_updates.bulk_scan" and audits[-1]["metadata"]["devices"] == 2
    assert not await rmm_repo.next_jobs_for_agent(other["id"])

    user["is_super_admin"] = True
    response = await routes.bulk_scan(_form_request("/scan", [("view", "all"), ("agent_ids", str(other["id"]))]))
    assert response.headers["location"] == "/rmm/patching?view=all#patch-overview"
    assert len(await rmm_repo.next_jobs_for_agent(other["id"])) == 1
    [job] = await rmm_scripts.claim_jobs(other)
    await rmm_scripts.record_result(other, job["id"], {"exit_code": 0, "stdout": _output(_status(missing=[
        {"update_id": OTHER_CU, "title": "2026-10 Cumulative Update for x86 (KB5031356)", "kb": "KB5031356"}]))})

    count = len(audits)
    response = await routes.bulk_install(_form_request("/install", [("view", "all"), ("update_keys", "nonsense")]))
    assert response.headers["location"] == "/rmm/patching?view=all#missing-updates" and len(audits) == count
    response = await routes.bulk_install(_form_request("/install", [
        ("view", "all"), ("update_keys", "KB5031356"), ("every_eligible", "1"), ("reboot_mode", "no_users"),
        ("reboot_delay_minutes", "10")]))
    assert response.headers["location"] == "/rmm/patching?view=all#missing-updates"
    assert audits[-1]["action"] == "rmm.windows_updates.bulk_install"
    assert audits[-1]["metadata"]["updates"] == ["KB5031356"] and len(audits[-1]["metadata"]["run_ids"]) == 2

    api = await routes.overview_api(_form_request("/api", []), view="all")
    assert api["view"] == "all" and api["counts"]["patch_pending"] == 2
    user.pop("is_super_admin")
    api = await routes.overview_api(_form_request("/api", []), view="all")
    assert api["view"] == "company" and {d["company_name"] for d in api["devices"]} == {"Contoso"}
    result = await routes.bulk_install_api(_form_request("/api", []), routes.BulkInstallRequest(
        update_keys=["KB5031356"], agent_ids=[other["id"]]))
    assert result.status_code == 400  # another company's device is not in view


def _render(**context):
    env = _environment()
    env.globals["static_url"] = lambda path: path
    template = env.get_template("rmm/patching.html")
    values = {"blocks": [], "policies": [], "can_edit": True, "is_super_admin": False, "csrf_token": "t",
              "editing": None, "errors": {}, "company": {"id": 1, "name": "Contoso"}, "view": "company",
              "reboot_modes": {"never": "Don't restart"}, "default_reboot_delay": 15, "max_update_keys": 100}
    values.update(context)
    return "".join(template.blocks["content"](template.new_context(values)))


@pytest.mark.anyio
async def test_patching_page_shows_devices_updates_and_install_dialog(sqlite_db):
    await _fleet(sqlite_db)
    html = _render(fleet=await overview.overview(1))
    assert 'id="patch-overview"' in html and 'id="missing-updates"' in html
    assert 'action="/rmm/patching/scan"' in html and 'action="/rmm/patching/install"' in html
    assert 'href="/assets/10#windows-updates"' in html and "Not scanned yet" in html
    assert 'value="KB5031356"' in html and 'role="dialog"' in html and "<dialog" not in html
    assert "data-patch-updates-data" in html and "Every company</a>" not in html
    assert "&lt;b&gt;Edge&lt;/b&gt;" in html and "<b>Edge</b>" not in html.split("data-patch-updates-data")[0]

    html = _render(fleet=await overview.overview(None), view="all", is_super_admin=True)
    assert "Every company</a>" in html and "Other" in html and 'name="view" value="all"' in html

    html = _render(fleet={"devices": [], "updates": [], "counts": {}}, can_edit=False)
    assert "No Windows devices in this company" in html and "No scans yet" in html
    assert 'action="/rmm/patching/scan"' not in html
