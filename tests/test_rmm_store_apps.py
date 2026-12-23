"""Microsoft Store apps: inventory, vulnerability update source, policies and the device script."""
import os
import shutil
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from jinja2 import Environment, FileSystemLoader

from app.core.database import Database
from app.repositories import rmm_findings, rmm_inventory as inventory_repo, vulnerabilities as vuln_repo
from app.services import (rmm_inventory as inventory, rmm_patching as patch, rmm_vulnerability_patching as drafts,
                          vulnerabilities as vulns)
from app.services.rmm_scripts import RunRequestError
from tests.test_rmm_inventory import _snapshot, inventory_db  # noqa: F401 - fixture
from tests.test_rmm_patching import payload
from tests.test_rmm_scripts import _enrol, anyio_backend, sqlite_db  # noqa: F401 - fixtures

ROOT = Path(__file__).resolve().parents[1]
POWERSHELL = shutil.which("powershell") or shutil.which("pwsh")
FAMILY = "Microsoft.PowerShell_8wekyb3d8bbwe"
STORE_APP = {"name": "PowerShell", "version": "7.4.1.0", "source": "store", "package_family": FAMILY}


def _software(*items):
    return [{"name": "Google Chrome", "version": "129.0"}, *items]


# --- inventory --------------------------------------------------------------

def test_normalise_keeps_store_and_desktop_installs_apart():
    _, _, software = inventory.normalise(_snapshot(software=[
        {**STORE_APP, "source": None}, STORE_APP, STORE_APP, {**STORE_APP, "name": "Bad", "package_family": "x; calc"}]))
    assert [(item["name"], item["source"], item["package_family"]) for item in software] == [
        ("PowerShell", None, None), ("PowerShell", "store", FAMILY), ("Bad", "store", None)]


@pytest.mark.anyio
async def test_store_apps_are_stored_listed_and_kept_out_of_chocolatey_and_findings(inventory_db, monkeypatch):
    _, agent = await _enrol(inventory_db)
    await inventory_db.execute("UPDATE rmm_agents SET os = 'windows', status = 'active' WHERE id = %s", (agent["id"],))
    await inventory.ingest(agent, _snapshot(errors=[], software=_software(STORE_APP)))
    apps = await inventory_repo.list_store_apps(agent["company_id"])
    assert [(app["name"], app["package_family"], app["devices"]) for app in apps] == [("PowerShell", FAMILY, 1)]
    assert await inventory_repo.list_store_apps(int(agent["company_id"]) + 1) == []
    assert len(await inventory_repo.list_store_apps(None)) == 1
    assert await inventory_repo.list_catalog_software_names() == ["Google Chrome"]
    monkeypatch.setattr(rmm_findings, "db", inventory_db)
    found = await rmm_findings.list_software([agent["id"]])
    assert [item["name"] for item in found[agent["id"]]] == ["Google Chrome"]

    # A failed Store read keeps the known Store apps; a successful one removes them.
    await inventory.ingest(agent, _snapshot(errors=["store_apps: Access denied"], software=_software()))
    assert len(await inventory_repo.list_store_apps(None)) == 1
    await inventory.ingest(agent, _snapshot(errors=[], software=_software()))
    assert await inventory_repo.list_store_apps(None) == []


@pytest.mark.anyio
async def test_findings_report_how_the_app_was_installed(inventory_db, monkeypatch):
    _, agent = await _enrol(inventory_db)
    sql = (ROOT / "migrations" / "580_vulnerability_management.sql").read_text()
    await inventory_db.conn.executescript(
        Database()._adapt_sql_for_sqlite(sql).replace("INSERT IGNORE", "INSERT OR IGNORE"))
    monkeypatch.setattr(vuln_repo, "db", inventory_db)
    await inventory_db.execute("INSERT INTO vuln_cves (cve_id, cvss_score, severity) VALUES ('CVE-2025-1', 9.8, 'critical')")
    await inventory_db.execute(
        "INSERT INTO vuln_findings (agent_id, company_id, cve_id, vendor, product, software_name, software_version, "
        "status, first_seen_at, last_seen_at) VALUES (%s, %s, 'CVE-2025-1', 'microsoft', 'powershell', 'PowerShell', "
        "'7.4.1.0', 'open', '2026-01-01', '2026-01-01')", (agent["id"], agent["company_id"]))

    async def sources(*software):
        await inventory.ingest(agent, _snapshot(errors=[], software=_software(*software)))
        finding, = await vuln_repo.list_findings(vendor="microsoft", product="powershell", statuses=())
        return vulns.update_sources({**finding, "os": "windows"}), finding["store_package"]

    assert await sources(STORE_APP) == ({"store"}, FAMILY)
    assert await sources({"name": "PowerShell", "version": "7.4.1"}) == ({"chocolatey"}, None)
    assert await sources(STORE_APP, {"name": "PowerShell", "version": "7.4.1"}) == ({"store", "chocolatey"}, FAMILY)
    assert await sources({**STORE_APP, "package_family": None}) == ({"store"}, "")
    assert await sources() == ({"chocolatey"}, None)


# --- vulnerability action ---------------------------------------------------

def _finding(agent_id=1, store=FAMILY, desktop=0, name="PowerShell", os_name="windows"):
    return {"agent_id": agent_id, "asset_id": agent_id, "vendor": "microsoft", "product": "powershell", "os": os_name,
            "software_name": name, "software_version": "7.4.1", "cve_id": "CVE-2025-1", "status": "open",
            "store_package": store, "desktop_installs": desktop}


@pytest.mark.parametrize("findings,store,chocolatey", [
    ([_finding()], True, False),
    ([_finding(store=None, desktop=1)], False, True),
    ([_finding(), _finding(2, None, 1, "PowerShell 7-x64")], True, True),
    ([_finding(os_name="linux", store=None)], False, False)])
def test_card_offers_the_matching_update_source(findings, store, chocolatey):
    import app.main as main_module

    group = vulns.group_by_software(findings, {})[0]
    module = main_module.templates.env.get_template("rmm/_vulnerability_macros.html").module
    html = str(module.software_card(group, vulns.SEVERITY_LABELS, can_edit=True, can_patch=True, csrf_token="t"))
    assert ("Create patch policy (Microsoft Store)" in html and "vuln_source=store" in html) is store
    assert ("Create patch policy (Chocolatey)" in html and "vuln_source=chocolatey" in html) is chocolatey


@pytest.mark.asyncio
async def test_drafts_use_only_the_chosen_source(monkeypatch):
    rows = [_finding(), _finding(2), _finding(3, "Microsoft.PowerShellPreview_8wekyb3d8bbwe"),
            _finding(4, None, 1, "PowerShell 7-x64")]
    monkeypatch.setattr(drafts.vuln_repo, "list_findings", AsyncMock(side_effect=lambda **_: list(rows)))
    monkeypatch.setattr(drafts.chocolatey_catalog, "match", AsyncMock(return_value=None))
    monkeypatch.setattr(drafts.rmm_automation, "default_timezone", lambda: "Australia/Brisbane")

    async def draft(source=None):
        return await drafts.draft_policy("microsoft", "powershell", company_id=1, super_admin=True, source=source)

    store = await draft("store")
    assert (store["kind"], store["package_id"], store["display_name"]) == ("store", FAMILY, "PowerShell")
    assert store["package_search"] == "" and store["deployment_window_minutes"] == 180
    values = patch.validate(store, 1, True)
    assert values["package_id"] == FAMILY and values["settings"] == {"display_name": "PowerShell", "deployment_window_minutes": 180}
    chocolatey = await draft("chocolatey")
    assert (chocolatey["kind"], chocolatey["display_name"]) == ("chocolatey", "PowerShell 7-x64")
    assert (await draft())["kind"] == "chocolatey"  # a mix
    del rows[3]
    assert (await draft())["kind"] == "store"
    assert await draft("chocolatey") is None


# --- policies ---------------------------------------------------------------

def _store_policy(**overrides):
    values = patch.validate(payload(kind="store", package_id=FAMILY, display_name="PowerShell"), 1, True)
    return {**values, "id": 4, "revision": 1, **overrides}


def test_store_policy_validation_and_plan():
    policy = _store_policy()
    assert patch.valid_saved(policy)
    assert not patch.valid_saved({**policy, "package_id": "powershell"})
    config = patch.plan([policy], {4})
    assert config["store_apps"] == [{"package_id": FAMILY, "display_name": "PowerShell"}] and config["apps"] == []
    assert "store_apps" not in patch.plan([policy], set())
    # The editor posts both application sections; only the Store one counts.
    posted = patch.validate(payload(kind="store", package_id="googlechrome", display_name="Chrome",
                                    store_package_id=FAMILY, store_display_name="PowerShell"), 1, True)
    assert posted["package_id"] == FAMILY and posted["settings"]["display_name"] == "PowerShell"
    for bad in ("", "powershell", "x_8wekyb3d8bbwe'; calc"):
        with pytest.raises(RunRequestError) as exc:
            patch.validate(payload(kind="store", store_package_id=bad), 1, True)
        assert "package_id" in exc.value.errors


def test_editor_fills_only_the_store_section():
    template = Environment(loader=FileSystemLoader(ROOT / "app/templates"), autoescape=True).get_template("rmm/patching.html")
    editing = payload(kind="store", package_id=FAMILY, display_name="PowerShell")
    html = "".join(template.blocks["content"](template.new_context({
        "editing": editing, "errors": {}, "display_name_matches": patch.DISPLAY_NAME_MATCHES, "categories": [],
        "can_edit": True, "csrf_token": "t", "policies": [{**_store_policy(), "can_edit": True}],
        "store_apps": [{"name": "PowerShell", "package_family": FAMILY, "devices": 2}]})))
    assert '<option value="store" selected>' in html
    assert f'name="store_package_id" value="{FAMILY}"' in html and 'name="package_id" value=""' in html
    assert 'label="PowerShell (2 devices)"' in html and 'data-label="Type">Microsoft Store' in html


# --- device script ----------------------------------------------------------

MOCKS = """
$script:polls = 0
function Get-AppxPackage([switch]$AllUsers) {
    $script:polls++
    $version = if ($env:TEST_UPDATES -and $script:polls -gt 2) { '7.4.6.0' } else { '7.4.1.0' }
    $installed = [pscustomobject]@{ InstallState = 'Installed' }; $staged = [pscustomobject]@{ InstallState = 'Staged' }
    [pscustomobject]@{ PackageFamilyName = 'Microsoft.PowerShell_8wekyb3d8bbwe'; Version = $version; PackageUserInformation = @($installed) }
    [pscustomobject]@{ PackageFamilyName = 'Microsoft.PowerShell_8wekyb3d8bbwe'; Version = '9.0.0.0'; PackageUserInformation = @($staged) }
}
function Get-CimInstance($Namespace, $ClassName) { if (-not $env:TEST_NO_STORE) { 'provider' } }
function Invoke-CimMethod($InputObject, $MethodName) { Write-Host "CALLED $MethodName"; [pscustomobject]@{ ReturnValue = 0 } }
"""


def _run_store_script(tmp_path, family=FAMILY, **env):
    script = tmp_path / "store.ps1"
    script.write_text("$ErrorActionPreference = 'Stop'\n" + MOCKS
                      + (ROOT / "app/services/rmm_builtin/store_apps.ps1").read_text()
                      + "\nUpdate-MyPortalStoreApps @([pscustomobject]@{ package_id = '" + family
                      + "'; display_name = 'PowerShell' }) (Get-Date).AddSeconds(3) 1\n", encoding="utf-8")
    return subprocess.run([POWERSHELL, "-NoProfile", "-NonInteractive", "-File", str(script)],
                          env={**os.environ, **env}, capture_output=True, text=True, timeout=60)


@pytest.mark.skipif(not POWERSHELL, reason="Requires PowerShell; the Store is mocked")
def test_device_script_waits_for_the_new_version(tmp_path):
    result = _run_store_script(tmp_path, TEST_UPDATES="1")
    assert result.returncode == 0, result.stderr
    assert "CALLED UpdateScanMethod" in result.stdout and "PowerShell updated from 7.4.1.0 to 7.4.6.0." in result.stdout


@pytest.mark.skipif(not POWERSHELL, reason="Requires PowerShell; the Store is mocked")
def test_device_script_reports_unchanged_missing_and_unsupported(tmp_path):
    unchanged = _run_store_script(tmp_path)
    assert unchanged.returncode == 0 and "PowerShell is still at 7.4.1.0" in unchanged.stdout
    missing = _run_store_script(tmp_path, family="Other.App_8wekyb3d8bbwe")
    assert "not installed from the Microsoft Store; skipped" in missing.stdout and "CALLED" not in missing.stdout
    unsupported = _run_store_script(tmp_path, TEST_NO_STORE="1")
    assert unsupported.returncode != 0 and "cannot update Microsoft Store apps" in unsupported.stderr + unsupported.stdout


@pytest.mark.skipif(not POWERSHELL, reason="Requires PowerShell")
def test_scripts_parse(tmp_path):
    (tmp_path / "patch.ps1").write_text(patch.script_content(), encoding="utf-8")
    for path in (tmp_path / "patch.ps1", ROOT / "rmm/internal/inventory/windows.ps1"):
        command = ("$e = $null; [void][Management.Automation.Language.Parser]::ParseFile('" + str(path)
                   + "', [ref]$null, [ref]$e); $e | ForEach-Object { $_.Message }; exit $e.Count")
        result = subprocess.run([POWERSHELL, "-NoProfile", "-Command", command], capture_output=True, text=True, timeout=60)
        assert result.returncode == 0, result.stdout


def test_patch_script_updates_store_apps_past_a_pending_restart():
    script = patch.script_content()
    assert script.index("function Update-MyPortalStoreApps") < script.index("Update-MyPortalStoreApps $storeApps $storeDeadline")
    assert "-or $storeApps.Count -gt 0)" in script


def test_migration_adds_the_package_family():
    sql = (ROOT / "migrations/676_rmm_software_package_family.sql").read_text()
    assert sql.startswith("-- phase: expand") and "ADD COLUMN IF NOT EXISTS package_family" in sql
