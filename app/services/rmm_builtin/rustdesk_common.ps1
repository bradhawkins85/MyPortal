# MyPortal built-in: helpers shared by the RustDesk activation and conversion scripts.
# Stitched in after chocolatey_sources.ps1; both callers define $activationDeadline first.

function Find-RustDesk {
    $service = Get-CimInstance Win32_Service -Filter "Name='RustDesk'" -ErrorAction SilentlyContinue
    if ($service -and $service.PathName -match '^"?(.+?\.exe)(?:"|\s|$)') {
        if (Test-Path -LiteralPath $Matches[1]) { return $Matches[1] }
    }
    foreach ($root in @($env:ProgramW6432, $env:ProgramFiles, ${env:ProgramFiles(x86)})) {
        if ($root) {
            $candidate = Join-Path $root 'RustDesk\rustdesk.exe'
            if (Test-Path -LiteralPath $candidate) { return $candidate }
        }
    }
    $command = Get-Command rustdesk.exe -ErrorAction SilentlyContinue
    if ($command) { return $command.Source }
}

function Invoke-RustDeskCommand {
    param([string]$File, [string[]]$Arguments, [string]$Step, [int]$TimeoutSeconds = 20, [int[]]$AcceptedExitCodes = @(0))
    $remaining = [int]($activationDeadline - (Get-Date)).TotalSeconds
    if ($remaining -le 0) { throw "RustDesk timed out during: $Step." }
    $stdout = Join-Path $env:TEMP ([IO.Path]::GetRandomFileName())
    $stderr = Join-Path $env:TEMP ([IO.Path]::GetRandomFileName())
    try {
        # Start-Process joins arguments on Windows; quote each to retain spaces.
        $quoted = @($Arguments | ForEach-Object {
            if ($_ -match '["\r\n]') { throw "Invalid argument for: $Step." }
            '"' + $_ + '"'
        })
        $process = Start-Process -FilePath $File -ArgumentList $quoted -PassThru -WindowStyle Hidden -RedirectStandardOutput $stdout -RedirectStandardError $stderr
        $null = $process.Handle
        if (-not $process.WaitForExit([Math]::Min($TimeoutSeconds, $remaining) * 1000)) {
            Stop-Process -Id $process.Id -Force -ErrorAction SilentlyContinue
            throw "RustDesk timed out during: $Step."
        }
        if ($AcceptedExitCodes -notcontains $process.ExitCode) {
            # Installer output explains failures such as MSI error 1603; keep its tail.
            $tail = @(Get-Content -LiteralPath $stdout -Tail 15 -ErrorAction SilentlyContinue)
            if ($tail.Count -gt 0) { Write-Output ($tail -join [Environment]::NewLine) }
            throw "RustDesk failed during: $Step (exit code $($process.ExitCode))."
        }
        return Get-Content -LiteralPath $stdout -Raw -ErrorAction SilentlyContinue
    } finally {
        Remove-Item -LiteralPath $stdout, $stderr -Force -ErrorAction SilentlyContinue
    }
}

function Get-InnermostMessage {
    param($ErrorRecord)
    $exception = $ErrorRecord.Exception
    while ($exception.InnerException) { $exception = $exception.InnerException }
    return $exception.Message
}

# A fresh install keeps starting (or re-registering) the service in the background
# after the installer exits, so a single Stop()/Start() races it and fails with
# "Cannot start service RustDesk". Re-read the live state each time and retry.
function Restart-RustDeskService {
    $stopped = $false
    $lastError = 'it did not reach the running state'
    for ($attempt = 0; $attempt -lt 30 -and (Get-Date) -lt $activationDeadline; $attempt++) {
        $service = Get-Service -Name 'RustDesk' -ErrorAction SilentlyContinue
        if (-not $service) {
            $lastError = 'the service is not registered'
        } elseif (-not $stopped) {
            if ($service.Status -eq 'Stopped') { $stopped = $true; continue }
            if ($service.Status -eq 'Running') {
                try { $service.Stop() } catch { $lastError = Get-InnermostMessage $_ }
            }
        } else {
            if ($service.Status -eq 'Running') { return }
            if ($service.Status -eq 'Stopped') {
                try { $service.Start(); continue } catch { $lastError = Get-InnermostMessage $_ }
            }
        }
        Start-Sleep -Seconds 2
    }
    throw "The RustDesk service did not start: $lastError"
}


# The Chocolatey "rustdesk" package (which pulls in rustdesk.install, the MSI) is
# what lets patch policies keep RustDesk up to date.
function Test-RustDeskChocolatey([string]$Package = 'rustdesk.install') {
    # Windows PowerShell turns redirected native stderr into a terminating error under 'Stop'.
    $ErrorActionPreference = 'Continue'
    $listArgs = @('list', '--limit-output', $Package)
    # Chocolatey 2 lists local packages only, and rejects the switch older versions need.
    $version = "$(@(& $script:choco --version 2>&1) | Select-Object -Last 1)"
    if (-not ($version -match '^(\d+)\.' -and [int]$Matches[1] -ge 2)) { $listArgs += '--local-only' }
    $rows = @(& $script:choco @listArgs 2>&1)
    if ($LASTEXITCODE -ne 0) { return $false }
    return [bool]@($rows | Where-Object { "$_" -match "^$([regex]::Escape($Package))\|" })
}

function Invoke-RustDeskChocolateyInstall([string]$Package, [string[]]$Extra = @()) {
    $remaining = [int]($activationDeadline - (Get-Date)).TotalSeconds
    if ($remaining -le 10) { throw 'RustDesk activation timed out before installation.' }
    # 3010/1641: installed, restart wanted. The service does not need it.
    $script:rustDeskInstallOutput += Invoke-RustDeskCommand -File $script:choco -Arguments (@('install', $Package, '--yes', '--no-progress',
        '--use-package-exit-codes', '--ignore-detected-reboot') + $Extra) -Step 'Chocolatey installation of RustDesk' `
        -TimeoutSeconds $remaining -AcceptedExitCodes @(0, 1641, 3010)
}

function Install-RustDeskChocolatey {
    Ensure-ChocolateyInstalled
    Write-Output 'Installing RustDesk with Chocolatey'
    # Only called when the client is missing. If it was removed without Chocolatey, the
    # packages are still registered and a plain install exits 0 without running the MSI.
    # Force the package that holds the MSI: forcing "rustdesk" leaves a registered
    # dependency alone, and only brings in the matching one when it is not registered.
    $stale = if (Test-RustDeskChocolatey) { 'rustdesk.install' } elseif (Test-RustDeskChocolatey 'rustdesk') { 'rustdesk' }
    if ($stale) {
        Write-Output 'Chocolatey lists RustDesk but the client is missing; reinstalling it'
        Invoke-RustDeskChocolateyInstall $stale @('--force')
    }
    Invoke-RustDeskChocolateyInstall 'rustdesk'
}

# Chocolatey can report success without installing anything; show what it said.
function Write-RustDeskInstallOutput {
    $lines = @("$script:rustDeskInstallOutput" -split "`r?`n" | Where-Object { $_.Trim() } | Select-Object -Last 40)
    if ($lines.Count -gt 0) { Write-Output ($lines -join [Environment]::NewLine) }
}

function Wait-RustDeskInstalled([int]$Seconds = 30) {
    $deadline = (Get-Date).AddSeconds($Seconds)
    do {
        $found = Find-RustDesk
        if ($found) { return $found }
        Start-Sleep -Seconds 2
    } while ((Get-Date) -lt $deadline -and (Get-Date) -lt $activationDeadline)
}

function Wait-RustDeskService {
    for ($attempt = 0; $attempt -lt 15 -and (Get-Date) -lt $activationDeadline; $attempt++) {
        if (Get-Service -Name 'RustDesk' -ErrorAction SilentlyContinue) { return }
        Start-Sleep -Seconds 2
    }
}

function Install-RustDeskService([string]$Exe) {
    if (Get-Service -Name 'RustDesk' -ErrorAction SilentlyContinue) { return }
    Write-Output 'Installing the RustDesk service'
    Invoke-RustDeskCommand -File $Exe -Arguments @('--install-service') -Step 'service installation' | Out-Null
    $deadline = (Get-Date).AddSeconds(15)
    while (-not (Get-Service -Name 'RustDesk' -ErrorAction SilentlyContinue) -and (Get-Date) -lt $deadline) { Start-Sleep -Seconds 1 }
}

function Set-RustDeskSettings([string]$Exe) {
    if ($env:RUSTDESK_CFG) {
        Write-Output 'Applying the RustDesk server config'
        Invoke-RustDeskCommand -File $Exe -Arguments @('--config', $env:RUSTDESK_CFG) -Step 'server configuration' | Out-Null
    }
    if ($env:RUSTDESK_OPTIONS) {
        Write-Output 'Applying the RustDesk options'
        foreach ($line in ($env:RUSTDESK_OPTIONS -split "`r?`n")) {
            if (-not $line.Trim()) { continue }
            $separator = $line.IndexOf('=')
            if ($separator -lt 1) { throw "Invalid RustDesk option: $line." }
            $key = $line.Substring(0, $separator).Trim()
            $value = $line.Substring($separator + 1).Trim()
            Invoke-RustDeskCommand -File $Exe -Arguments @('--option', $key, $value) -Step "option $key" | Out-Null
        }
    }
}
