# Zips the built Windows chat app for release, as devices download it.
#
# build-id.txt hashes what the chat app is built from, so a device can tell
# that a new release did not change the chat app and keep the copy it has.
[CmdletBinding()]
param(
    # The unpacked electron-builder output, with its executables signed.
    [Parameter(Mandatory)][string]$ChatShellDir,
    [Parameter(Mandatory)][string]$Output
)

$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.IO.Compression.ZipFile

$source = (Resolve-Path -LiteralPath $ChatShellDir).Path
if (-not (Test-Path -LiteralPath (Join-Path $source 'myportal-tray-chat.exe'))) {
    throw "$source does not hold a built chat app."
}
$hashes = foreach ($name in 'main.js', 'preload.js', 'package.json', 'package-lock.json') {
    (Get-FileHash -Algorithm SHA256 -LiteralPath (Join-Path $PSScriptRoot $name)).Hash.ToLowerInvariant()
}
$bytes = [System.Text.Encoding]::ASCII.GetBytes($hashes -join "`n")
$buildId = [Convert]::ToHexString([System.Security.Cryptography.SHA256]::HashData($bytes)).ToLowerInvariant()
Set-Content -LiteralPath (Join-Path $source 'build-id.txt') -Value $buildId -Encoding ascii

$zip = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Output)
New-Item -ItemType Directory -Force -Path (Split-Path -Parent $zip) | Out-Null
Remove-Item -LiteralPath $zip -Force -ErrorAction SilentlyContinue
[System.IO.Compression.ZipFile]::CreateFromDirectory(
    $source, $zip, [System.IO.Compression.CompressionLevel]::SmallestSize, $false)
Write-Host "Packaged chat app build $buildId ($([math]::Round((Get-Item -LiteralPath $zip).Length / 1MB, 1)) MB)"
