# The scripts patch policies run before and after patching. MyPortal adds
# $myPortalPatchScripts (base64 JSON) and their values as the device collects the job
# (see app.services.rmm_patch_scripts).
function Get-MyPortalPatchScripts {
    if (-not $myPortalPatchScripts) { return }
    $scripts = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($myPortalPatchScripts)) | ConvertFrom-Json
    $values = $env:MYPORTAL_PATCH_SCRIPT_VALUES | ConvertFrom-Json
    $index = 0
    foreach ($item in $scripts) {
        $item | Add-Member -NotePropertyName values -NotePropertyValue @($values)[$index] -PassThru
        $index++
    }
}
function Stop-MyPortalPatchScript($process) {
    # Installers and services the script started must not outlive its time limit.
    $ErrorActionPreference = 'Continue'
    try {
        if (Get-Command taskkill.exe -ErrorAction SilentlyContinue) { & taskkill.exe /T /F /PID $process.Id 2>&1 | Out-Null }
        if (-not $process.HasExited) { $process.Kill() }
    } catch { Write-Output "Could not stop the script: $_" }
}
function Start-MyPortalPatchScript($item, $variables, [datetime]$deadline) {
    # Streams the script's output, then throws unless it exits with code 0.
    if ($item.error) { throw $item.error }
    $folder = Join-Path (Get-Location).ProviderPath ('patch-script-' + [guid]::NewGuid().ToString('N'))
    [void][IO.Directory]::CreateDirectory($folder)
    $process = $null
    try {
        # A byte order mark makes Windows PowerShell read non-ASCII text correctly.
        $encoding = New-Object Text.UTF8Encoding($true)
        [IO.File]::WriteAllText((Join-Path $folder 'script.ps1'), [string]$item.content, $encoding)
        [IO.File]::WriteAllText((Join-Path $folder 'params.json'), (ConvertTo-Json $item.values.parameters -Depth 5), $encoding)
        [IO.File]::WriteAllText((Join-Path $folder 'wrapper.ps1'), @'
$p = Get-Content -Raw -Encoding UTF8 -LiteralPath (Join-Path $PSScriptRoot 'params.json') | ConvertFrom-Json
$h = @{}
if ($p) { foreach ($prop in $p.PSObject.Properties) { $h[$prop.Name] = $prop.Value } }
$global:LASTEXITCODE = 0
try { & (Join-Path $PSScriptRoot 'script.ps1') @h } catch {
    $e = $_
    [Console]::Error.WriteLine(($e | Out-String -Width 4096).Trim())
    if ($e.ScriptStackTrace) { [Console]::Error.WriteLine("Script stack trace:`n" + $e.ScriptStackTrace) }
    exit 1
}
exit $LASTEXITCODE
'@, $encoding)
        $start = New-Object Diagnostics.ProcessStartInfo
        $start.FileName = (Get-Process -Id $PID).Path
        $start.Arguments = '-NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -OutputFormat Text -File "' +
            (Join-Path $folder 'wrapper.ps1') + '"'
        $start.WorkingDirectory = $folder
        $start.UseShellExecute = $false
        $start.CreateNoWindow = $true
        $start.RedirectStandardOutput = $true
        $start.RedirectStandardError = $true
        # The plan can hold Chocolatey feed credentials the script has no need for.
        foreach ($name in 'MYPORTAL_PATCH_PLAN', 'MYPORTAL_PATCH_SCRIPT_VALUES') { $start.EnvironmentVariables.Remove($name) }
        foreach ($variable in $item.values.env.PSObject.Properties) { $start.EnvironmentVariables[$variable.Name] = [string]$variable.Value }
        foreach ($name in $variables.Keys) { $start.EnvironmentVariables[$name] = [string]$variables[$name] }
        $limit = (Get-Date).AddSeconds([int]$item.timeout_seconds)
        if ($limit -gt $deadline) { $limit = $deadline }
        $process = [Diagnostics.Process]::Start($start)
        $readers = @($process.StandardOutput, $process.StandardError)
        $reads = @($readers[0].ReadLineAsync(), $readers[1].ReadLineAsync())
        $timedOut = $false
        $drainUntil = $null
        while ($reads[0] -or $reads[1]) {
            $waiting = [Threading.Tasks.Task[]]@($reads | Where-Object { $_ })
            [void][Threading.Tasks.Task]::WaitAny($waiting, 500)
            for ($i = 0; $i -lt 2; $i++) {
                # Bounded so endless output cannot hold back the time limit below.
                for ($n = 0; $n -lt 200 -and $reads[$i] -and $reads[$i].IsCompleted; $n++) {
                    $line = $reads[$i].Result
                    if ($null -eq $line) { $reads[$i] = $null }
                    else { Write-Output $line; $reads[$i] = $readers[$i].ReadLineAsync() }
                }
            }
            $now = Get-Date
            if ($process.HasExited) {
                # Something the script started can hold its output open after it ends.
                if (-not $drainUntil) { $drainUntil = $now.AddSeconds(10) }
                elseif ($now -ge $drainUntil) { break }
            } elseif ($now -ge $limit) { $timedOut = $true; break }
        }
        if (-not $timedOut) {
            $remaining = [Math]::Max(0, [int]($limit - (Get-Date)).TotalMilliseconds)
            $timedOut = -not $process.WaitForExit($remaining)
        }
        if ($timedOut) { throw 'It was stopped because it reached its time limit.' }
        if ($process.ExitCode -ne 0) { throw "It returned exit code $($process.ExitCode)." }
    } finally {
        if ($process) {
            if (-not $process.HasExited) { Stop-MyPortalPatchScript $process }
            $process.Dispose()
        }
        Remove-Item -LiteralPath $folder -Recurse -Force -ErrorAction SilentlyContinue
    }
}
function Invoke-MyPortalPatchScripts([string]$phase, $scripts, $variables, [datetime]$deadline) {
    # Sets $script:patchScriptFailures to the scripts of this phase that failed.
    $script:patchScriptFailures = @()
    $label = if ($phase -eq 'pre') { 'Pre-patch' } else { 'Post-patch' }
    foreach ($item in @($scripts | Where-Object { $_ -and $_.phase -eq $phase })) {
        Write-Output "$label script for $($item.policy): $($item.name)"
        try {
            Start-MyPortalPatchScript $item $variables $deadline
            Write-Output "$label script finished: $($item.name)"
        } catch {
            $script:patchScriptFailures += $item
            Write-Output "$label script failed: $($item.name). $_"
        }
    }
}
