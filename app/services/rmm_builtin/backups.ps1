# MyPortal built-in check: the backup jobs on this device and how each one last ran.
# Reads Veeam Backup & Replication, Veeam Agent, ShadowProtect/SPX and Windows
# Server Backup. Nothing is changed on the device. The result is one line of
# compressed JSON that MyPortal (app.services.rmm_backups) takes out of the output.
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$WarningPreference = 'SilentlyContinue'
$products = New-Object System.Collections.Generic.List[object]
$jobs = New-Object System.Collections.Generic.List[object]
$errors = New-Object System.Collections.Generic.List[string]
$eventDays = 31

function ConvertTo-MyPortalTime($Value) {
    ([datetime]$Value).ToUniversalTime().ToString("yyyy-MM-dd'T'HH:mm:ss'Z'", [Globalization.CultureInfo]::InvariantCulture)
}

function Limit-Text([string]$Text, [int]$Length = 450) {
    $Text = ($Text -replace '\s+', ' ').Trim()
    if ($Text.Length -gt $Length) { $Text.Substring(0, $Length) } else { $Text }
}

function Test-MyPortalService([string]$Pattern) {
    @(Get-Service -ErrorAction SilentlyContinue | Where-Object { $_.Name -match $Pattern -or $_.DisplayName -match $Pattern }).Count -gt 0
}

# Runs one product's reader, so a product that can't answer never hides another's jobs.
function Read-Product([string]$Key, [bool]$ListsAll, [scriptblock]$Reader) {
    $product = @{ key = $Key; lists_all = $ListsAll; problem = $null }
    try { & $Reader $product }
    catch { $product.problem = Limit-Text $_.Exception.Message }
    if ($product.problem) { $product.lists_all = $false; $errors.Add("${Key}: $($product.problem)") }
    $products.Add($product)
}

# --- Veeam Backup & Replication -------------------------------------------------
# Kept as text because version 13's module only loads in PowerShell 7, where this
# is run again as a separate process.
$veeamReader = {
    $ErrorActionPreference = 'Stop'
    $ProgressPreference = 'SilentlyContinue'
    $WarningPreference = 'SilentlyContinue'
    $answer = @{ problem = $null; lists_all = $true; jobs = @() }
    function Get-Finished($Sessions) {
        # A running session's end time is empty or in 1900.
        @($Sessions | Where-Object { $_ -and $_.EndTime -and ([datetime]$_.EndTime).Year -gt 2000 } | Sort-Object EndTime)
    }
    try {
        $name = 'Veeam.Backup.PowerShell'
        $path = "$env:ProgramFiles\Veeam\Backup and Replication\Console\$name\$name.psd1"
        if (Get-Module -ListAvailable -Name $name) { Import-Module $name -DisableNameChecking }
        elseif (Test-Path -LiteralPath $path) { Import-Module $path -DisableNameChecking }
        elseif ((Get-Command Add-PSSnapin -ErrorAction SilentlyContinue) -and (Get-PSSnapin -Registered -Name VeeamPSSnapin -ErrorAction SilentlyContinue)) { Add-PSSnapin VeeamPSSnapin }
        else { throw 'The Veeam PowerShell module is not installed.' }

        $found = [ordered]@{}
        $kinds = [ordered]@{
            'Get-VBRJob' = 'Backup'; 'Get-VBRComputerBackupJob' = 'Agent backup'; 'Get-VBRBackupCopyJob' = 'Backup copy'
            'Get-VBRUnstructuredBackupJob' = 'File backup'; 'Get-VBRTapeJob' = 'Tape backup'
        }
        foreach ($command in $kinds.Keys) {
            if (-not (Get-Command $command -ErrorAction SilentlyContinue)) { continue }
            try { $list = @(& $command) }
            catch {
                if ($command -eq 'Get-VBRJob') { throw }
                $answer.lists_all = $false
                continue
            }
            foreach ($job in $list) {
                if (-not $job -or $found.Contains([string]$job.Id)) { continue }
                $type = [string]$job.TypeToString
                $item = @{ id = [string]$job.Id; name = [string]$job.Name; type = $(if ($type) { $type } else { $kinds[$command] })
                           enabled = $true; running = $false; problem = $null; run = $null }
                foreach ($property in 'IsScheduleEnabled', 'JobEnabled', 'ScheduleEnabled', 'Enabled') {
                    if ($job.$property -is [bool] -and -not $job.$property) { $item.enabled = $false }
                }
                if ($job.Options.JobOptions.RunManually -eq $true) { $item.enabled = $false }
                try {
                    try { $last = @(Get-VBRSession -Job $job -Last) } catch {
                        if ($job.PSObject.Methods.Name -notcontains 'FindLastSession') { throw }
                        $last = @($job.FindLastSession())
                    }
                    $session = Get-Finished $last | Select-Object -Last 1
                    if (-not $session -and @($last | Where-Object { $_ }).Count) {
                        $item.running = $true
                        $session = Get-Finished (Get-VBRSession -Job $job) | Select-Object -Last 1
                    }
                    if ($session) {
                        $detail = ''
                        try {
                            $detail = @($session.Log | Where-Object { [string]$_.Status -match 'Fail|Warn' } |
                                Select-Object -First 3 | ForEach-Object { [string]$_.Title }) -join '; '
                        } catch { $detail = '' }
                        $item.run = @{
                            ended = ([datetime]$session.EndTime).ToUniversalTime().ToString("yyyy-MM-dd'T'HH:mm:ss'Z'", [Globalization.CultureInfo]::InvariantCulture)
                            result = $(switch -Regex ([string]$session.Result) { '^Success' { 'success' } '^Warning' { 'warning' } '^Fail' { 'failed' } default { 'unknown' } })
                            detail = $detail
                        }
                    }
                } catch { $item.problem = [string]$_.Exception.Message }
                $found[$item.id] = $item
            }
        }
        $answer.jobs = @($found.Values)
    } catch { $answer.problem = [string]$_.Exception.Message }
    finally {
        if (Get-Command Disconnect-VBRServer -ErrorAction SilentlyContinue) { try { Disconnect-VBRServer } catch { $null = $_ } }
    }
    '##veeam=' + [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes((ConvertTo-Json -InputObject $answer -Depth 6 -Compress)))
}

function Read-VeeamAnswer($Output) {
    $line = @($Output | Where-Object { [string]$_ -like '##veeam=*' }) | Select-Object -Last 1
    if (-not $line) { throw 'Veeam did not answer.' }
    [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String(([string]$line).Substring(8))) | ConvertFrom-Json
}

if (Test-MyPortalService '^VeeamBackupSvc$') {
    Read-Product 'veeam' $true {
        param($product)
        # The agent may have started before Veeam was installed, without its module folder.
        $machinePath = [Environment]::GetEnvironmentVariable('PSModulePath', 'Machine')
        if ($machinePath) { $env:PSModulePath = $env:PSModulePath + [IO.Path]::PathSeparator + $machinePath }
        $answer = Read-VeeamAnswer (& $veeamReader)
        if ($answer.problem -and $PSVersionTable.PSVersion.Major -lt 7) {
            $pwsh = "$env:ProgramFiles\PowerShell\7\pwsh.exe"
            if (-not (Test-Path -LiteralPath $pwsh)) { $pwsh = [string](Get-Command pwsh -ErrorAction SilentlyContinue | Select-Object -First 1).Source }
            if ($pwsh) {
                $encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($veeamReader.ToString()))
                $windowsModules = $env:PSModulePath
                try {
                    # PowerShell 7 works out its own module folders; Windows PowerShell's come after them.
                    $env:PSModulePath = $machinePath
                    $answer = Read-VeeamAnswer (& $pwsh -NoProfile -NonInteractive -ExecutionPolicy Bypass -OutputFormat Text -EncodedCommand $encoded 2>$null)
                } finally { $env:PSModulePath = $windowsModules }
            }
        }
        $product.lists_all = [bool]$answer.lists_all
        foreach ($job in @($answer.jobs)) {
            if (-not $job) { continue }
            $job | Add-Member -NotePropertyName product -NotePropertyValue 'veeam'
            $jobs.Add($job)
        }
        if ($answer.problem) { throw $answer.problem }
    }
}

# --- Products read from their Windows event logs ----------------------------------
# Keeps the newest result for each job name.
function Add-EventJobs([string]$Product, [string]$Type, $Results) {
    $seen = @{}
    foreach ($result in @($Results | Sort-Object { $_.at } -Descending)) {
        $key = $result.name.ToLowerInvariant()
        if ($seen.ContainsKey($key)) { continue }
        $seen[$key] = $true
        $jobs.Add(@{
            product = $Product; id = $key; name = $result.name; type = $Type; enabled = $true; running = $false; problem = $null
            run = @{ ended = (ConvertTo-MyPortalTime $result.at); result = $result.result; detail = (Limit-Text $result.detail) }
        })
    }
}

function Get-MyPortalEvents([hashtable]$Filter) {
    $Filter.StartTime = (Get-Date).AddDays(-$eventDays)
    try { @(Get-WinEvent -FilterHashtable $Filter -MaxEvents 3000 -ErrorAction Stop) }
    catch {
        if ($_.FullyQualifiedErrorId -like 'NoMatchingEventsFound*') { return @() }
        throw
    }
}

# The event's text, or its raw values when the product's message file isn't registered.
function Get-EventText($Entry) {
    $text = [string]$Entry.Message
    if (-not $text.Trim()) { $text = @($Entry.Properties | ForEach-Object { [string]$_.Value }) -join ' ' }
    $text
}

if (Test-MyPortalService '^VeeamEndpointBackupSvc$') {
    Read-Product 'veeam_agent' $false {
        param($product)
        # An agent managed by a Veeam server logs there instead, and that server reports its jobs.
        if (-not (Get-WinEvent -ListLog 'Veeam Agent' -ErrorAction SilentlyContinue)) { return }
        Add-EventJobs 'veeam_agent' 'Agent backup' @(foreach ($entry in Get-MyPortalEvents @{ LogName = 'Veeam Agent'; Id = 190 }) {
            $text = Get-EventText $entry
            $name = if ($text -match "'([^'\r\n]+)'") { $Matches[1] } else { 'Veeam Agent backup' }
            $result = if ($text -match 'finished with (Success|Warning|Error|Fail)') { $Matches[1] } else { '' }
            $result = switch ($result) { 'Success' { 'success' } 'Warning' { 'warning' } 'Error' { 'failed' } 'Fail' { 'failed' }
                default { switch ($entry.Level) { 2 { 'failed' } 3 { 'warning' } default { 'unknown' } } } }
            $detail = if ($text -match '(?s)Job details:\s*(.+)$') { $Matches[1] } else { '' }
            @{ at = $entry.TimeCreated; name = $name; result = $result; detail = $detail }
        })
    }
}

# The event text isn't documented, so a job name is looked for in the usual forms.
function Get-ShadowProtectJobName([string]$Text) {
    foreach ($pattern in '\bjob(?:\s+name)?\s*[:=]?\s*[''"\u2018\u201C]([^''"\u2019\u201D\r\n]+)[''"\u2019\u201D]',
                         '[''"\u2018\u201C]([^''"\u2019\u201D\r\n]+)[''"\u2019\u201D]\s+(?:backup\s+)?job\b',
                         '\bjob(?:\s+name)?\s*[:=]\s*([^\r\n;,]+)') {
        if ($Text -match $pattern) { return $Matches[1].Trim().TrimEnd('.') }
    }
}

if (Test-MyPortalService 'ShadowProtect|^spx|(StorageCraft|Arcserve).*SPX') {
    Read-Product 'shadowprotect' $false {
        param($product)
        $providers = @(Get-ChildItem -Path 'HKLM:\SYSTEM\CurrentControlSet\Services\EventLog\Application' -ErrorAction SilentlyContinue |
            ForEach-Object { $_.PSChildName } | Where-Object { $_ -match 'ShadowProtect|^(StorageCraft|Arcserve)?\s*SPX' })
        if (-not $providers.Count) { throw 'ShadowProtect is installed, but it has no event source in the Application log.' }
        $unnamed = $null
        Add-EventJobs 'shadowprotect' 'Image backup' @(foreach ($entry in Get-MyPortalEvents @{ LogName = 'Application'; ProviderName = $providers }) {
            # SPX: 3 finished, 4 cancelled, 5 failed (1 and 2 are the service). Older versions: 1120 and 1121.
            $result = switch ($entry.Id) {
                3 { if ($entry.Level -eq 3) { 'warning' } elseif ($entry.Level -eq 2) { 'failed' } else { 'success' } }
                { $_ -in 4, 5, 1121 } { 'failed' }
                1120 { if ($entry.Level -eq 3) { 'warning' } else { 'success' } }
                default { $null }
            }
            if (-not $result) { continue }
            $text = Get-EventText $entry
            $name = Get-ShadowProtectJobName $text
            if (-not $name) {
                $name = 'ShadowProtect backup'
                if (-not $unnamed) { $unnamed = Limit-Text $text 300 }
            }
            if ($entry.Id -eq 4) { $text = "Backup cancelled. $text" }
            @{ at = $entry.TimeCreated; name = $name; result = $result; detail = $text }
        })
        if ($unnamed) { throw "The job name couldn't be read from ShadowProtect's event, so its backups share one entry. Event text: $unnamed" }
    }
}

# --- Windows Server Backup ---------------------------------------------------------
if (Get-Command Get-WBSummary -ErrorAction SilentlyContinue) {
    Read-Product 'windows_backup' $true {
        param($product)
        $policy = Get-WBPolicy -ErrorAction SilentlyContinue
        $summary = Get-WBSummary
        $hasRun = $summary.LastBackupTime -and ([datetime]$summary.LastBackupTime).Year -gt 2000
        if (-not $policy -and -not $hasRun) { return }
        $run = $null
        if ($hasRun) {
            $last = Get-WBJob -Previous 1 -ErrorAction SilentlyContinue | Select-Object -First 1
            $ended = if ($last.EndTime -and ([datetime]$last.EndTime).Year -gt 2000) { $last.EndTime } else { $summary.LastBackupTime }
            $code = [int64]$summary.LastBackupResultHR
            $detail = [string]$summary.DetailedMessage
            if (-not $detail) { $detail = [string]$last.ErrorDescription }
            if ($code -ne 0) { $detail = ('{0} (0x{1:X8})' -f $detail, ($code -band 0xFFFFFFFFL)).Trim() }
            $run = @{ ended = (ConvertTo-MyPortalTime $ended); result = $(if ($code -eq 0) { 'success' } else { 'failed' }); detail = (Limit-Text $detail) }
        }
        $jobs.Add(@{
            product = 'windows_backup'; id = 'windows-server-backup'; name = 'Windows Server Backup'; type = 'Server backup'
            enabled = [bool]$policy; running = ([string]$summary.CurrentOperationStatus -match 'Backup'); problem = $null; run = $run
        })
    }
}

$json = ConvertTo-Json -InputObject @{ version = 1; products = $products.ToArray(); jobs = $jobs.ToArray(); errors = $errors.ToArray() } -Depth 6 -Compress
$bytes = [Text.Encoding]::UTF8.GetBytes($json)
$buffer = New-Object IO.MemoryStream
$gzip = New-Object IO.Compression.GZipStream($buffer, [IO.Compression.CompressionMode]::Compress)
$gzip.Write($bytes, 0, $bytes.Length)
$gzip.Dispose()
# Written directly to stdout so PowerShell's formatting never wraps the long line.
[Console]::Out.WriteLine('##myportal-backups=' + [Convert]::ToBase64String($buffer.ToArray()))
[Console]::Out.Flush()
Write-Output "Backup jobs found: $($jobs.Count)"
foreach ($problem in $errors) { Write-Output "Backup check: $problem" }
if (-not $jobs.Count -and $errors.Count) { exit 1 }
