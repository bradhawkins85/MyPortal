"""RMM software deployment beyond Chocolatey: winget, apt, dnf and Homebrew."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.core.database import Database, db
from app.features.rmm import PACK
from app.repositories import rmm as rmm_repo
from app.repositories import rmm_software as repo
from app.security.encryption import decrypt_secret
from app.services import rmm_scripts
from app.services import rmm_software as software
from tests.test_rmm_scripts import _enrol, anyio_backend, sqlite_db  # noqa: F401 - fixtures

ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "migrations" / "592_rmm_software_catalog.sql"
FIREFOX = {"id": 1, "company_id": 1, "name": "Firefox", "winget_id": "Mozilla.Firefox", "apt_package": "firefox",
           "dnf_package": None, "brew_package": "firefox", "brew_cask": True}


def test_pack_registers_routes():
    paths = {route.path for router in PACK.routers for route in router.routes}
    assert {"/rmm/software", "/rmm/software/{package_id:int}", "/rmm/software/{package_id:int}/delete",
            "/rmm/software/{package_id:int}/deploy", "/api/rmm/software-packages",
            "/api/rmm/software-packages/{package_id}", "/api/rmm/software-packages/{package_id}/deploy",
            "/api/rmm/software-deployments"} <= paths


def test_package_form_is_validated():
    values = software.parse_package({"name": " Firefox ", "winget_id": "Mozilla.Firefox", "brew_package": "firefox",
                                     "brew_cask": "1"}, company_id=1, is_super_admin=False)
    assert values == {"company_id": 1, "name": "Firefox", "description": None, "brew_cask": True,
                      "winget_id": "Mozilla.Firefox", "apt_package": None, "dnf_package": None,
                      "brew_package": "firefox"}
    shared = software.parse_package({"name": "7-Zip", "winget_id": "7zip.7zip", "scope": "all"},
                                    company_id=1, is_super_admin=True)
    assert shared["company_id"] is None
    cases = [
        ({"name": "", "winget_id": "x"}, "name"),
        ({"name": "App"}, "winget_id"),
        ({"name": "App", "winget_id": "bad id; calc"}, "winget_id"),
        ({"name": "App", "apt_package": "-o APT::x"}, "apt_package"),
        ({"name": "App", "brew_package": "$(id)"}, "brew_package"),
        ({"name": "App", "winget_id": "x", "scope": "all"}, "scope"),
    ]
    for form, field in cases:
        with pytest.raises(software.PackageError) as excinfo:
            software.parse_package(form, company_id=1, is_super_admin=False)
        assert field in excinfo.value.errors, form


def test_plan_picks_the_platform_package():
    windows = software.plan(FIREFOX, {"id": 1, "os": "windows", "status": "active"}, "install")
    assert windows["manager"] == "winget" and windows["script"]["language"] == "powershell"
    assert windows["env"] == {"MYPORTAL_SOFTWARE_ACTION": "install", "MYPORTAL_SOFTWARE_WINGET": "Mozilla.Firefox"}
    mac = software.plan(FIREFOX, {"id": 2, "os": "darwin", "status": "active"}, "upgrade")
    assert mac["manager"] == "brew" and mac["env"]["MYPORTAL_SOFTWARE_BREW_CASK"] == "1"
    linux = software.plan(FIREFOX, {"id": 3, "os": "linux", "status": "active"}, "uninstall")
    assert linux["script"]["language"] == "bash" and linux["env"]["MYPORTAL_SOFTWARE_APT"] == "firefox"
    assert linux["script"]["name"] == "Uninstall Firefox (Linux)"
    assert software.plan({**FIREFOX, "winget_id": None}, {"os": "windows"}, "install") == {
        "skipped": "No winget ID for Windows."}
    assert "not active" in software.plan(FIREFOX, {"os": "windows", "status": "retired"}, "install")["skipped"]
    assert software.platforms(FIREFOX) == [
        {"manager": "winget", "label": "Windows (winget)", "value": "Mozilla.Firefox"},
        {"manager": "apt", "label": "Linux (apt)", "value": "firefox"},
        {"manager": "brew", "label": "macOS (Homebrew)", "value": "firefox (cask)"},
    ]


def test_status_and_summary():
    assert software.target_status({"skipped_reason": "No winget ID"}) == ("neutral", "Skipped")
    assert software.target_status({"run_status": "queued"}) == ("info", "Waiting")
    assert software.target_status({"run_status": "completed", "exit_code": 0}) == ("success", "Done")
    assert software.target_status({"run_status": "completed", "exit_code": 3}) == ("danger", "Failed (exit 3)")
    summary = software.summarise({"id": 1, "action": "upgrade"}, [{"run_status": "running"}, {"skipped_reason": "x"}])
    assert summary["action_label"] == "Upgrade" and summary["counts"]["info"] == 1 and summary["total"] == 2


def test_scope_rules():
    assert software.can_edit({"company_id": None}, company_id=1, is_super_admin=True)
    assert not software.can_edit({"company_id": None}, company_id=1, is_super_admin=False)
    assert not software.can_edit({"company_id": 2}, company_id=1, is_super_admin=True)
    assert software.reachable({"company_id": None}, 1) and not software.reachable({"company_id": 2}, 1)


@pytest.fixture
async def software_db(sqlite_db, monkeypatch):
    sql = Database()._adapt_sql_for_sqlite(MIGRATION.read_text())
    await sqlite_db.conn.executescript(sql)
    monkeypatch.setattr(repo, "db", sqlite_db)
    yield sqlite_db


@pytest.mark.anyio
async def test_deploy_queues_a_run_per_device_and_records_skips(software_db, monkeypatch):
    _result, agent = await _enrol(software_db)
    notified = []
    monkeypatch.setattr(rmm_scripts, "notify_agent", notified.append)
    package_id = await repo.create_package(
        software.parse_package({"name": "Firefox", "apt_package": "firefox"}, company_id=1, is_super_admin=False),
        user_id=9)
    package = await repo.get_package(package_id)
    linux = {**agent, "os": "linux", "status": "active", "asset_name": "PC-01"}
    windows = {**agent, "id": agent["id"], "os": "windows", "status": "active", "asset_name": "PC-02", "asset_id": 11}
    result = await software.deploy(package, [linux, windows], action="install", company_id=1, user_id=9)
    assert result["queued"] == 1 and result["skipped"] == 1
    assert notified == [agent["id"]]
    runs = await rmm_repo.list_runs(company_id=1)
    assert len(runs) == 1 and runs[0]["run_source"] == "software"
    run = await rmm_repo.get_run(runs[0]["id"])
    payload = json.loads(decrypt_secret((await software_db.fetch_one(
        "SELECT payload_encrypted FROM rmm_script_runs WHERE id = %s", (run["id"],)))["payload_encrypted"]))
    assert payload["env"]["MYPORTAL_SOFTWARE_APT"] == "firefox"
    deployments = await repo.list_deployments(1)
    targets = (await repo.list_targets([deployments[0]["id"]]))[deployments[0]["id"]]
    assert [(t["device_name"], t["skipped_reason"]) for t in targets] == [
        ("PC-01", None), ("PC-02", "No winget ID for Windows.")]
    assert targets[0]["run_status"] == "queued"
    with pytest.raises(software.PackageError):
        await software.deploy(package, [], action="install", company_id=1, user_id=9)
    with pytest.raises(software.PackageError):
        await software.deploy(package, [linux], action="format", company_id=1, user_id=9)


def test_migration_and_template():
    sql = MIGRATION.read_text()
    assert sql.startswith("-- phase: expand")
    assert sql.count("CREATE TABLE IF NOT EXISTS") == 3 and sql.count("CREATE INDEX IF NOT EXISTS") == 3
    import app.main as main_module

    main_module.templates.env.get_template("rmm/software.html")
    source = (ROOT / "app/templates/rmm/software.html").read_text(encoding="utf-8")
    assert source.count('{% include "partials/csrf.html" %}') == 3
    assert "<dialog" not in source and "onclick=" not in source
    assert 'href="/rmm/software"' in (ROOT / "app/templates/base.html").read_text(encoding="utf-8")


def test_builtin_scripts_validate_their_inputs():
    shell = (ROOT / "app/services/rmm_builtin/software.sh").read_text()
    power = (ROOT / "app/services/rmm_builtin/software.ps1").read_text()
    assert "eval" not in shell and "Invoke-Expression" not in power
    assert 'apt-get install -y -q -- "$apt_package"' in shell
    assert "-notmatch '^[A-Za-z0-9][A-Za-z0-9.+_-]{0,127}$'" in power
    if shutil.which("bash"):
        subprocess.run(["bash", "-n", str(ROOT / "app/services/rmm_builtin/software.sh")], check=True)
        result = subprocess.run(["bash", str(ROOT / "app/services/rmm_builtin/software.sh")],
                                env={"PATH": "/usr/bin:/bin", "MYPORTAL_SOFTWARE_ACTION": "install",
                                     "MYPORTAL_SOFTWARE_APT": "x;id", "MYPORTAL_SOFTWARE_DNF": "x;id"},
                                capture_output=True, text=True)
        assert result.returncode in (2, 3)


@pytest.mark.asyncio
async def test_repository_queries_bind_every_value(monkeypatch):
    calls = []

    def record(sql, params=None):
        calls.append((sql, params or ()))

    monkeypatch.setattr(db, "fetch_all", AsyncMock(side_effect=lambda sql, params=None: record(sql, params) or []))
    monkeypatch.setattr(db, "fetch_one", AsyncMock(side_effect=lambda sql, params=None: record(sql, params)))
    monkeypatch.setattr(db, "execute", AsyncMock(side_effect=lambda sql, params=None: record(sql, params)))
    monkeypatch.setattr(db, "execute_returning_lastrowid",
                        AsyncMock(side_effect=lambda sql, params=None: record(sql, params) or 1))
    values = software.parse_package({"name": "App", "winget_id": "A.B"}, company_id=1, is_super_admin=False)
    await repo.list_packages(1)
    await repo.get_package(1)
    await repo.create_package(values, user_id=1)
    await repo.update_package(1, values)
    await repo.delete_package(1)
    await repo.create_deployment(package=FIREFOX, company_id=1, action="install", user_id=1)
    await repo.add_target(1, agent_id=1, asset_id=1, device_name="PC", manager="winget", run_id=1, skipped_reason=None)
    await repo.list_deployments(1)
    await repo.list_targets([3, 1, 3])
    for sql, params in calls:
        assert sql.count("%s") == len(params), sql


def test_page_renders_catalog_history_and_dialogs():
    from datetime import datetime

    from tests.test_rmm_scripts import _environment

    env = _environment()
    env.globals["static_url"] = lambda path: path
    package = {**FIREFOX, "name": "<b>Firefox</b>", "description": "Browser", "platforms": software.platforms(FIREFOX),
               "can_edit": True}
    shared = {**FIREFOX, "id": 2, "company_id": None, "name": "7-Zip", "platforms": [], "can_edit": False}
    deployment = software.summarise(
        {"id": 5, "package_name": "Firefox", "action": "install", "created_at": datetime(2026, 11, 30, 9),
         "requested_by_email": "tech@example.com"},
        [{"device_name": "PC-01", "asset_id": 10, "manager": "winget", "run_status": "completed", "exit_code": 0},
         {"device_name": "MAC-01", "asset_id": None, "manager": None, "skipped_reason": "No Homebrew package for macOS."}])
    devices = [{"agent_id": 1, "asset_id": 10, "name": "PC-01", "platform": "windows", "platform_label": "Windows"},
               {"agent_id": 2, "asset_id": None, "name": "MAC-01", "platform": "darwin", "platform_label": "macOS"}]
    html = env.get_template("rmm/software.html").render(
        company={"name": "Contoso"}, packages=[package, shared], deployments=[deployment], devices=devices,
        editing={"id": 1, "name": "Firefox", "scope": "company", "winget_id": "bad id"}, deploying=None,
        errors={"winget_id": "Use the exact winget ID, such as Mozilla.Firefox."}, can_edit=True,
        is_super_admin=True, actions=software.ACTIONS, managers=software.MANAGERS, csrf_token="t")
    assert "&lt;b&gt;Firefox&lt;/b&gt;" in html and "<b>Firefox</b>" not in html
    assert "Every company" in html and "Mozilla.Firefox" in html
    assert "1 done" in html and "1 skipped or cancelled" in html and "No Homebrew package for macOS." in html
    assert 'action="/rmm/software/1"' in html and "Use the exact winget ID" in html
    assert 'aria-invalid="true"' in html and "data-sw-open-on-load" in html
    assert 'name="asset_ids" value="10"' in html and "disabled" in html
    empty = env.get_template("rmm/software.html").render(
        company=None, packages=[], deployments=[], devices=[], editing=None, deploying=None, errors={},
        can_edit=False, is_super_admin=False, actions=software.ACTIONS, managers=software.MANAGERS)
    assert "No applications yet" in empty and "Nothing deployed yet" in empty and "sw-modal" not in empty
