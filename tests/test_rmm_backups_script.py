"""The built-in backup check, run against stand-in backup products."""

from __future__ import annotations

import base64
import gzip
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "app/services/rmm_builtin/backups.ps1"
POWERSHELL = shutil.which("powershell") or shutil.which("pwsh")
needs_powershell = pytest.mark.skipif(not POWERSHELL, reason="PowerShell is not installed")

# Each test turns on the products it needs by naming their services.
STUBS = r"""
$script:services = @(%(services)s)
function Get-Service { param($ErrorAction) $script:services | ForEach-Object { [pscustomobject]@{ Name = $_ } } }
function Entry($Id, $Level, $Hours, $Message) {
    [pscustomobject]@{ Id = $Id; Level = $Level; Message = $Message; TimeCreated = ([datetime]'2026-12-30T10:00:00Z').ToUniversalTime().AddHours(-$Hours) }
}
%(extra)s
"""
SPX_PROVIDER = "function Get-ChildItem { param($Path, $ErrorAction) [pscustomobject]@{ PSChildName = 'ShadowProtectSPX' }; [pscustomobject]@{ PSChildName = 'StorageCraft ImageManager' } }\n"
VEEAM_MODULE = r"""
function Session($End, $Result, $Log) { [pscustomobject]@{ EndTime = [datetime]$End; Result = $Result; State = 'Stopped'; Log = $Log } }
function Get-VBRJob {
    [pscustomobject]@{ Id = 'a1'; Name = 'BJP-DC-01'; TypeToString = 'Hyper-V Backup'; IsScheduleEnabled = $true }
    [pscustomobject]@{ Id = 'a2'; Name = 'Running'; IsScheduleEnabled = $true }
    [pscustomobject]@{ Id = 'a3'; Name = 'Switched off'; IsScheduleEnabled = $false }
    [pscustomobject]@{ Id = 'a4'; Name = 'Broken'; IsScheduleEnabled = $true }
    [pscustomobject]@{ Id = 'a5'; Name = 'By hand'; IsScheduleEnabled = $true; Options = @{ JobOptions = @{ RunManually = $true } } }
}
function Get-VBRComputerBackupJob {
    [pscustomobject]@{ Id = 'a1'; Name = 'Listed twice' }
    [pscustomobject]@{ Id = 'b1'; Name = 'Laptops'; JobEnabled = $true }
}
function Get-VBRTapeJob { throw 'No tape server' }
function Get-VBRSession {
    param($Job, [switch]$Last)
    switch ($Job.Id) {
        'a1' { Session '2026-12-29T20:15:00Z' 'Warning' @([pscustomobject]@{ Status = 'Warning'; Title = 'Low space' }, [pscustomobject]@{ Status = 'Success'; Title = 'Fine' }) }
        'a2' {
            if (-not $Last) { Session '2026-12-27T20:00:00Z' 'Failed'; Session '2026-12-28T20:00:00Z' 'Success' }
            Session '1900-01-01T00:00:00' 'None'
        }
        'a4' { throw 'Cannot read sessions' }
        'b1' { Session '2026-12-29T21:00:00Z' 'Failed' @([pscustomobject]@{ Status = 'Failed'; Title = 'Host offline' }) }
    }
}
Export-ModuleMember -Function Get-VBR*
"""


def run(tmp_path, *, services=(), extra="", module=None):
    stubs = STUBS % {"services": ", ".join(f"'{name}'" for name in services), "extra": extra}
    if module is not None:
        folder = tmp_path / "Veeam.Backup.PowerShell"
        folder.mkdir()
        (folder / "Veeam.Backup.PowerShell.psm1").write_text(module)
        stubs += f"$env:PSModulePath = '{tmp_path}' + [IO.Path]::PathSeparator + $env:PSModulePath\n"
    path = tmp_path / "check.ps1"
    path.write_text(stubs + SCRIPT.read_text(encoding="utf-8"), encoding="utf-8")
    result = subprocess.run([POWERSHELL, "-NoProfile", "-NonInteractive", "-File", str(path)], capture_output=True, text=True,
                            timeout=120)
    [line] = re.findall(r"^##myportal-backups=(.+)$", result.stdout, re.M) or pytest.fail(result.stdout + result.stderr)
    return json.loads(gzip.decompress(base64.b64decode(line))), result


def by_name(payload):
    return {job["name"]: job for job in payload["jobs"]}


def test_script_reports_through_the_marker():
    from app.services import rmm_backups

    text = SCRIPT.read_text(encoding="utf-8")
    proxmox = SCRIPT.with_name("backups_proxmox.sh").read_text(encoding="utf-8")
    for key in rmm_backups.PRODUCTS:
        assert f"'{key}'" in (proxmox if key in ("proxmox", "pbs", "pbs_backup") else text), key
    assert rmm_backups.MARKER in text and rmm_backups.MARKER in proxmox
    assert text.isascii()  # Windows PowerShell reads a file without a byte order mark as ANSI


@needs_powershell
def test_nothing_installed_is_not_an_error(tmp_path):
    payload, result = run(tmp_path)
    assert payload == {"version": 1, "products": [], "jobs": [], "errors": []} and result.returncode == 0


@needs_powershell
def test_veeam_jobs(tmp_path):
    payload, _result = run(tmp_path, services=["VeeamBackupSvc"], module=VEEAM_MODULE)
    # A cmdlet that fails (no tape server) means the list may be short, so nothing is taken as deleted.
    assert payload["products"] == [{"key": "veeam", "lists_all": False, "problem": None}]
    jobs = by_name(payload)
    assert set(jobs) == {"BJP-DC-01", "Running", "Switched off", "Broken", "By hand", "Laptops"}
    assert jobs["BJP-DC-01"] == {
        "product": "veeam", "id": "a1", "name": "BJP-DC-01", "type": "Hyper-V Backup", "enabled": True, "running": False,
        "problem": None, "run": {"ended": "2026-12-29T20:15:00Z", "result": "warning", "detail": "Low space"}}
    assert jobs["Running"]["running"] and jobs["Running"]["run"]["ended"] == "2026-12-28T20:00:00Z"
    assert jobs["Running"]["run"]["result"] == "success"
    assert not jobs["Switched off"]["enabled"] and jobs["Switched off"]["run"] is None and not jobs["By hand"]["enabled"]
    assert jobs["Broken"]["problem"] == "Cannot read sessions" and jobs["Broken"]["run"] is None
    assert (jobs["Laptops"]["type"], jobs["Laptops"]["run"]["result"]) == ("Agent backup", "failed")


@needs_powershell
def test_veeam_without_its_module_doesnt_hide_other_products(tmp_path):
    payload, result = run(tmp_path, services=["VeeamBackupSvc", "ShadowProtectSPX"], extra=SPX_PROVIDER + r"""
        function Get-WinEvent { param($FilterHashtable, $MaxEvents, $ErrorAction) Entry 3 4 1 "Backup job 'System Image' finished." }""")
    veeam, shadowprotect = payload["products"]
    assert "not installed" in veeam["problem"] and not veeam["lists_all"] and shadowprotect["problem"] is None
    assert list(by_name(payload)) == ["System Image"] and "Backup check: veeam" in result.stdout


@needs_powershell
def test_shadowprotect_events(tmp_path):
    payload, _result = run(tmp_path, services=["ShadowProtectSPX"], extra=SPX_PROVIDER + r"""
        function Get-WinEvent {
            param($FilterHashtable, $MaxEvents, $ErrorAction)
            if (@($FilterHashtable.ProviderName) -join ',' -ne 'ShadowProtectSPX') { throw 'wrong provider' }
            Entry 5 2 30 "Backup job 'System Image' failed."
            Entry 3 4 2 "Backup job 'System Image' finished."
            Entry 1 4 1 "Service started for job 'Not a job'"
            Entry 3 3 3 "Job Name: Data Volume`r`nCompleted without VSS"
            Entry 4 3 4 '"Weekly" backup job was stopped by the user'
            Entry 1121 2 5 "Job: Old Style"
        }""")
    assert {name: (job["run"]["result"], job["run"]["ended"]) for name, job in by_name(payload).items()} == {
        "System Image": ("success", "2026-12-30T08:00:00Z"), "Data Volume": ("warning", "2026-12-30T07:00:00Z"),
        "Weekly": ("failed", "2026-12-30T06:00:00Z"), "Old Style": ("failed", "2026-12-30T05:00:00Z")}
    assert by_name(payload)["Weekly"]["run"]["detail"].startswith("Backup cancelled.")
    assert payload["products"] == [{"key": "shadowprotect", "lists_all": False, "problem": None}]


@needs_powershell
def test_shadowprotect_event_without_a_job_name(tmp_path):
    payload, _result = run(tmp_path, services=["ShadowProtectSPX"], extra=SPX_PROVIDER + r"""
        function Get-WinEvent { param($FilterHashtable, $MaxEvents, $ErrorAction) Entry 3 4 1 'All volumes were saved' }""")
    assert list(by_name(payload)) == ["ShadowProtect backup"]
    assert payload["products"][0]["problem"].endswith("Event text: All volumes were saved")


@needs_powershell
def test_shadowprotect_under_another_service_name(tmp_path):
    services = "function Get-Service { param($ErrorAction) [pscustomobject]@{ Name = 'sbx'; DisplayName = 'Arcserve ShadowProtect SPX' } }\n"
    payload, _result = run(tmp_path, extra=services + SPX_PROVIDER + r"""
        function Get-WinEvent { param($FilterHashtable, $MaxEvents, $ErrorAction)
            $entry = Entry 3 4 1 ''
            $entry | Add-Member Properties @([pscustomobject]@{ Value = "Job 'System Image'" }, [pscustomobject]@{ Value = 'done' }) -PassThru }""")
    assert by_name(payload)["System Image"]["run"]["detail"] == "Job 'System Image' done"
    other = tmp_path / "other"
    other.mkdir()
    payload, _result = run(other, extra=services + "function Get-ChildItem { param($Path, $ErrorAction) }")
    assert "no event source" in payload["products"][0]["problem"]


@needs_powershell
def test_no_matching_events_is_not_a_problem(tmp_path):
    payload, _result = run(tmp_path, services=["ShadowProtectSPX"], extra=SPX_PROVIDER + r"""
        function Get-WinEvent { [CmdletBinding()] param($FilterHashtable, $MaxEvents)
            Write-Error -Message 'none' -ErrorId 'NoMatchingEventsFound' -ErrorAction Stop }""")
    assert payload["jobs"] == [] and payload["errors"] == []


@needs_powershell
def test_veeam_agent_events(tmp_path):
    payload, _result = run(tmp_path, services=["VeeamEndpointBackupSvc"], extra=r"""
        function Get-WinEvent {
            param($FilterHashtable, $MaxEvents, $ListLog, $ErrorAction)
            if ($ListLog) { return $true }
            Entry 190 4 1 "Veeam Agent 'Backup Job PC1' finished with Success.`r`nJob details: "
            Entry 190 2 30 "Veeam Agent 'Backup Job PC1' finished with Failed.`r`nJob details: old"
            Entry 190 2 3 "Veeam Agent 'To USB' finished with Failed.`r`nJob details: Disk is missing"
        }""")
    jobs = by_name(payload)
    assert (jobs["Backup Job PC1"]["run"]["result"], jobs["To USB"]["run"]) == (
        "success", {"ended": "2026-12-30T07:00:00Z", "result": "failed", "detail": "Disk is missing"})


@needs_powershell
@pytest.mark.parametrize("code,result,detail", [(0, "success", "Done"), (-2139553742, "failed", "Done (0x80790032)")])
def test_windows_server_backup(tmp_path, code, result, detail):
    payload, _result = run(tmp_path, extra=r"""
        function Get-WBPolicy { param($ErrorAction) [pscustomobject]@{ Schedule = 1 } }
        function Get-WBJob { param($Previous, $ErrorAction) [pscustomobject]@{ EndTime = [datetime]'2026-12-29T13:30:00Z' } }
        function Get-WBSummary { [pscustomobject]@{ LastBackupTime = [datetime]'2026-12-29T13:00:00Z'; LastBackupResultHR = %d
            DetailedMessage = 'Done'; CurrentOperationStatus = 'NoOperationInProgress' } }""" % code)
    [job] = payload["jobs"]
    assert job["enabled"] and not job["running"]
    assert job["run"] == {"ended": "2026-12-29T13:30:00Z", "result": result, "detail": detail}


@needs_powershell
def test_windows_server_backup_never_set_up(tmp_path):
    payload, _result = run(tmp_path, extra=r"""
        function Get-WBPolicy { param($ErrorAction) }
        function Get-WBSummary { [pscustomobject]@{ LastBackupTime = [datetime]::MinValue; LastBackupResultHR = 0 } }""")
    assert payload["jobs"] == [] and payload["products"][0]["lists_all"]
