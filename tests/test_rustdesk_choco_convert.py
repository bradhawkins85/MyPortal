"""Exercise rustdesk_choco_convert.ps1 with mocked Windows, Chocolatey and RustDesk.

Runs on PowerShell 7 or Windows PowerShell; skipped when neither is available.
Files are real (under tmp_path); the registry, services, processes and Chocolatey
are mocked.
"""
import json
import os
import shutil
import subprocess

import pytest

from app.services import rmm_remote_control

SHELL = shutil.which("pwsh") or shutil.which("powershell")
pytestmark = pytest.mark.skipif(SHELL is None, reason="PowerShell is required")

MOCKS = r'''
$global:testevents = [Collections.Generic.List[string]]::new()
$scenario = $env:TEST_SCENARIO
$global:testmanaged = $scenario -eq 'managed'
$global:testserviceInstalled = $scenario -in @('managed', 'exe', 'choco-failure', 'msi', 'reboot', 'reboot-after')
$global:testserviceStatus = 'Running'
$env:ProgramFiles = $env:TEST_PROGRAMFILES
$env:ProgramW6432 = $env:TEST_PROGRAMFILES
${env:ProgramFiles(x86)} = ''
$env:ProgramData = $env:TEST_PROGRAMDATA
$env:windir = $env:TEST_WINDIR
$installDir = Join-Path $env:ProgramFiles 'RustDesk'
$exePath = Join-Path $installDir 'rustdesk.exe'
if ($scenario -in @('managed', 'exe', 'choco-failure', 'msi', 'reboot', 'reboot-after')) {
    New-Item -ItemType Directory -Path $installDir -Force | Out-Null
    Set-Content -LiteralPath $exePath -Value 'old client'
}
function Get-CimInstance { param($ClassName, $Filter, $ErrorAction) }
function Get-Command {
    param($Name, $ErrorAction)
    if ($Name -eq 'choco.exe') { return [pscustomobject]@{ Source = 'choco-mock' } }
}
function choco-mock {
    $global:LASTEXITCODE = 0
    if ($args[0] -eq 'list') { if ($global:testmanaged) { 'rustdesk.install|1.5.4' } }
}
function Test-Path {
    param($Path, $LiteralPath, $PathType)
    $target = if ($LiteralPath) { $LiteralPath } else { $Path }
    if ("$target" -like '*RebootPending') { return $scenario -eq 'reboot' }
    if ("$target" -like 'HKLM:*') { return $false }
    if ($LiteralPath) { return Microsoft.PowerShell.Management\Test-Path -LiteralPath $LiteralPath }
    return Microsoft.PowerShell.Management\Test-Path -Path $Path
}
function Get-ItemProperty {
    param($Path, $Name, $ErrorAction)
    if ("$Path" -notlike '*Uninstall*' -or $scenario -in @('absent', 'managed')) { return $null }
    if ($scenario -eq 'msi') {
        return [pscustomobject]@{ DisplayName = 'RustDesk'; UninstallString = 'MsiExec.exe /X{ABC}'; WindowsInstaller = 1 }
    }
    return [pscustomobject]@{ DisplayName = 'RustDesk'; UninstallString = "`"$exePath`" --uninstall"; WindowsInstaller = $null }
}
function Get-Process { param($Name, $ErrorAction) }
function Stop-Process { param($Id, [switch]$Force, $ErrorAction) $global:testevents.Add('kill') }
function Start-Sleep { param($Seconds) if ($global:testserviceStatus -eq 'StartPending') { $global:testserviceStatus = 'Running' } }
function Start-Process {
    param($FilePath, $ArgumentList, [switch]$PassThru, $WindowStyle, $RedirectStandardOutput, $RedirectStandardError)
    $action = $ArgumentList[0].Trim('"')
    $code = 0
    if ($FilePath -eq 'choco-mock') {
        $skip = @($ArgumentList | Where-Object { $_ -like '*skip-automation-scripts*' }).Count -gt 0
        $global:testevents.Add($(if ($skip) { 'choco-register' } else { 'choco-install' }))
        if ($scenario -eq 'choco-failure') { $code = 1603 }
        else {
            $global:testmanaged = $true
            if (-not $skip) {
                New-Item -ItemType Directory -Path $installDir -Force | Out-Null
                Set-Content -LiteralPath $exePath -Value 'chocolatey client'
                $global:testserviceInstalled = $true
            }
            if ($scenario -eq 'reboot-after') { $code = 3010 }
        }
    } elseif ($action -eq '--uninstall') {
        $global:testevents.Add('uninstall')
        Remove-Item -LiteralPath $installDir -Recurse -Force
        $global:testserviceInstalled = $false
    } elseif ($action -eq '--option') {
        $global:testevents.Add("--option $($ArgumentList[1].Trim('"')) [$($ArgumentList[2].Trim('"'))]")
    } else {
        $global:testevents.Add($action)
        if ($action -eq '--install-service') { $global:testserviceInstalled = $true }
    }
    Set-Content -LiteralPath $RedirectStandardOutput -Value 'tool output'
    Set-Content -LiteralPath $RedirectStandardError -Value ''
    $process = [pscustomobject]@{ Id = 42; Handle = 42; ExitCode = $code }
    $process | Add-Member ScriptMethod WaitForExit { param($Milliseconds) return $true }
    return $process
}
function Get-Service {
    param($Name, $ErrorAction)
    if (-not $global:testserviceInstalled) { return }
    $service = [pscustomobject]@{ Status = $global:testserviceStatus }
    $service | Add-Member ScriptMethod Stop { $global:testevents.Add('service-stop'); $global:testserviceStatus = 'Stopped' }
    $service | Add-Member ScriptMethod Start { $global:testevents.Add('service-start'); $global:testserviceStatus = 'Running' }
    return $service
}
function Set-Service { param($Name, $StartupType) }
try {
    & $env:TEST_SCRIPT
    $failure = $null
} catch {
    $failure = $_.Exception.Message
}
$client = if (Microsoft.PowerShell.Management\Test-Path -LiteralPath $exePath) { Get-Content -LiteralPath $exePath -Raw } else { '' }
Write-Output ('RESULT:' + (ConvertTo-Json -Compress -InputObject @{ events = @($global:testevents.ToArray()); error = $failure; client = "$client".Trim() }))
'''


def run_script(tmp_path, scenario):
    script = tmp_path / "convert.ps1"
    script.write_text(rmm_remote_control.builtin_rustdesk_conversion_script()["content"])
    harness = tmp_path / "harness.ps1"
    harness.write_text(MOCKS)
    env = {
        **os.environ,
        "TEST_SCRIPT": str(script),
        "TEST_SCENARIO": scenario,
        "TEST_PROGRAMFILES": str(tmp_path / "Program Files"),
        "TEST_PROGRAMDATA": str(tmp_path / "ProgramData"),
        "TEST_WINDIR": str(tmp_path / "Windows"),
        "TEMP": str(tmp_path),
        "RUSTDESK_CFG": "config with spaces",
        "RUSTDESK_OPTIONS": "enable-audio=N",
        "RUSTDESK_INSTALLER_URL": "",
    }
    result = subprocess.run(
        [SHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(harness)],
        env=env, capture_output=True, text=True, timeout=60, check=True,
    )
    report = next(line.removeprefix("RESULT:") for line in result.stdout.splitlines() if line.startswith("RESULT:"))
    return json.loads(report), result.stdout


def test_chocolatey_managed_install_is_left_alone(tmp_path):
    report, output = run_script(tmp_path, "managed")
    assert report["error"] is None
    assert "RUSTDESK_CONVERSION: managed" in output
    assert "uninstall" not in report["events"] and "choco-install" not in report["events"]


def test_device_without_rustdesk_is_finished(tmp_path):
    report, output = run_script(tmp_path, "absent")
    assert report["error"] is None
    assert "RUSTDESK_CONVERSION: absent" in output
    assert report["events"] == []


def test_exe_install_is_replaced_by_chocolatey_and_reconfigured(tmp_path):
    report, output = run_script(tmp_path, "exe")
    assert report["error"] is None
    assert "RUSTDESK_CONVERSION: converted" in output
    events = report["events"]
    assert events.index("uninstall") < events.index("choco-install") < events.index("--config")
    assert "--option enable-audio [N]" in events
    assert report["client"] == "chocolatey client"
    assert not (tmp_path / "ProgramData/MyPortal/rustdesk-conversion").exists()


def test_chocolatey_restart_exit_code_still_converts(tmp_path):
    report, output = run_script(tmp_path, "reboot-after")
    assert report["error"] is None
    assert "RUSTDESK_CONVERSION: converted" in output
    assert report["client"] == "chocolatey client"


def test_msi_install_is_registered_without_removing_it(tmp_path):
    report, output = run_script(tmp_path, "msi")
    assert report["error"] is None
    assert "RUSTDESK_CONVERSION: converted" in output
    assert "choco-register" in report["events"]
    assert "uninstall" not in report["events"]
    assert report["client"] == "old client"


def test_pending_restart_does_not_block_the_conversion(tmp_path):
    report, output = run_script(tmp_path, "reboot")
    assert report["error"] is None
    assert "RUSTDESK_CONVERSION: converted" in output
    assert report["events"].index("uninstall") < report["events"].index("choco-install")
    assert report["client"] == "chocolatey client"


def test_conversion_script_has_no_pending_restart_gate():
    content = rmm_remote_control.builtin_rustdesk_conversion_script()["content"]
    assert "Pending-Reboot" not in content
    assert "restart is pending" not in content


def test_failed_chocolatey_install_puts_the_old_client_back(tmp_path):
    report, output = run_script(tmp_path, "choco-failure")
    assert "failed during: Chocolatey installation of RustDesk" in report["error"]
    assert "RUSTDESK_CONVERSION: converted" not in output
    assert report["events"].index("uninstall") < report["events"].index("choco-install")
    assert report["client"] == "old client"
    assert "--install-service" in report["events"]
