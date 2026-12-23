# MyPortal built-in: switch RustDesk on for a remote session (Windows).
# Detect an existing installation, otherwise install RustDesk with Chocolatey so
# patch policies can keep it up to date (RUSTDESK_INSTALLER_URL optionally
# overrides this with a direct installer download). An existing installation is
# used as it is; rustdesk_choco_convert.ps1 moves older installs to Chocolatey.
# Then apply RUSTDESK_CFG and RUSTDESK_OPTIONS (one key=value per line), start
# the service and set MYPORTAL_RUSTDESK_PASSWORD.
# Stitched after chocolatey_sources.ps1 and rustdesk_common.ps1.
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$activationDeadline = (Get-Date).AddSeconds(280)

if (-not $env:MYPORTAL_RUSTDESK_PASSWORD) { throw 'The RustDesk session password is missing.' }
Write-Output 'Checking whether RustDesk is installed'
$exe = Find-RustDesk
if (-not $exe -and -not $env:RUSTDESK_INSTALLER_URL) {
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
    Install-RustDeskChocolatey
    $exe = Wait-RustDeskInstalled
    if (-not $exe) { Write-RustDeskInstallOutput; throw 'RustDesk did not finish installing.' }
    # The installer registers the service itself; give it time before falling
    # back to --install-service so the two do not race.
    Wait-RustDeskService
} elseif (-not $exe) {
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
    Write-Output 'Installing RustDesk from the configured installer URL'
    $installer = Join-Path $env:TEMP (([IO.Path]::GetRandomFileName()) + '.exe')
    try {
        Invoke-WebRequest -Uri $env:RUSTDESK_INSTALLER_URL -OutFile $installer -UseBasicParsing -TimeoutSec 90
        Invoke-RustDeskCommand -File $installer -Arguments @('--silent-install') -Step 'installation' -TimeoutSeconds 90 | Out-Null
        $exe = Wait-RustDeskInstalled
        if (-not $exe) { throw 'RustDesk did not finish installing.' }
        Wait-RustDeskService
    } finally {
        Remove-Item -LiteralPath $installer -Force -ErrorAction SilentlyContinue
    }
} else {
    Write-Output 'Using the installed RustDesk client'
}

Install-RustDeskService $exe
Set-RustDeskSettings $exe

Write-Output 'Starting the RustDesk service'
Set-Service -Name 'RustDesk' -StartupType Automatic
Restart-RustDeskService
Start-Sleep -Seconds 3

Write-Output 'Setting a new session password'
Invoke-RustDeskCommand -File $exe -Arguments @('--password', $env:MYPORTAL_RUSTDESK_PASSWORD) -Step 'session password' | Out-Null

$id = ''
$deadline = (Get-Date).AddSeconds(45)
while (-not $id -and (Get-Date) -lt $deadline -and (Get-Date) -lt $activationDeadline) {
    $id = (Invoke-RustDeskCommand -File $exe -Arguments @('--get-id') -Step 'reading the device ID') -replace '\s', ''
    if ($id -and $id -notmatch '^\d+$') { throw 'RustDesk reported an invalid device ID.' }
    if (-not $id) { Start-Sleep -Seconds 3 }
}
if (-not $id) { throw 'RustDesk did not report its ID.' }
Write-Output "##myportal[session.id]=$id"
