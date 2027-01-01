# MyPortal built-in check: the backup jobs on this device and how each one last ran.
# Reads Veeam Backup & Replication, Veeam Agent, ShadowProtect/SPX, StorageCraft
# ImageManager and Windows Server Backup. Nothing is changed on the device. The result is one line of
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

# The answer of a reader that can run as a separate process, from its '##marker=' line.
function Read-Answer($Output, [string]$Marker, [string]$Name) {
    $line = @($Output | Where-Object { [string]$_ -like "$Marker*" }) | Select-Object -Last 1
    if (-not $line) { throw "$Name did not answer." }
    [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String(([string]$line).Substring($Marker.Length))) | ConvertFrom-Json
}

if (Test-MyPortalService '^VeeamBackupSvc$') {
    Read-Product 'veeam' $true {
        param($product)
        # The agent may have started before Veeam was installed, without its module folder.
        $machinePath = [Environment]::GetEnvironmentVariable('PSModulePath', 'Machine')
        if ($machinePath) { $env:PSModulePath = $env:PSModulePath + [IO.Path]::PathSeparator + $machinePath }
        $answer = Read-Answer (& $veeamReader) '##veeam=' 'Veeam'
        if ($answer.problem -and $PSVersionTable.PSVersion.Major -lt 7) {
            $pwsh = "$env:ProgramFiles\PowerShell\7\pwsh.exe"
            if (-not (Test-Path -LiteralPath $pwsh)) { $pwsh = [string](Get-Command pwsh -ErrorAction SilentlyContinue | Select-Object -First 1).Source }
            if ($pwsh) {
                $encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($veeamReader.ToString()))
                $windowsModules = $env:PSModulePath
                try {
                    # PowerShell 7 works out its own module folders; Windows PowerShell's come after them.
                    $env:PSModulePath = $machinePath
                    $answer = Read-Answer (& $pwsh -NoProfile -NonInteractive -ExecutionPolicy Bypass -OutputFormat Text -EncodedCommand $encoded 2>$null) '##veeam=' 'Veeam'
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

if (Test-MyPortalService 'ShadowProtect(?!.*ImageManager)|^spx|(StorageCraft|Arcserve).*SPX') {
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

# --- StorageCraft ImageManager -----------------------------------------------------
# Reads ImageManager's own database, which records every image it verified or copied.
# Kept as text because Windows only has the database driver for 32-bit programs, so this
# is run as a separate 32-bit process. $database is the file's path.
$imageManagerReader = {
    $ErrorActionPreference = 'Stop'
    $answer = @{ problem = $null; lists_all = $true; jobs = @() }
    $jobs = New-Object System.Collections.ArrayList
    # ImageManager writes an image's CreateTime in UTC and every other time in local time.
    $now = Get-Date
    $utc = $now.ToUniversalTime()
    $kinds = @{ lan = 'Network replication'; loc = 'Local replication'; ftp = 'FTP replication' }

    function Read-Rows([string]$Sql) {
        $command = $db.CreateCommand()
        $command.CommandText = $Sql
        $reader = $command.ExecuteReader()
        try {
            while ($reader.Read()) {
                $row = @{}
                for ($i = 0; $i -lt $reader.FieldCount; $i++) {
                    $value = $reader.GetValue($i)
                    $row[$reader.GetName($i)] = $(if ($value -is [DBNull]) { $null } else { $value })
                }
                $row
            }
        } finally { $reader.Close() }
    }
    function Get-Newest($Times) { $Times | Where-Object { $_ } | Sort-Object | Select-Object -Last 1 }
    function Format-Day($Time) { ([datetime]$Time).ToString('d MMM yyyy', [Globalization.CultureInfo]::InvariantCulture) }
    function Format-Count($Rows, [string]$One, [string]$Many) { if (@($Rows).Count -eq 1) { "1 $One" } else { "$(@($Rows).Count) $Many" } }
    function Format-Names($Rows) {
        $names = @($Rows | Sort-Object { $_.CreateTime }, { $_.Name } | ForEach-Object { [string]$_.Name })
        (@($names | Select-Object -First 3) -join ', ') + $(if ($names.Count -gt 3) { " and $($names.Count - 3) more" })
    }
    # A target can hold sign-in details, as in ftp://user:password@host/folder.
    function Get-Place([string]$Path) { (($Path -replace '^[a-z]+://', '') -replace '^[^/\\]*@', '').Trim('\', '/') }
    function Add-Job([string]$Id, [string]$Name, [string]$Type, [string]$Result, [string]$Detail) {
        # These are states, so they count for the time of the check. Without a result, the last one stays.
        $run = $(if ($Result) { @{ ended = $utc.ToString("yyyy-MM-dd'T'HH:mm:ss'Z'", [Globalization.CultureInfo]::InvariantCulture); result = $Result; detail = $Detail } })
        $null = $jobs.Add(@{ product = 'imagemanager'; id = $Id; name = $Name; type = $Type; enabled = $true; running = -not $Result; problem = $null; run = $run })
    }
    function Add-Problem([string]$Path, $Failure) {
        $answer.lists_all = $false
        if (-not $answer.problem) { $answer.problem = "$(Get-Place $Path) couldn't be read: $($Failure.Exception.Message)" }
    }

    $db = New-Object Data.OleDb.OleDbConnection "Provider=Microsoft.Jet.OLEDB.4.0;Data Source=$database;Mode=Read"
    try {
        $db.Open()
        $tables = @($db.GetSchema('Tables') | ForEach-Object { [string]$_.TABLE_NAME })

        # Nothing is ever removed from the database, so old folders are told apart by their dates. Images are
        # verified again at least every 30 days, even when the server they came from no longer sends any.
        $folders = @(foreach ($item in Read-Rows 'SELECT [Index], [Path] FROM WatchPaths') {
            $files = "w$($item.Index)Files"
            if ($tables -notcontains $files) { continue }
            try {
                $last = Read-Rows "SELECT MAX(CreateTime) AS LastCreated, MAX(SyncTime) AS LastAdded, MAX(LastVerified) AS LastChecked, COUNT(*) AS Images FROM [$files]"
                $active = Get-Newest $last.LastAdded, $last.LastChecked
                if (-not $active -or $active -lt $now.AddDays(-35)) { continue }
                $sets = @(Read-Rows "SELECT Machine, SetGuid FROM [w$($item.Index)Sets]")
                $verified = Read-Rows "SELECT MAX(CreateTime) AS LastCreated FROM [$files] WHERE VerifyStatus = 1"
                $machines = @($sets | ForEach-Object { [string]$_.Machine } | Where-Object { $_ } | Sort-Object -Unique)
                @{ path = [string]$item.Path; images = [int]$last.Images; newest = $last.LastCreated
                   verified = Get-Newest $verified.LastCreated; machine = $(if ($machines.Count -eq 1) { $machines[0] })
                   sets = @($sets | ForEach-Object { [string]$_.SetGuid })
                   open = @(Read-Rows "SELECT [Name], CreateTime, VerifyStatus FROM [$files] WHERE VerifyStatus <> 1 OR VerifyStatus IS NULL") }
            } catch { Add-Problem $item.Path $_ }
        })
        foreach ($folder in $folders) {
            $shared = @($folders | Where-Object { $_.machine -eq $folder.machine }).Count -gt 1
            $folder.name = $(if ($folder.machine -and -not $shared) { $folder.machine } else { @((Get-Place $folder.path) -split '[\\/]')[-1] })

            $failed = @($folder.open | Where-Object { $_.VerifyStatus -eq -1 })
            $waiting = @($folder.open | Where-Object { $_.VerifyStatus -ne -1 })
            $late = @($waiting | Where-Object { $_.CreateTime -and $_.CreateTime -lt $utc.AddHours(-24) })
            $notes = @()
            if ($failed.Count) { $notes += "$(Format-Count $failed 'image' 'images') failed verification: $(Format-Names $failed)." }
            if ($late.Count) { $notes += "$(Format-Count $late 'image has' 'images have') waited over 24 hours to be verified: $(Format-Names $late)." }
            # Eight days lets a weekly backup pass.
            if ($folder.newest -and $folder.newest -lt $utc.AddDays(-8)) { $notes += "No new image has arrived since $(Format-Day ([datetime]$folder.newest).Add($now - $utc))." }
            $result = $(if ($failed.Count) { 'failed' } elseif ($notes.Count) { 'warning' } else { 'success' })
            if (-not $notes.Count) {
                $notes += $(if ($waiting.Count) { "$($folder.images - $waiting.Count) verified, $($waiting.Count) waiting to be verified." } else { "Every image is verified ($($folder.images))." })
            }
            Add-Job "verify|$($folder.path)".ToLowerInvariant() "Verify $($folder.name)" 'Verification' $result ($notes -join ' ')
        }

        $targets = @(foreach ($item in Read-Rows 'SELECT [Index], [Path] FROM TargetPaths') {
            # HeadStart Restore (hsr) isn't replication.
            $queue = $tables | Where-Object { $_ -match "^([a-z]+|s3)$($item.Index)Queue`$" -and $_ -notlike 'hsr*' } | Select-Object -First 1
            if (-not $queue) { continue }
            $sent = $queue -replace 'Queue$', 'Sent'
            try {
                $queued = @(Read-Rows "SELECT SetGuid, MAX(CreateTime) AS LastCreated FROM [$queue] GROUP BY SetGuid")
                $copied = @(Read-Rows "SELECT SetGuid, MAX(CreateTime) AS LastCreated, MAX(Sent) AS LastSent FROM [$sent] GROUP BY SetGuid")
                # A current job has queued or sent its folder's newer images. A target that was replaced stopped doing
                # both, however much is left in its queue. 35 days allows for a job that only sends monthly images.
                $folder = $folders | Where-Object { $_.path -ne $item.Path } | Where-Object {
                    $sets = $_.sets
                    $newest = Get-Newest @($queued + $copied | Where-Object { $sets -contains [string]$_.SetGuid } | ForEach-Object { $_.LastCreated })
                    $reference = $(if ($_.verified) { $_.verified } else { $_.newest })
                    $newest -and $reference -and $newest -ge ([datetime]$reference).AddDays(-35)
                } | Select-Object -First 1
                if (-not $folder) { continue }
                @{ path = Get-Place $item.Path; kind = $queue -replace "$($item.Index)Queue`$", ''; folder = $folder.name
                   sent = Get-Newest @($copied | ForEach-Object { $_.LastSent }); queue = @(Read-Rows "SELECT [Name], CreateTime FROM [$queue]") }
            } catch { Add-Problem $item.Path $_ }
        })
        foreach ($target in $targets) {
            $target.place = @($target.path -split '[\\/]')[0]
        }
        foreach ($target in $targets) {
            $same = @($targets | Where-Object { $_.folder -eq $target.folder -and $_.place -eq $target.place }).Count -gt 1
            $place = $(if ($same) { $target.path } else { $target.place })
            $late = @($target.queue | Where-Object { $_.CreateTime -and $_.CreateTime -lt $utc.AddHours(-24) })
            $last = $(if ($target.sent) { "since $(Format-Day $target.sent)" } else { 'yet' })
            if (-not $late.Count) {
                $result = 'success'
                $detail = $(if ($target.queue.Count) { "$(Format-Count $target.queue 'image is' 'images are') waiting, none for over 24 hours." } else { 'Every image is copied.' })
                if ($target.sent) { $detail += " The last one was sent on $(Format-Day $target.sent)." }
            } elseif ($target.sent -and $target.sent -ge $now.AddHours(-24)) {
                $result = ''  # Behind, but still sending.
                $detail = ''
            } else {
                $result = 'failed'
                $detail = "$(Format-Count $late 'image has' 'images have') waited over 24 hours to be copied: $(Format-Names $late). Nothing was sent $last."
            }
            $type = $(if ($kinds[$target.kind]) { $kinds[$target.kind] } else { 'Replication' })
            Add-Job "replicate|$($target.kind)|$($target.path)".ToLowerInvariant() "Replicate $($target.folder) to $place" $type $result $detail
        }
    } catch { $answer.problem = [string]$_.Exception.Message; $answer.lists_all = $false }
    finally { try { $db.Close() } catch { $null = $_ } }
    $answer.jobs = $jobs.ToArray()
    '##imagemanager=' + [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes((ConvertTo-Json -InputObject $answer -Depth 6 -Compress)))
}

$imageManager = Get-Service -ErrorAction SilentlyContinue | Where-Object { $_.Name -match 'ImageManager' -or $_.DisplayName -match '(StorageCraft|ShadowControl|ShadowProtect|Arcserve).*ImageManager' } | Select-Object -First 1
if ($imageManager) {
    Read-Product 'imagemanager' $true {
        param($product)
        # Its database stops changing with the service, and would look healthy for days.
        if ([string]$imageManager.Status -ne 'Running') { throw 'The ImageManager service is stopped, so images are not being verified or replicated.' }
        $key = "HKLM:\SYSTEM\CurrentControlSet\Services\$($imageManager.Name)"
        $program = [string](Get-ItemProperty -LiteralPath $key -Name ImagePath -ErrorAction SilentlyContinue).ImagePath
        $places = @($(if ($program -match '^"?(.+)\\[^\\]+\.exe') { $Matches[1] }), "${env:ProgramFiles(x86)}\StorageCraft\ImageManager", "$env:ProgramFiles\StorageCraft\ImageManager")
        $database = $places | Where-Object { $_ } | ForEach-Object { "$_\ImageManager.mdb" } | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
        if (-not $database) { throw "ImageManager's database wasn't found." }
        $powershell32 = "$env:windir\SysWOW64\WindowsPowerShell\v1.0\powershell.exe"
        if ([IntPtr]::Size -eq 8 -and (Test-Path -LiteralPath $powershell32)) {
            # Written directly to stdout so the long line is never wrapped.
            $command = "`$database = '$($database -replace "'", "''")'; [Console]::Out.WriteLine((& {$imageManagerReader}))"
            $encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($command))
            $output = & $powershell32 -NoProfile -NonInteractive -ExecutionPolicy Bypass -OutputFormat Text -EncodedCommand $encoded 2>$null
        } else { $output = & $imageManagerReader }
        $answer = Read-Answer $output '##imagemanager=' 'ImageManager'
        $product.lists_all = [bool]$answer.lists_all
        foreach ($job in @($answer.jobs)) { if ($job) { $jobs.Add($job) } }
        if ($answer.problem) { throw $answer.problem }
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
