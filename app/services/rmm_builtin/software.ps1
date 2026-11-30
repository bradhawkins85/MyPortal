# MyPortal software deployment (Windows): install, upgrade or uninstall one
# winget package for the whole machine. MyPortal validates both values before
# queueing; they are checked again here and only ever passed as arguments.
$ErrorActionPreference = 'Stop'
$action = [string]$env:MYPORTAL_SOFTWARE_ACTION
$id = [string]$env:MYPORTAL_SOFTWARE_WINGET
if (@('install', 'upgrade', 'uninstall') -notcontains $action) { Write-Output "Unknown action '$action'."; exit 2 }
if ($id -notmatch '^[A-Za-z0-9][A-Za-z0-9.+_-]{0,127}$') { Write-Output 'The winget package ID is not valid.'; exit 2 }

function Find-Winget {
  $command = Get-Command winget.exe -ErrorAction SilentlyContinue
  if ($command) { return $command.Source }
  # Running as SYSTEM, winget is not on PATH: use the App Installer package folder.
  foreach ($arch in @('x64', 'arm64', 'x86')) {
    $folders = Get-ChildItem -Path (Join-Path $env:ProgramFiles 'WindowsApps') -Directory `
      -Filter "Microsoft.DesktopAppInstaller_*_${arch}__8wekyb3d8bbwe" -ErrorAction SilentlyContinue |
      Sort-Object -Property Name -Descending
    foreach ($folder in $folders) {
      $exe = Join-Path $folder.FullName 'winget.exe'
      if (Test-Path -LiteralPath $exe) { return $exe }
    }
  }
  return $null
}

$winget = Find-Winget
if (-not $winget) {
  Write-Output 'winget (App Installer) is not installed on this device. Install App Installer from the Microsoft Store or use a Chocolatey package instead.'
  exit 3
}

$common = @('--id', $id, '--exact', '--silent', '--disable-interactivity', '--accept-source-agreements')
switch ($action) {
  'install'   { $arguments = @('install') + $common + @('--accept-package-agreements', '--scope', 'machine') }
  'upgrade'   { $arguments = @('upgrade') + $common + @('--accept-package-agreements') }
  'uninstall' { $arguments = @('uninstall') + $common }
}

# Writes winget's output straight to the console so the function returns only
# the exit code.
function Invoke-Winget([string[]]$Arguments) {
  & $winget @Arguments 2>&1 | ForEach-Object { [Console]::Out.WriteLine([string]$_) }
  return [int]$LASTEXITCODE
}

$code = Invoke-Winget $arguments
# 0x8A150010: no installer for machine scope; try the package's default scope.
if ($action -eq 'install' -and $code -eq -1978335216) {
  Write-Output 'No machine-wide installer; trying the default scope.'
  $code = Invoke-Winget (@('install') + $common + @('--accept-package-agreements'))
}
$fine = @{
  -1978335189 = 'No newer version is available.'          # 0x8A15002B
  -1978335135 = 'The package is already installed.'      # 0x8A150061
}
if ($action -eq 'uninstall') { $fine[-1978335212] = 'The package is not installed.' }  # 0x8A150014
if ($fine.ContainsKey($code)) { Write-Output $fine[$code]; exit 0 }
if ($code -ne 0) { Write-Output "winget exited with code $code." }
exit $code
