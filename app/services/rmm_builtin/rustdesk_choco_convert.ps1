# MyPortal built-in: move an existing RustDesk installation under Chocolatey (Windows).
# Safe to run repeatedly. It prints RUSTDESK_CONVERSION: managed|absent|converted so
# MyPortal can tell a finished device from one that needs another attempt, and exits
# non-zero for anything that should be retried (a failed install). A pending Windows
# restart does not stop the conversion: Chocolatey runs with --ignore-detected-reboot.
# RustDesk installed from the GitHub .exe cannot be installed over by the Chocolatey
# MSI (exit 1603), so that install is backed up, removed, replaced and, if the
# Chocolatey install fails, put back so remote access is never left broken.
# Chocolatey can also be stuck on a record of an old RustDesk that is no longer what
# is installed, which it can neither upgrade nor uninstall. That record is cleared,
# with any leftover service, files and Windows registration, before installing.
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

function Test-RustDeskMsiEntry($entry) {
    return $entry.WindowsInstaller -eq 1 -or "$($entry.UninstallString)" -match 'msiexec'
}

function Get-RustDeskChocolateyFolders {
    # What Chocolatey keeps about the two RustDesk packages: lib\<id> (and failed or
    # backed-up copies) and .chocolatey\<id>.<version>, but no other package's.
    $root = $env:ChocolateyInstall
    if (-not $root) { $root = [Environment]::GetEnvironmentVariable('ChocolateyInstall', 'Machine') }
    if (-not $root) { $root = Join-Path $env:ProgramData 'chocolatey' }
    foreach ($parent in @('lib', 'lib-bad', 'lib-bkp', '.chocolatey')) {
        $folder = Join-Path $root $parent
        if (-not (Test-Path -LiteralPath $folder)) { continue }
        Get-ChildItem -LiteralPath $folder -Force -ErrorAction SilentlyContinue |
            Where-Object { $_.Name -match '^rustdesk(\.install)?(\.\d.*)?$' } | ForEach-Object { $_.FullName }
    }
}

function Clear-RustDeskChocolateyRecords {
    $folders = @(Get-RustDeskChocolateyFolders)
    if ($folders.Count -eq 0) { return }
    Write-Output 'Clearing the old RustDesk version Chocolatey still has on record'
    # Forget the packages without running their uninstallers, which fail when that
    # version is gone. "rustdesk" depends on "rustdesk.install", so it goes first.
    foreach ($id in @('rustdesk', 'rustdesk.install')) {
        if (-not @($folders | Where-Object { (Split-Path -Leaf $_) -eq $id })) { continue }
        try {
            Invoke-RustDeskCommand -File $script:choco -Arguments @('uninstall', $id, '--all-versions', '--yes', '--force',
                '--skip-automation-scripts', '--skip-autouninstaller') -Step "clearing the $id record" -TimeoutSeconds 120 | Out-Null
        } catch { Write-Output "Chocolatey could not clear $id, so its record is removed directly: $_" }
    }
    foreach ($path in @(Get-RustDeskChocolateyFolders)) {
        try { Remove-Item -LiteralPath $path -Recurse -Force } catch { Write-Output "Could not remove ${path}: $(Get-InnermostMessage $_)" }
    }
}

function Remove-RustDeskMsi($entry) {
    # Windows still lists an MSI install whose files are gone; a new MSI cannot replace it.
    if ("$($entry.UninstallString) $($entry.PSChildName)" -notmatch '\{[0-9A-Fa-f-]{36}\}') { return }
    $product = $Matches[0]
    Write-Output "Removing the broken RustDesk registration $product"
    try {
        $process = Start-Process -FilePath 'msiexec.exe' -ArgumentList "/x $product /qn /norestart" -PassThru -WindowStyle Hidden
        $null = $process.Handle
        if (-not $process.WaitForExit(180000)) {
            Stop-Process -Id $process.Id -Force -ErrorAction SilentlyContinue
            Write-Output 'Windows Installer took too long; continuing.'
        } elseif (@(0, 1605, 1614, 1641, 3010) -notcontains $process.ExitCode) {
            Write-Output "Windows Installer returned $($process.ExitCode); continuing."
        }
    } catch { Write-Output "Windows Installer could not remove it: $(Get-InnermostMessage $_)" }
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
    # Remove whatever the uninstaller left so the MSI can install: it fails on an
    # existing service, and files stay locked while RustDesk runs.
    Stop-RustDesk
    if (Get-Service -Name 'RustDesk' -ErrorAction SilentlyContinue) {
        Write-Output 'Deleting the leftover RustDesk service'
        & sc.exe delete RustDesk | Out-Null
        # Windows only marks the service for deletion until every handle to it closes.
        $deadline = (Get-Date).AddSeconds(20)
        while ((Get-Service -Name 'RustDesk' -ErrorAction SilentlyContinue) -and (Get-Date) -lt $deadline) { Start-Sleep -Seconds 1 }
    }
    # The folder can come from a service path or PATH, so only delete one that is RustDesk's own.
    if ($installDir -and (Split-Path -Leaf $installDir) -eq 'RustDesk') {
        for ($attempt = 0; $attempt -lt 5 -and (Test-Path -LiteralPath $installDir); $attempt++) {
            if ($attempt -gt 0) { Start-Sleep -Seconds 2 }
            Remove-Item -LiteralPath $installDir -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
    if (Find-RustDesk) { return }
    foreach ($entry in @(Get-RustDeskUninstallEntries)) {
        if ($entry.PSPath -and -not (Test-RustDeskMsiEntry $entry)) {
            Remove-Item -LiteralPath $entry.PSPath -Recurse -Force -ErrorAction SilentlyContinue
        }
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
$entries = @(Get-RustDeskUninstallEntries)
$msi = @($entries | Where-Object { Test-RustDeskMsiEntry $_ })
if ($exe -and $env:RUSTDESK_INSTALLER_URL) { Write-Output 'RUSTDESK_CONVERSION: unmanaged-by-choice'; exit 0 }
# Chocolatey installs the MSI, so its record is stale when RustDesk is gone or only the
# .exe installer registered it.
if ($exe -and ($entries.Count -eq 0 -or $msi.Count -gt 0) -and (Test-RustDeskChocolatey)) {
    Write-Output 'RustDesk is already managed by Chocolatey.'
    Start-RustDeskServiceIfStopped
    Write-Output 'RUSTDESK_CONVERSION: managed'
    exit 0
}
Clear-RustDeskChocolateyRecords
if (-not $exe -and $entries.Count -eq 0) {
    if (Get-Service -Name 'RustDesk' -ErrorAction SilentlyContinue) { Remove-RustDeskLeftovers $null }
    Write-Output 'RustDesk is not installed on this device; nothing to convert.'
    Write-Output 'RUSTDESK_CONVERSION: absent'
    exit 0
}

if ($exe -and $msi.Count -gt 0) {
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
    foreach ($entry in $msi) { Remove-RustDeskMsi $entry }
    $null = Wait-RustDeskRemoved
    Remove-RustDeskLeftovers $installDir
    if (Find-RustDesk) { throw 'The old RustDesk installation could not be removed.' }

    Install-RustDeskChocolatey
    $newExe = Wait-RustDeskInstalled
    if (-not $newExe) { Write-RustDeskInstallOutput; throw 'RustDesk did not finish installing.' }
    if (-not (Test-RustDeskChocolatey)) { throw 'Chocolatey did not register RustDesk.' }
} catch {
    $reason = $_
    Write-Output "Converting RustDesk failed: $reason"
    # A package recorded without its client would block the next attempt.
    if (-not (Find-RustDesk)) { Clear-RustDeskChocolateyRecords }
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
