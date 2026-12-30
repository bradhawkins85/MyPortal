# MyPortal built-in scan: BitLocker drives and their recovery keys.
# Keys MyPortal already has (their IDs are in MYPORTAL_KNOWN_KEYS) are not read.
# The result is one line of compressed JSON that MyPortal removes from the run's
# output before it is stored. Nothing here may print a key.
$ErrorActionPreference = 'Stop'
$known = @(([string]$env:MYPORTAL_KNOWN_KEYS).ToUpperInvariant() -split ',' | Where-Object { $_ })
$errors = New-Object System.Collections.Generic.List[string]
$drives = New-Object System.Collections.Generic.List[object]
$supported = $true

function Invoke-Volume($Volume, [string]$Method, [hashtable]$Arguments = @{}) {
    $answer = Invoke-CimMethod -InputObject $Volume -MethodName $Method -Arguments $Arguments
    if ($answer.ReturnValue -ne 0) { throw ('{0} failed (0x{1:X8})' -f $Method, [uint32]$answer.ReturnValue) }
    $answer
}

$volumes = @()
try {
    $volumes = @(Get-CimInstance -Namespace 'root\cimv2\Security\MicrosoftVolumeEncryption' -ClassName Win32_EncryptableVolume)
} catch {
    # Windows Server has this class only when the BitLocker feature is installed.
    if ([string]$_.Exception.NativeErrorCode -in @('InvalidNamespace', 'InvalidClass')) { $supported = $false }
    else { $errors.Add("drives: $($_.Exception.Message)") }
}

foreach ($volume in $volumes) {
    $name = [string]$volume.DriveLetter
    try {
        $removable = $volume.VolumeType -eq 2
        $state = 'locked'
        if ((Invoke-Volume $volume 'GetLockStatus').LockStatus -eq 0) {
            $state = switch ((Invoke-Volume $volume 'GetConversionStatus').ConversionStatus) {
                0 { 'off' } 1 { 'on' } 2 { 'encrypting' } 3 { 'decrypting' } 4 { 'encrypting' } 5 { 'decrypting' } default { 'unknown' }
            }
        }
        # USB sticks and hidden partitions are only of interest when encrypted.
        if ($state -eq 'off' -and ($removable -or -not $name)) { continue }
        $keys = @()
        if ($state -ne 'off') {
            # Type 3 is a recovery password: the 48-digit recovery key.
            foreach ($id in @((Invoke-Volume $volume 'GetKeyProtectors' @{ KeyProtectorType = [uint32]3 }).VolumeKeyProtectorID)) {
                if (-not $id) { continue }
                $key = @{ id = $id.Trim('{}').ToUpperInvariant() }
                if ($known -notcontains $key.id -and $state -ne 'locked') {
                    try { $key.key = (Invoke-Volume $volume 'GetKeyProtectorNumericalPassword' @{ VolumeKeyProtectorID = $id }).NumericalPassword }
                    catch { $errors.Add("${name} key: $($_.Exception.Message)") }
                }
                $keys += $key
            }
        }
        $drives.Add(@{
            name = $name; state = $state; system = ($volume.VolumeType -eq 0); removable = $removable
            protected = ($volume.ProtectionStatus -eq 1); keys = @($keys)
        })
    } catch { $errors.Add("${name} $($_.Exception.Message)") }
}

$json = ConvertTo-Json -InputObject @{ supported = $supported; drives = $drives.ToArray(); errors = $errors.ToArray() } -Depth 5 -Compress
$bytes = [Text.Encoding]::UTF8.GetBytes($json)
$buffer = New-Object IO.MemoryStream
$gzip = New-Object IO.Compression.GZipStream($buffer, [IO.Compression.CompressionMode]::Compress)
$gzip.Write($bytes, 0, $bytes.Length)
$gzip.Dispose()
# Written directly to stdout so PowerShell's formatting never wraps the long line.
[Console]::Out.WriteLine('##myportal-recovery-keys=' + [Convert]::ToBase64String($buffer.ToArray()))
[Console]::Out.Flush()
Write-Output "Drives checked: $($drives.Count)"
foreach ($problem in $errors) { Write-Output "BitLocker scan: $problem" }
if (-not $drives.Count -and $errors.Count) { exit 1 }
