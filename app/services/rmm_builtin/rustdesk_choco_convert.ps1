# MyPortal built-in: move an existing RustDesk installation under Chocolatey (Windows).
# Safe to run repeatedly. It prints RUSTDESK_CONVERSION: managed|absent|converted so
# MyPortal can tell a finished device from one that needs another attempt, and exits
# non-zero for anything that should be retried (a pending restart, a failed install).
# RustDesk installed from the GitHub .exe cannot be installed over by the Chocolatey
# MSI (exit 1603), so that install is backed up, removed, replaced and, if the
# Chocolatey install fails, put back so remote access is never left broken.
# Stitched after chocolatey_sources.ps1 and rustdesk_common.ps1.
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$activationDeadline = (Get-Date).AddSeconds(1500)
$backupRoot = Join-Path $env:ProgramData 'MyPortal\rustdesk-conversion'
$serviceConfig = Join-Path $env:windir 'ServiceProfiles\LocalService\AppData\Roaming\RustDesk'

function Get-RustDeskUninstallEntries {
    @(Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\*',
        'HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\*' -ErrorAction SilentlyContinue |
        Where-Object { $_.DisplayName -eq 'RustDesk' })
}

function Start-RustDeskServiceIfStopped {
    $service = Get-Service -Name 'RustDesk' -ErrorAction SilentlyContinue
    if (-not $service) { return }
    try {
        Set-Service -Name 'RustDesk' -StartupType Automatic
        if ($service.Status -ne 'Running') { $service.Start() }
    } catch { Write-Output "Could not start the RustDesk service yet: $(Get-InnermostMessage $_)" }
}

function Stop-RustDesk {
    $service = Get-Service -Name 'RustDesk' -ErrorAction SilentlyContinue
    if ($service -and $service.Status -ne 'Stopped') {
        try { $service.Stop() } catch { Write-Output "Could not stop the RustDesk service: $(Get-InnermostMessage $_)" }
        $deadline = (Get-Date).AddSeconds(30)
        while ((Get-Service -Name 'RustDesk' -ErrorAction SilentlyContinue).Status -ne 'Stopped' -and (Get-Date) -lt $deadline) {
            Start-Sleep -Seconds 1
        }
    }
    Get-Process -Name 'rustdesk' -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
}

function Wait-RustDeskRemoved {
    $deadline = (Get-Date).AddSeconds(60)
    while ((Find-RustDesk) -and (Get-Date) -lt $deadline) { Start-Sleep -Seconds 2 }
    return -not (Find-RustDesk)
}

function Remove-RustDeskLeftovers($installDir) {
    # The uninstaller did not finish; remove the service and files so the MSI can install.
    & sc.exe delete RustDesk | Out-Null
    Get-Process -Name 'rustdesk' -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
    if ($installDir -and (Test-Path -LiteralPath $installDir)) {
        Remove-Item -LiteralPath $installDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}

function Restore-RustDeskBackup($installDir) {
    Write-Output 'Putting the previous RustDesk installation back'
    $files = Join-Path $backupRoot 'install'
    if (-not (Find-RustDesk) -and (Test-Path -LiteralPath $files)) {
        if (-not (Test-Path -LiteralPath $installDir)) { New-Item -ItemType Directory -Path $installDir -Force | Out-Null }
        Copy-Item -Path (Join-Path $files '*') -Destination $installDir -Recurse -Force
    }
    $exe = Find-RustDesk
    if ($exe) { Install-RustDeskService $exe }
    Restore-RustDeskConfig
    Start-RustDeskServiceIfStopped
}

function Restore-RustDeskConfig {
    $saved = Join-Path $backupRoot 'config'
    if ((Test-Path -LiteralPath $saved) -and -not (Test-Path -LiteralPath (Join-Path $serviceConfig 'config\RustDesk.toml'))) {
        New-Item -ItemType Directory -Path $serviceConfig -Force | Out-Null
        Copy-Item -Path (Join-Path $saved '*') -Destination $serviceConfig -Recurse -Force
    }
}

Ensure-ChocolateyInstalled
$exe = Find-RustDesk
$entries = Get-RustDeskUninstallEntries
if ($exe -and $env:RUSTDESK_INSTALLER_URL) { Write-Output 'RUSTDESK_CONVERSION: unmanaged-by-choice'; exit 0 }
if (Test-RustDeskChocolatey) {
    Write-Output 'RustDesk is already managed by Chocolatey.'
    Start-RustDeskServiceIfStopped
    Write-Output 'RUSTDESK_CONVERSION: managed'
    exit 0
}
if (-not $exe -and $entries.Count -eq 0) {
    Write-Output 'RustDesk is not installed on this device; nothing to convert.'
    Write-Output 'RUSTDESK_CONVERSION: absent'
    exit 0
}
if (Pending-Reboot) {
    # Removing the old install while a restart is pending is what makes the MSI fail (1603).
    throw 'A restart is pending on this device. RustDesk will be converted after it restarts.'
}

$msi = @($entries | Where-Object { $_.WindowsInstaller -eq 1 })
if ($msi.Count -gt 0) {
    # Already an MSI install: register it with Chocolatey without running the installer again.
    Write-Output 'RustDesk was installed from an MSI; registering it with Chocolatey'
    Invoke-RustDeskCommand -File $script:choco -Arguments @('install', 'rustdesk', '--force', '--skip-automation-scripts',
        '--yes', '--no-progress', '--use-package-exit-codes', '--ignore-detected-reboot') -Step 'registering RustDesk with Chocolatey' `
        -TimeoutSeconds 300 -AcceptedExitCodes @(0, 1641, 3010) | Out-Null
    if (-not (Test-RustDeskChocolatey)) { throw 'RustDesk is still not managed by Chocolatey.' }
    Write-Output 'RUSTDESK_CONVERSION: converted'
    exit 0
}

$installDir = if ($exe) { Split-Path -Parent $exe } else { Join-Path $env:ProgramFiles 'RustDesk' }
Write-Output 'Backing up the current RustDesk installation'
if (Test-Path -LiteralPath $backupRoot) { Remove-Item -LiteralPath $backupRoot -Recurse -Force }
New-Item -ItemType Directory -Path $backupRoot -Force | Out-Null
if ($exe) { Copy-Item -LiteralPath $installDir -Destination (Join-Path $backupRoot 'install') -Recurse -Force }
if (Test-Path -LiteralPath $serviceConfig) { Copy-Item -LiteralPath $serviceConfig -Destination (Join-Path $backupRoot 'config') -Recurse -Force }

try {
    Write-Output 'Removing the RustDesk installation that Chocolatey cannot install over'
    Stop-RustDesk
    $uninstall = @($entries | Where-Object { $_.UninstallString } | Select-Object -First 1)
    if ($exe) {
        $uninstallExe, $uninstallArgs = $exe, @('--uninstall')
        if ($uninstall.Count -eq 1 -and ([string]$uninstall[0].UninstallString) -match '^"?(.+?\.exe)"?\s*(.*)$') {
            $candidatePath, $candidateArgs = $Matches[1], $Matches[2]
            if ($candidatePath -match 'rustdesk\.exe$' -and (Test-Path -LiteralPath $candidatePath)) {
                $uninstallExe = $candidatePath
                $parsed = @(($candidateArgs -split '\s+') | Where-Object { $_ })
                if ($parsed.Count -gt 0) { $uninstallArgs = $parsed }
            }
        }
        try { Invoke-RustDeskCommand -File $uninstallExe -Arguments $uninstallArgs -Step 'removing the old installation' -TimeoutSeconds 120 | Out-Null }
        catch { Write-Output "The old installation did not remove cleanly: $_" }
    }
    if (-not (Wait-RustDeskRemoved)) {
        Remove-RustDeskLeftovers $installDir
        if (Find-RustDesk) { throw 'The old RustDesk installation could not be removed.' }
    }
    Stop-RustDesk

    Install-RustDeskChocolatey
    $newExe = Wait-RustDeskInstalled
    if (-not $newExe) { throw 'RustDesk did not finish installing.' }
    if (-not (Test-RustDeskChocolatey)) { throw 'Chocolatey did not register RustDesk.' }
} catch {
    $reason = $_
    Write-Output "Converting RustDesk failed: $reason"
    try { Restore-RustDeskBackup $installDir } catch { Write-Output "Could not restore the previous RustDesk installation: $_" }
    throw $reason
}

# Keep the device's ID and keys, then re-apply MyPortal's server settings.
Stop-RustDesk
Restore-RustDeskConfig
Wait-RustDeskService
Install-RustDeskService $newExe
Set-RustDeskSettings $newExe
Set-Service -Name 'RustDesk' -StartupType Automatic
Restart-RustDeskService
Remove-Item -LiteralPath $backupRoot -Recurse -Force -ErrorAction SilentlyContinue
Write-Output 'RUSTDESK_CONVERSION: converted'
