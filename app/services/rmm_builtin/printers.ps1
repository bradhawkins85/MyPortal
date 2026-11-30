# MyPortal printer scan (app.services.rmm_printers).
# Runs through the RMM agent's script runner as the service account, so no
# agent update is needed. Lists the device's printers with Get-Printer, adds
# each signed-in user's own printer connections and default printer from
# their loaded registry hive, reads when each printer last printed from the
# Windows print history (turning that log on if it is off), and prints one
# ##myportal-printers= line of gzip-compressed, base64-encoded JSON.
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$errors = New-Object System.Collections.Generic.List[string]
$printers = [ordered]@{}

function Add-MyPortalPrinter([hashtable]$Printer) {
    $key = ([string]$Printer.name).ToLowerInvariant()
    if (-not $key) { return }
    if (-not $printers.Contains($key)) { $printers[$key] = $Printer }
}

try {
    $ports = @{}
    try {
        Get-PrinterPort -ErrorAction Stop | ForEach-Object { $ports[$_.Name] = $_.PrinterHostAddress }
    } catch { $errors.Add("ports: $($_.Exception.Message)") }
    if (Get-Command Get-Printer -ErrorAction SilentlyContinue) {
        Get-Printer -ErrorAction Stop | ForEach-Object {
            Add-MyPortalPrinter @{
                name = $_.Name; driver = $_.DriverName; port = $_.PortName; port_address = $ports[$_.PortName]
                type = [string]$_.Type; device_type = [string]$_.DeviceType; status = [string]$_.PrinterStatus
                job_count = $_.JobCount; shared = [bool]$_.Shared; share_name = $_.ShareName; published = [bool]$_.Published
                location = $_.Location; comment = $_.Comment; computer_name = $_.ComputerName
                users = @(); default_for = @()
            }
        }
    } else {
        $jobs = @{}
        Get-CimInstance Win32_PrintJob -ErrorAction SilentlyContinue | ForEach-Object {
            $printer = ($_.Name -split ',')[0]
            $jobs[$printer] = 1 + [int]$jobs[$printer]
        }
        Get-CimInstance Win32_Printer | ForEach-Object {
            Add-MyPortalPrinter @{
                name = $_.Name; driver = $_.DriverName; port = $_.PortName; port_address = $ports[$_.PortName]
                type = $(if ($_.Network) { 'Connection' } else { 'Local' }); device_type = 'Print'
                status = [string]$_.PrinterStatus; job_count = [int]$jobs[$_.Name]
                shared = [bool]$_.Shared; share_name = $_.ShareName
                published = [bool]$_.Published; location = $_.Location; comment = $_.Comment
                computer_name = $_.ServerName; users = @(); default_for = @()
            }
        }
    }
} catch { $errors.Add("printers: $($_.Exception.Message)") }

# Per-user printer connections and default printers of signed-in users.
try {
    Get-ChildItem 'Registry::HKEY_USERS' -ErrorAction Stop |
        Where-Object { $_.PSChildName -match '^S-1-5-21-[\d-]+$' } | ForEach-Object {
            $sid = $_.PSChildName
            try {
                $user = (New-Object Security.Principal.SecurityIdentifier($sid)).Translate([Security.Principal.NTAccount]).Value
            } catch { $user = $sid }
            $hive = "Registry::HKEY_USERS\$sid"
            Get-ChildItem "$hive\Printers\Connections" -ErrorAction SilentlyContinue | ForEach-Object {
                # ",,server,printer" is \\server\printer
                $parts = $_.PSChildName -split ','
                if ($parts.Count -ge 4) {
                    $name = '\\' + $parts[2] + '\' + (($parts[3..($parts.Count - 1)]) -join ',')
                    $key = $name.ToLowerInvariant()
                    if (-not $printers.Contains($key)) {
                        $printers[$key] = @{ name = $name; type = 'Connection'; device_type = 'Print'
                                             computer_name = $parts[2]; users = @(); default_for = @() }
                    }
                    $printers[$key].users += $user
                }
            }
            $device = (Get-ItemProperty "$hive\Software\Microsoft\Windows NT\CurrentVersion\Windows" -Name Device -ErrorAction SilentlyContinue).Device
            if ($device) {
                $name = ($device -split ',')[0]
                $key = $name.ToLowerInvariant()
                if ($printers.Contains($key)) { $printers[$key].default_for += $user }
            }
        }
} catch { $errors.Add("users: $($_.Exception.Message)") }

# When each printer last printed a document, and who printed it, from Windows'
# print history (event 307 in the PrintService Operational log, newest first).
# Windows leaves that log off by default, so the scan turns it on; Last used
# then fills in as people print.
$printHistory = 'unavailable'
try {
    $logName = 'Microsoft-Windows-PrintService/Operational'
    $log = Get-WinEvent -ListLog $logName -ErrorAction Stop
    if ($log.IsEnabled) { $printHistory = 'on' } else {
        $log.IsEnabled = $true
        $log.SaveChanges()
        $printHistory = 'turned_on'
    }
    $lastUsed = @{}
    Get-WinEvent -FilterHashtable @{ LogName = $logName; Id = 307 } -MaxEvents 5000 -ErrorAction SilentlyContinue |
        ForEach-Object {
            $data = ([xml]$_.ToXml()).Event.UserData.DocumentPrinted
            $key = ([string]$data.Param5).ToLowerInvariant()
            if ($key -and -not $lastUsed.ContainsKey($key)) {
                $lastUsed[$key] = @{ at = $_.TimeCreated.ToUniversalTime().ToString('o'); by = [string]$data.Param3 }
            }
        }
    foreach ($key in @($printers.Keys)) {
        # A print server connection can be logged by its share name alone.
        $short = ($key -split '\\')[-1]
        $use = if ($lastUsed.ContainsKey($key)) { $lastUsed[$key] } elseif ($key.StartsWith('\\')) { $lastUsed[$short] }
        if ($use) { $printers[$key].last_used = $use.at; $printers[$key].last_used_by = $use.by }
    }
} catch { $errors.Add("print history: $($_.Exception.Message)") }

$state = [ordered]@{
    scanned_at = (Get-Date).ToUniversalTime().ToString('o')
    print_history = $printHistory
    printers   = @($printers.Values)
    errors     = @($errors)
}
$json = ConvertTo-Json -InputObject $state -Depth 5 -Compress
$bytes = [Text.Encoding]::UTF8.GetBytes($json)
$buffer = New-Object IO.MemoryStream
$gzip = New-Object IO.Compression.GZipStream($buffer, [IO.Compression.CompressionMode]::Compress)
$gzip.Write($bytes, 0, $bytes.Length)
$gzip.Dispose()
# Written directly to stdout so PowerShell's formatting never wraps the long line.
[Console]::Out.WriteLine('##myportal-printers=' + [Convert]::ToBase64String($buffer.ToArray()))
[Console]::Out.Flush()
Write-Output "Printers found: $($printers.Count)"
foreach ($problem in $errors) { Write-Output "Printer scan: $problem" }
if (-not $printers.Count -and $errors.Count) { exit 1 }
