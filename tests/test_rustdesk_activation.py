"""Exercise the shipped PowerShell script with mocked Windows/network APIs.

Runs on Windows PowerShell or pwsh, without installing RustDesk or touching services.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

SHELL = shutil.which("pwsh") or shutil.which("powershell")
pytestmark = pytest.mark.skipif(SHELL is None, reason="PowerShell is required")
from app.services import rmm_remote_control

CHOCO = "C:/mock/choco.exe-mock"

MOCKS = r'''
$global:testevents = [Collections.Generic.List[string]]::new()
$global:testinstalled = $env:TEST_SCENARIO -eq 'installed'
$global:testserviceInstalled = $global:testinstalled
$global:testserviceStatus = 'Running'
$global:testraced = $false
$env:ProgramFiles = $env:TEST_PROGRAMFILES
$env:ProgramW6432 = $env:TEST_PROGRAMFILES
${env:ProgramFiles(x86)} = ''
$global:testexe = Join-Path $env:ProgramFiles 'RustDesk/rustdesk.exe'
function Get-CimInstance { param($ClassName, $Filter, $ErrorAction) }
function Get-Command {
    param($Name, $ErrorAction)
    if ($Name -eq 'choco.exe') { return [pscustomobject]@{ Source = 'C:/mock/choco.exe-mock' } }
}
# Chocolatey's own records, which outlive a client that was removed without it.
$global:testregistered = @{
    'stale-registration' = @('rustdesk', 'rustdesk.install')
    'stale-metapackage' = @('rustdesk')
    'stale-dependency' = @('rustdesk.install')
}[$env:TEST_SCENARIO]
function C:/mock/choco.exe-mock {
    $global:LASTEXITCODE = 0
    if ($args[0] -eq 'list') { $global:testregistered | ForEach-Object { "$_|1.4.6" } }
}
function Test-Path {
    param($LiteralPath)
    return $global:testinstalled -and $LiteralPath -eq $global:testexe
}
# Sleeping moves a simulated clock, so waits that run out do not take real time.
$global:testclockoffset = 0
function Get-Date { return [datetime]::Now.AddSeconds($global:testclockoffset) }
function Start-Sleep {
    param($Seconds)
    $global:testclockoffset += $Seconds
    if ($global:testserviceStatus -eq 'StartPending') { $global:testserviceStatus = 'Running' }
}
function Invoke-WebRequest {
    param($Uri, $OutFile, [switch]$UseBasicParsing, $TimeoutSec)
    $global:testevents.Add("download:$Uri")
    if ($env:TEST_SCENARIO -eq 'download-failure') { throw 'Download failed' }
    Set-Content -LiteralPath $OutFile -Value 'mock installer'
}
function Start-Process {
    param($FilePath, $ArgumentList, [switch]$PassThru, $WindowStyle, $RedirectStandardOutput, $RedirectStandardError)
    $action = $ArgumentList[0].Trim('"')
    if ($FilePath -like '*choco.exe-mock') {
        $package = $ArgumentList[1].Trim('"')
        $forced = $ArgumentList -contains '"--force"'
        $global:testevents.Add($(if ($forced) { "choco-$action-forced $package" } else { "choco-$action" }))
        # Like Chocolatey: a registered package is skipped with exit code 0 unless
        # forced, and --force does not reinstall a registered dependency (which holds the MSI).
        $skipped = $global:testregistered -and -not ($forced -and
            ($package -eq 'rustdesk.install' -or $global:testregistered -notcontains 'rustdesk.install'))
        if (-not $skipped -and $env:TEST_SCENARIO -ne 'choco-installs-nothing') { $global:testinstalled = $true }
        if ($env:TEST_SCENARIO -eq 'installer-registers-service') { $global:testserviceInstalled = $true }
        Set-Content -LiteralPath $RedirectStandardOutput -Value 'chocolatey output'
        Set-Content -LiteralPath $RedirectStandardError -Value ''
        $code = if ($env:TEST_SCENARIO -eq 'choco-failure') { 1603 } elseif ($env:TEST_SCENARIO -eq 'choco-reboot') { 3010 } else { 0 }
        $process = [pscustomobject]@{ Id = 43; Handle = 43; ExitCode = $code }
        $process | Add-Member ScriptMethod WaitForExit { param($Milliseconds) return $true }
        return $process
    }
    if ($action -eq '--option') {
        $optionKey = $ArgumentList[1].Trim('"')
        $optionValue = $ArgumentList[2].Trim('"')
        $global:testevents.Add("--option $optionKey [$optionValue]")
    } else {
        $global:testevents.Add($action)
    }
    $output = ''
    if ($action -eq '--silent-install') {
        $global:testinstalled = $true
        if ($env:TEST_SCENARIO -eq 'installer-registers-service') { $global:testserviceInstalled = $true }
    }
    if ($action -eq '--install-service') { $global:testserviceInstalled = $true }
    if ($action -eq '--get-id') { $output = '123 456 789' }
    if ($action -eq '--config' -and $ArgumentList[1] -ne '"config with spaces"') { throw 'Config argument was not preserved' }
    Set-Content -LiteralPath $RedirectStandardOutput -Value $output
    Set-Content -LiteralPath $RedirectStandardError -Value ''
    $code = if ($env:TEST_SCENARIO -eq 'config-failure' -and $action -eq '--config') { 1 } else { 0 }
    $process = [pscustomobject]@{ Id = 42; Handle = 42; ExitCode = $code; Action = $action }
    $process | Add-Member ScriptMethod WaitForExit {
        param($Milliseconds)
        if ($Milliseconds -le 0 -or $Milliseconds -gt 90000) { throw 'Invalid command timeout' }
        return -not ($env:TEST_SCENARIO -eq 'command-timeout' -and $this.Action -eq '--config')
    }
    return $process
}
function Stop-Process {
    param($Id, [switch]$Force, $ErrorAction)
    $global:testevents.Add('kill')
}
function Get-Service {
    param($Name, $ErrorAction)
    if (-not $global:testserviceInstalled) { return }
    $service = [pscustomobject]@{ Status = $global:testserviceStatus }
    $service | Add-Member ScriptMethod Stop { $global:testevents.Add('stop'); $global:testserviceStatus = 'Stopped' }
    $service | Add-Member ScriptMethod Start {
        $global:testevents.Add('start')
        if ($env:TEST_SCENARIO -eq 'start-failure') { throw "Cannot start service RustDesk on computer '.'." }
        if ($env:TEST_SCENARIO -eq 'start-race' -and -not $global:testraced) {
            # The installer's own background start wins the race.
            $global:testraced = $true
            $global:testserviceStatus = 'StartPending'
            throw "Cannot start service RustDesk on computer '.'."
        }
        $global:testserviceStatus = 'Running'
    }
    return $service
}
function Set-Service { param($Name, $StartupType) }
try {
    & $env:TEST_SCRIPT
    $failure = $null
} catch {
    $failure = $_.Exception.Message
}
Write-Output ('RESULT:' + (ConvertTo-Json -Compress -InputObject @{ events = @($global:testevents.ToArray()); error = $failure }))
'''


def run_script(tmp_path, scenario, architecture="AMD64", override="", options=""):
    script = tmp_path / "activate.ps1"
    script.write_text(rmm_remote_control.builtin_rustdesk_script({"os": "windows"})["content"])
    harness = tmp_path / "harness.ps1"
    harness.write_text(MOCKS)
    env = {
        **os.environ,
        "TEST_SCRIPT": str(script),
        "TEST_SCENARIO": scenario,
        "TEST_PROGRAMFILES": str(tmp_path / "Program Files"),
        "TEMP": str(tmp_path),
        "PROCESSOR_ARCHITECTURE": architecture,
        "PROCESSOR_ARCHITEW6432": "",
        "RUSTDESK_INSTALLER_URL": override,
        "RUSTDESK_CFG": "config with spaces",
        "RUSTDESK_OPTIONS": options,
        "MYPORTAL_RUSTDESK_PASSWORD": "secret-session-password",
    }
    result = subprocess.run(
        [SHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(harness)],
        env=env, capture_output=True, text=True, timeout=30, check=True,
    )
    assert "secret-session-password" not in result.stdout + result.stderr
    report = next(line.removeprefix("RESULT:") for line in result.stdout.splitlines() if line.startswith("RESULT:"))
    return json.loads(report), result.stdout


def test_installed_client_is_configured_without_a_download(tmp_path):
    report, output = run_script(tmp_path, "installed")
    assert report["error"] is None
    assert report["events"] == ["--config", "stop", "start", "--password", "--get-id"]
    assert "##myportal[session.id]=123456789" in output


def test_options_are_applied_after_the_config_and_before_the_session(tmp_path):
    options = "enable-audio=N\r\nwhitelist=10.0.0.0/8,172.16.254.0/24\nnote=two words"
    report, _output = run_script(tmp_path, "installed", options=options)
    assert report["error"] is None
    assert report["events"] == [
        "--config", "--option enable-audio [N]", "--option whitelist [10.0.0.0/8,172.16.254.0/24]",
        "--option note [two words]", "stop", "start", "--password", "--get-id",
    ]


@pytest.mark.parametrize("architecture,asset", [("AMD64", "x86_64"), ("X86", "x86"), ("ARM64", "aarch64")])
def test_missing_client_is_installed_with_chocolatey_before_configuration(tmp_path, architecture, asset):
    report, output = run_script(tmp_path, "missing", architecture)
    assert report["error"] is None
    assert report["events"] == [
        "choco-install", "--install-service", "--config", "stop", "start", "--password", "--get-id",
    ]
    assert not any(event.startswith("download:") for event in report["events"])
    assert "##myportal[session.id]=123456789" in output


@pytest.mark.parametrize("scenario,package", [
    ("stale-registration", "rustdesk.install"),
    ("stale-metapackage", "rustdesk"),
    ("stale-dependency", "rustdesk.install"),
])
def test_client_removed_outside_chocolatey_is_reinstalled(tmp_path, scenario, package):
    # Chocolatey still lists the package, so a plain install exits 0 without running the MSI.
    report, output = run_script(tmp_path, scenario)
    assert report["error"] is None
    assert report["events"][:2] == [f"choco-install-forced {package}", "choco-install"]
    assert "##myportal[session.id]=123456789" in output


def test_install_that_leaves_no_client_shows_what_chocolatey_said(tmp_path):
    report, output = run_script(tmp_path, "choco-installs-nothing")
    assert report["error"] == "RustDesk did not finish installing."
    assert "chocolatey output" in output


def test_installer_override_downloads_instead_of_using_chocolatey(tmp_path):
    report, _ = run_script(tmp_path, "missing", override="https://downloads.example.com/custom.exe")
    assert report["error"] is None
    assert report["events"][0] == "download:https://downloads.example.com/custom.exe"
    assert "choco-install" not in report["events"]


def test_chocolatey_restart_exit_code_is_a_successful_install(tmp_path):
    report, output = run_script(tmp_path, "choco-reboot")
    assert report["error"] is None
    assert "##myportal[session.id]=123456789" in output


@pytest.mark.parametrize("scenario,message", [
    ("download-failure", "Download failed"),
    ("choco-failure", "failed during: Chocolatey installation of RustDesk"),
    ("config-failure", "failed during: server configuration"),
    ("command-timeout", "timed out during: server configuration"),
])
def test_failures_return_an_error_without_a_ready_session(tmp_path, scenario, message):
    override = "https://downloads.example.com/custom.exe" if scenario == "download-failure" else ""
    report, output = run_script(tmp_path, scenario, override=override)
    assert message in report["error"]
    assert "--password" not in report["events"]
    assert "##myportal[session.id]=" not in output
    if scenario == "command-timeout":
        assert report["events"][-1] == "kill"


def test_installer_registered_service_is_not_reinstalled(tmp_path):
    report, output = run_script(tmp_path, "installer-registers-service")
    assert report["error"] is None
    assert "--install-service" not in report["events"]
    assert "##myportal[session.id]=123456789" in output


def test_service_started_by_the_installer_during_restart_is_accepted(tmp_path):
    # First installs: the installer starts the service in the background, so our
    # Start() call loses the race and throws even though the service comes up.
    report, output = run_script(tmp_path, "start-race")
    assert report["error"] is None
    assert report["events"] == [
        "choco-install", "--install-service", "--config", "stop", "start", "--password", "--get-id",
    ]
    assert "##myportal[session.id]=123456789" in output


def test_service_that_never_starts_reports_the_reason(tmp_path):
    report, output = run_script(tmp_path, "start-failure")
    assert "The RustDesk service did not start: Cannot start service RustDesk" in report["error"]
    assert "--password" not in report["events"]
    assert "##myportal[session.id]=" not in output
