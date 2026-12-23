# Runs as LocalSystem through the existing RMM runner. All policy data is JSON, never executable text.
$ErrorActionPreference = 'Stop'
$plan = $env:MYPORTAL_PATCH_PLAN | ConvertFrom-Json
$mutex = New-Object Threading.Mutex($false, 'Global\MyPortalPatchManagement')
if (-not $mutex.WaitOne(0)) { throw 'Another patch operation is running.' }
$failed = $false
$rebootRequired = $false
$featureInstaller = $null
$featureStep = $null
# Leave time to report within the 4-hour feature or 2-hour standard job timeout.
$idleDeadline = (Get-Date).AddMinutes($(if ($plan.feature_upgrade) { 220 } else { 100 }))
# The job's timeout already includes the time the policies' own scripts may take.
if ($plan.script_seconds) { $idleDeadline = $idleDeadline.AddSeconds([int]$plan.script_seconds) }
$policyScripts = @()
$scriptFailed = $false
$holdForScript = $false
function Complete-PolicyScripts([string]$result) {
    # Runs each post script once, whether patching finished or stopped with an error.
    $scripts = $script:policyScripts
    $script:policyScripts = @()
    $variables = @{ MYPORTAL_PATCH_PHASE = 'post'; MYPORTAL_PATCH_RESULT = $result
        MYPORTAL_PATCH_REBOOT_REQUIRED = ([string][bool]$script:rebootRequired).ToLowerInvariant() }
    Invoke-MyPortalPatchScripts 'post' $scripts $variables $idleDeadline.AddMinutes(10)
    if ($script:patchScriptFailures.Count -gt 0) { $script:scriptFailed = $true; $script:holdForScript = $true }
}
function Pending-Reboot {
    return (Test-Path 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Component Based Servicing\RebootPending') -or
        (Test-Path 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\WindowsUpdate\Auto Update\RebootRequired') -or
        [bool](Get-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Control\Session Manager' -Name PendingFileRenameOperations -ErrorAction SilentlyContinue)
}
function Wait-WindowsUpdateIdle([datetime]$deadline) {
    # Install() can return while Windows Update, for this job or its own automatic
    # updates, is still installing. A restart then interrupts the installation.
    # Messages go straight to stdout: Write-Output here would become part of the
    # return value, and @(message, $false) is truthy, so the restart went ahead.
    $waiting = $false
    while ($true) {
        try { $busy = [bool](New-Object -ComObject Microsoft.Update.Installer).IsBusy }
        catch { [Console]::Out.WriteLine("Could not check whether Windows Update is installing: $_"); return $false }
        if (-not $busy) { return $true }
        if ((Get-Date) -ge $deadline) { return $false }
        if (-not $waiting) { [Console]::Out.WriteLine('Waiting for Windows Update to finish installing before restarting.'); $waiting = $true }
        Start-Sleep -Seconds 15
    }
}
function Get-PatchRebootHold($reboot) {
    if ($reboot.reboot_mode -notin @('always', 'no_users')) { return 'The policy leaves restarts to users.' }
    # Check the entire warning countdown, including overnight active hours.
    if (-not $reboot.immediate) {
        $start = [int]$reboot.active_start
        $end = [int]$reboot.active_end
        $delay = [int]$reboot.reboot_delay_minutes
        $now = Get-Date
        for ($i = 0; $i -le $delay; $i++) {
            $hour = $now.AddMinutes($i).Hour
            $active = if ($start -lt $end) { $hour -ge $start -and $hour -lt $end }
                else { $hour -ge $start -or $hour -lt $end }
            if ($active) { return 'The restart warning or restart would fall within active hours.' }
        }
    }
    if ($reboot.reboot_mode -eq 'no_users') {
        # WTS includes disconnected RDP sessions. A query failure prevents reboot.
        if (-not ('PatchSessions' -as [type])) {
            Add-Type @'
using System;
using System.Runtime.InteropServices;
public class PatchSessions {
    [StructLayout(LayoutKind.Sequential)] public struct Session { public int Id; public IntPtr Name; public int State; }
    [DllImport("wtsapi32.dll")] static extern bool WTSEnumerateSessions(IntPtr server, int reserved, int version, out IntPtr data, out int count);
    [DllImport("wtsapi32.dll")] static extern bool WTSQuerySessionInformation(IntPtr server, int id, int info, out IntPtr data, out int bytes);
    [DllImport("wtsapi32.dll")] static extern void WTSFreeMemory(IntPtr data);
    public static bool HasUsers() {
        IntPtr data; int count;
        if (!WTSEnumerateSessions(IntPtr.Zero, 0, 1, out data, out count)) throw new Exception("Cannot enumerate sessions");
        try {
            int size = Marshal.SizeOf(typeof(Session));
            for (int i = 0; i < count; i++) {
                var s = (Session)Marshal.PtrToStructure(IntPtr.Add(data, i * size), typeof(Session));
                IntPtr user; int bytes;
                if (!WTSQuerySessionInformation(IntPtr.Zero, s.Id, 5, out user, out bytes)) throw new Exception("Cannot query session");
                try { if (!String.IsNullOrEmpty(Marshal.PtrToStringAnsi(user))) return true; }
                finally { WTSFreeMemory(user); }
            }
            return false;
        } finally { WTSFreeMemory(data); }
    }
}
'@
        }
        if ([PatchSessions]::HasUsers()) { return 'A user session exists.' }
    }
}
function Compare-Version($installed, $latest) {
    # Normalize dotted numeric versions, padding components; unknown vendor formats fail closed.
    $installed = ([string]$installed).Trim(); $latest = ([string]$latest).Trim()
    if ($installed -notmatch '^v?\d+(\.\d+)*$' -or $latest -notmatch '^v?\d+(\.\d+)*$') {
        throw "Cannot safely compare installed version '$installed' with '$latest'."
    }
    $a = @($installed.TrimStart([char[]]'vV').Split('.')); $b = @($latest.TrimStart([char[]]'vV').Split('.'))
    for ($i = 0; $i -lt [Math]::Max($a.Count, $b.Count); $i++) {
        $av = if ($i -lt $a.Count) { [decimal]$a[$i] } else { 0 }
        $bv = if ($i -lt $b.Count) { [decimal]$b[$i] } else { 0 }
        if ($av -lt $bv) { return -1 }; if ($av -gt $bv) { return 1 }
    }
    return 0
}
function Install-PatchUpdates($session, $updates, [switch]$feature) {
    # Throws when any update fails; a partial installation still records its restart need.
    $downloader = $session.CreateUpdateDownloader(); $downloader.Updates = $updates
    $download = $downloader.Download()
    if ($download.ResultCode -ne 2) { throw "Windows Update download failed: $($download.ResultCode)" }
    $installer = $session.CreateUpdateInstaller(); $installer.Updates = $updates
    $installer.AllowSourcePrompts = $false
    if ($feature) {
        $hold = Get-PatchRebootHold $plan.reboot
        if ($hold) { Write-Output "Feature installation deferred after download: $hold"; return }
        Initialize-MyPortalFeatureCommit
        $update = $updates.Item(0)
        $script:pendingFeature = [pscustomobject]@{
            boot = Get-MyPortalFeatureBootId
            target = $plan.feature_upgrade.target
            id = [string]$update.Identity.UpdateID
            revision = [int]$update.Identity.RevisionNumber
            kbs = @($update.KBArticleIDs)
            title = [string]$update.Title
            stage = 'staging'
        }
        Save-MyPortalPendingFeature $script:pendingFeature
    }
    $result = $installer.Install()
    if ($result.RebootRequired) { $script:rebootRequired = $true }
    for ($i = 0; $i -lt $updates.Count; $i++) {
        $detail = $result.GetUpdateResult($i)
        Write-Output "$($updates.Item($i).Title): result=$($detail.ResultCode), HRESULT=$($detail.HResult)"
    }
    if ($result.ResultCode -ne 2) { throw "Windows Update installation failed or partially succeeded: $($result.ResultCode)" }
    if ($feature) {
        if ($result.RebootRequired) {
            $script:featureInstaller = $installer
            $script:pendingFeature.stage = 'staged'
            Save-MyPortalPendingFeature $script:pendingFeature
            Write-Output 'Feature update staged. The installed release will be checked again after restart.'
        } else {
            Clear-MyPortalPendingFeature
            $script:pendingFeature = $null
            Write-Output 'Feature installation completed without requesting a restart. The next run will verify the installed release.'
        }
    }
}
function Choco-Output([string[]]$arguments) {
    $output = @(& $script:choco @arguments 2>&1)
    if ($LASTEXITCODE -ne 0) { throw "Chocolatey failed ($LASTEXITCODE)." }
    return $output
}
function Latest-ChocolateyVersion([string]$id) {
    # Search each source separately so a newer community version cannot override
    # a package in a preferred company feed.
    foreach ($source in @($plan.sources | Where-Object { $_.enabled } | Sort-Object { [int]$_.priority })) {
        $rows = @(Choco-Output @('search', $id, '--exact', '--limit-output', "--source=$($source.name)"))
        $matchingRows = @($rows | Where-Object { "$_" -match "^$([regex]::Escape($id))\|" })
        if ($matchingRows.Count -gt 1) { throw "No unique stable Chocolatey version for $id in $($source.name)." }
        if ($matchingRows.Count -eq 1) { return ([string]$matchingRows[0]).Split('|')[1] }
    }
    throw "No stable Chocolatey version for $id in the enabled sources."
}
function Run-ChocolateyPackage([string[]]$arguments) {
    Write-Output "Chocolatey: $($arguments -join ' ')"
    & $script:choco @arguments | ForEach-Object { Write-Output $_ }
    $code = $LASTEXITCODE
    if ($code -in @(1641, 3010)) { $script:rebootRequired = $true }
    elseif ($code -ne 0) { throw "Chocolatey returned $code for $($arguments[1])." }
}
function Adopt-ChocolateyPackage([string]$id, [string]$version, $app) {
    # Register an existing install with Chocolatey at its own version, skipping the
    # package scripts so the installer does not run. Sets $script:chocoAdopted to
    # $false when that version is not available, so the caller can fall back.
    $script:chocoAdopted = $false
    if ($version -notmatch '^[0-9][0-9A-Za-z.+-]{0,63}$') { return }
    Write-Output "$id $version is installed but not managed by Chocolatey; adopting it into Chocolatey."
    $arguments = @('install', $id, '--force', '--skip-automation-scripts', '--yes', '--no-progress',
        '--use-package-exit-codes', '--ignore-detected-reboot', "--version=$version")
    if ($app.ignore_checksums -eq $true) { $arguments += '--ignore-checksums' }
    Write-Output "Chocolatey: $($arguments -join ' ')"
    & $script:choco @arguments | ForEach-Object { Write-Output $_ }
    if ($LASTEXITCODE -eq 0) { $script:chocoAdopted = $true }
    else { Write-Output "Chocolatey has no $id $version package to adopt ($LASTEXITCODE)." }
}
try {
    $pendingFeature = Get-MyPortalPendingFeature
    if (@($plan.apps).Count -gt 0) {
        if ($null -eq $plan.sources) { throw 'Company Chocolatey sources are missing.' }
        Sync-ChocolateySources @($plan.sources)
        if ($plan.manual_apps.mode -ne 'uninstall' -and @($plan.sources | Where-Object { $_.enabled }).Count -eq 0) {
            throw 'No Chocolatey sources are enabled.'
        }
    }
    # Only actions a technician started from an asset skip the reboot gate for the whole run:
    # chosen Windows updates and one-click upgrades always do, and pushed app actions
    # unless the option is unticked. Otherwise the restart they asked for would run
    # without installing anything. Missing options on older queued app jobs use the
    # same default as the UI.
    $ignorePendingReboots = [bool]$plan.manual_windows -or [bool]$plan.manual_upgrade -or
        ($plan.manual_apps -and $plan.manual_apps.ignore_pending_reboots -ne $false)
    $pendingReboot = Pending-Reboot
    if ($pendingFeature -and -not $pendingReboot -and $pendingFeature.stage -eq 'staging') {
        # A cancelled or failed install may never have staged the update.
        if (Wait-WindowsUpdateIdle $idleDeadline) {
            $featureInstaller = Get-MyPortalPendingFeatureInstaller $pendingFeature
            if (-not $featureInstaller) { Clear-MyPortalPendingFeature; $pendingFeature = $null }
        }
    }
    if ($pendingFeature) { $pendingReboot = $true; $ignorePendingReboots = $false }
    if ($pendingReboot) { $rebootRequired = $true }
    # Scheduled application policies may opt out of the gate individually; Windows
    # updates and other apps in the same run still wait for the restart. A staged
    # feature update always holds every change until its restart completes.
    # Microsoft Store apps never need a restart, so only a feature update holds them.
    $storeApps = @($plan.store_apps | Where-Object { $_ })
    $gateClosed = $pendingReboot -and -not $ignorePendingReboots
    $appsPastGate = $gateClosed -and -not $pendingFeature -and -not $plan.manual_apps -and
        (@($plan.apps | Where-Object { $_.ignore_pending_reboots -eq $true }).Count -gt 0 -or $storeApps.Count -gt 0)
    if ($gateClosed -and -not $appsPastGate) {
        if ($pendingFeature) { Write-Output "Installation deferred while the staged feature update awaits a restart: $($pendingFeature.title)" }
        else { Write-Output 'Installation deferred: a restart is already pending.' }
    } else {
        if ($gateClosed) { Write-Output 'A restart is already pending: only Microsoft Store apps and applications set to ignore pending reboots will be patched.' }
        elseif ($pendingReboot) { Write-Output 'Proceeding despite a pending restart as requested.' }
        # Policies whose updates all wait for the restart keep their scripts for the next run too.
        $policyScripts = @(Get-MyPortalPatchScripts | Where-Object {
            $item = $_
            -not $gateClosed -or $item.kind -eq 'store' -or
                @($plan.apps | Where-Object { $item.kind -eq 'chocolatey' -and $_.package_id -eq $item.package_id -and
                    $_.ignore_pending_reboots -eq $true }).Count -gt 0
        })
        if ($policyScripts.Count -gt 0) {
            Invoke-MyPortalPatchScripts 'pre' $policyScripts @{ MYPORTAL_PATCH_PHASE = 'pre' } $idleDeadline
            foreach ($item in $script:patchScriptFailures) {
                $scriptFailed = $true
                if ($item.on_failure -eq 'continue') { Write-Output "Patching $($item.policy) anyway, as the policy allows."; continue }
                Write-Output "Skipped the updates of $($item.policy) because its pre-patch script failed."
                $holdForScript = $true
                switch ($item.kind) {
                    'windows' { $plan.windows = $null }
                    'chocolatey' { $plan.apps = @($plan.apps | Where-Object { $_.package_id -ne $item.package_id }) }
                    'store' { $storeApps = @($storeApps | Where-Object { $_.package_id -ne $item.package_id }) }
                }
            }
        }
        if ($plan.windows -and -not $gateClosed) {
            try {
                $session = New-Object -ComObject Microsoft.Update.Session
                $session.ClientApplicationID = 'MyPortal Patch Management'
                $searcher = $session.CreateUpdateSearcher()
                # Driver updates are only searched for when the policy installs them.
                $includeDrivers = @($plan.windows.categories) -contains 'Drivers'
                $typeFilter = if ($includeDrivers) { '' } else { " and Type='Software'" }
                if ($plan.feature_upgrade) {
                    # Include optional and hidden offers for route selection. Hidden
                    # and optional quality updates are still excluded from policy installs.
                    $found = Search-MyPortalFeatureOffers $searcher "IsInstalled=0$typeFilter"
                } else { $found = $searcher.Search("IsInstalled=0 and IsHidden=0$typeFilter") }
                $updates = New-Object -ComObject Microsoft.Update.UpdateColl
                $cutoff = (Get-Date).ToUniversalTime().AddDays(-[int]$plan.windows.deferral_days)
                # Stable category IDs avoid localized Windows category names.
                $ids = @{
                    'Security Updates' = '0fa1201d-4330-4fa8-8ae9-b877473b6441'
                    'Critical Updates' = 'e6cf1350-c01b-414d-a61f-263d14d133b4'
                    'Update Rollups' = '28bc880e-0592-4cbf-8f95-c79b17911d5f'
                    'Updates' = 'cd5ffd1e-e932-4e3a-bf74-18bf0b1bbd83'
                    'Definition Updates' = 'e0789628-ce08-4437-be74-2495b842f43b'
                    'Drivers' = 'ebfc1fc5-71a4-4f7b-9aca-3b9a503104a0'
                }
                $allowed = @($plan.windows.categories | ForEach-Object { $ids[$_] })
                $blocks = Get-MyPortalUpdateBlocks
                if ($plan.feature_upgrade) {
                    if ($found.ResultCode -ne 2) { throw "Could not verify feature update offers (search result $($found.ResultCode))." }
                    $step = Get-MyPortalFeatureStep $plan.feature_upgrade (Get-MyPortalWindowsRelease) $found.Updates $blocks $cutoff
                    if ($step.feature) {
                        $hold = Get-PatchRebootHold $plan.reboot
                        if ($hold) { $step = @{ message = "Feature installation deferred because a policy restart is unavailable: $hold" } }
                    }
                    Write-Output "Windows feature target $($plan.feature_upgrade.target) - $($step.message)"
                    if ($step.update) {
                        if ($step.feature) { $featureStep = $step.update; $featureSession = $session }
                        else {
                            if (-not $step.update.EulaAccepted) { $step.update.AcceptEula() }
                            [void]$updates.Add($step.update)
                        }
                    }
                }
                if (-not $featureStep -and $updates.Count -eq 0) {
                    foreach ($update in $found.Updates) {
                        if (Test-MyPortalUpdateBlocked $update $blocks) { Write-Output "Blocked in MyPortal, skipped: $($update.Title)"; continue }
                        if ($update.IsHidden -or $update.DeploymentAction -eq 4 -or
                            (Test-MyPortalFeatureUpdate $update $myPortalFeatureReleases)) { continue }
                        # Driver offers (update type 2) do not always carry the Drivers classification.
                        $match = @($update.Categories | Where-Object { $allowed -contains $_.CategoryID }).Count -gt 0 -or
                            ($includeDrivers -and [int]$update.Type -eq 2)
                        # Driver offers report CanRequestUserInput, yet install unattended.
                        if ($match -and $update.LastDeploymentChangeTime.ToUniversalTime() -le $cutoff -and
                            (-not $update.InstallationBehavior.CanRequestUserInput -or [int]$update.Type -eq 2)) {
                            if (-not $update.EulaAccepted) { $update.AcceptEula() }
                            [void]$updates.Add($update)
                            Write-Output "Windows Update: $($update.Title)"
                        }
                    }
                    if ($updates.Count -eq 0) { Write-Output 'No applicable Windows quality updates.' }
                }
                if ($updates.Count -gt 0) { Install-PatchUpdates $session $updates }
            } catch { $failed = $true; Write-Output "Windows Update error: $_" }
        }
        if ($plan.manual_windows) {
            # A technician chose these updates on the asset page; categories and deferral do not apply.
            try {
                $wanted = @($plan.manual_windows.update_ids | ForEach-Object { ([string]$_).ToLowerInvariant() })
                $session = New-Object -ComObject Microsoft.Update.Session
                $session.ClientApplicationID = 'MyPortal Patch Management'
                # A technician may choose an update someone hid on the device; blocked ones are never installed.
                # Drivers are included so a technician can install a driver update listed on the asset page.
                $found = $session.CreateUpdateSearcher().Search("IsInstalled=0")
                $updates = New-Object -ComObject Microsoft.Update.UpdateColl
                $blocks = Get-MyPortalUpdateBlocks
                foreach ($update in $found.Updates) {
                    if ($wanted -notcontains ([string]$update.Identity.UpdateID).ToLowerInvariant()) { continue }
                    if (Test-MyPortalUpdateBlocked $update $blocks) { Write-Output "Blocked in MyPortal, skipped: $($update.Title)"; continue }
                    if ($update.InstallationBehavior.CanRequestUserInput -and [int]$update.Type -ne 2) {
                        Write-Output "Skipped, needs someone at the device: $($update.Title)"; continue
                    }
                    if ($update.IsHidden) { $update.IsHidden = $false }
                    if (-not $update.EulaAccepted) { $update.AcceptEula() }
                    [void]$updates.Add($update)
                    Write-Output "Windows Update: $($update.Title)"
                }
                if ($updates.Count -lt $wanted.Count) {
                    Write-Output "$($wanted.Count - $updates.Count) selected update(s) are no longer needed or cannot install unattended."
                }
                if ($updates.Count -gt 0) { Install-PatchUpdates $session $updates }
                else { Write-Output 'None of the selected updates can be installed.' }
            } catch { $failed = $true; Write-Output "Windows Update error: $_" }
        }
        if (@($plan.apps).Count -gt 0) {
            # Sync-ChocolateySources already installed/resolved Chocolatey and
            # verified company policy. Reuse that executable even with stale PATH.
            $chocoVersion = @(Choco-Output @('--version'))[-1]
            $listArgs = @('list', '--limit-output')
            if ([int]($chocoVersion.Split('.')[0]) -lt 2) { $listArgs += '--local-only' }
            $local = @(Choco-Output $listArgs)
            $installedApps = @(Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\*',
                'HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\*' -ErrorAction SilentlyContinue)
            foreach ($app in $plan.apps) {
                try {
                    $id = [string]$app.package_id
                    if ($id -notmatch '^[a-z0-9][a-z0-9._-]{0,127}$') { throw 'Invalid package ID.' }
                    if ($plan.manual_apps) {
                        $mode = [string]$plan.manual_apps.mode
                        if ($mode -notin @('install', 'upgrade', 'uninstall')) { throw 'Invalid Chocolatey action.' }
                        $chocoArgs = @($mode, $id, '--yes', '--no-progress', '--use-package-exit-codes')
                        if ($plan.manual_apps.force) { $chocoArgs += '--force' }
                        if ($ignorePendingReboots) { $chocoArgs += '--ignore-detected-reboot' }
                        if ($mode -eq 'upgrade') { $chocoArgs += '--fail-on-not-installed' }
                        if ($mode -ne 'uninstall') {
                            # Only install and upgrade download installers to verify.
                            if ($plan.manual_apps.ignore_checksums -eq $true) { $chocoArgs += '--ignore-checksums' }
                            $pinned = [string]$plan.manual_apps.version
                            if ($pinned) {
                                # A technician chose this version, which may be older than the installed one.
                                if ($pinned -notmatch '^[0-9][0-9A-Za-z.+-]{0,63}$') { throw 'Invalid Chocolatey version.' }
                                $chocoArgs += @("--version=$pinned", '--allow-downgrade')
                                if ($pinned.Contains('-')) { $chocoArgs += '--prerelease' }
                            } else {
                                $latest = Latest-ChocolateyVersion $id
                                $chocoArgs += "--version=$latest"
                            }
                        }
                        # Uninstall uses local package metadata; it must still
                        # work when a package has been removed from the feeds.
                        Run-ChocolateyPackage $chocoArgs
                        continue
                    }
                    if ($gateClosed -and $app.ignore_pending_reboots -ne $true) {
                        Write-Output "$id deferred: a restart is already pending."; continue
                    }
                    $latest = Latest-ChocolateyVersion $id
                    $managed = @($local | Where-Object { "$_" -match "^$([regex]::Escape($id))\|" })
                    $chocoArgs = @('--yes', '--no-progress', '--use-package-exit-codes', '--ignore-detected-reboot',
                        "--version=$latest")
                    if ($app.ignore_checksums -eq $true) { $chocoArgs += '--ignore-checksums' }
                    # Without an installed name only apps Chocolatey already manages are patched.
                    $external = @($installedApps | Where-Object {
                        $installedName = [string]$_.DisplayName
                        [string]$app.display_name -ne '' -and $(switch ([string]$app.display_name_match) {
                            'starts_with' { $installedName.StartsWith([string]$app.display_name, [StringComparison]::OrdinalIgnoreCase) }
                            'contains' { $installedName.IndexOf([string]$app.display_name, [StringComparison]::OrdinalIgnoreCase) -ge 0 }
                            default { $installedName -ieq $app.display_name }
                        })
                    })
                    if ($external.Count -gt 1) { throw "Multiple installations match $($app.display_name); review before patching." }
                    if ($managed.Count -gt 1) { throw "Multiple Chocolatey entries match $id." }
                    $externalOrder = if ($external.Count -eq 1) { Compare-Version $external[0].DisplayVersion $latest } else { $null }
                    # Auto-updated binaries may be newer than Chocolatey's local metadata or catalog.
                    if ($managed.Count -eq 1 -and $null -ne $externalOrder -and $externalOrder -ge 0) {
                        Write-Output "$id is current ($($external[0].DisplayVersion))."; continue
                    }
                    $adopted = $false
                    if ($managed.Count -eq 0 -and $null -ne $externalOrder -and $externalOrder -lt 0) {
                        Adopt-ChocolateyPackage $id ([string]$external[0].DisplayVersion) $app
                        $adopted = $script:chocoAdopted
                    }
                    if ($managed.Count -eq 0 -and $null -ne $externalOrder -and $externalOrder -ge 0) {
                        # Adopt a current or newer unmanaged install into Chocolatey's database
                        # without running the package installer, so it is not reinstalled or downgraded.
                        Write-Output "$id $($external[0].DisplayVersion) is installed but not managed by Chocolatey; adopting it into Chocolatey."
                        $chocoArgs = @('install', $id, '--force', '--skip-automation-scripts') + $chocoArgs
                    } elseif ($adopted) {
                        # Adopted at the installed version; upgrade it like any managed app.
                        $chocoArgs = @('upgrade', $id) + $chocoArgs
                    } elseif ($managed.Count -eq 1) {
                        $version = ([string]$managed[0]).Split('|')[1]
                        if ((Compare-Version $version $latest) -ge 0) { Write-Output "$id is current ($version)."; continue }
                        $chocoArgs = @('upgrade', $id) + $chocoArgs
                    } else {
                        if ([string]$app.display_name -eq '') { Write-Output "$id is not managed by Chocolatey; skipped."; continue }
                        if ($external.Count -eq 0 -and -not $app.install_missing) { Write-Output "$id is not installed; skipped."; continue }
                        if ($external.Count -eq 1) { Write-Output "$id $($external[0].DisplayVersion) could not be adopted at its installed version; force installing $latest." }
                        $chocoArgs = @('install', $id, '--force') + $chocoArgs
                    }
                    Run-ChocolateyPackage $chocoArgs
                } catch { $failed = $true; Write-Output "Application patch error: $_" }
            }
        }
        if ($storeApps.Count -gt 0) {
            try {
                $storeDeadline = (Get-Date).AddMinutes(20)
                if ($storeDeadline -gt $idleDeadline) { $storeDeadline = $idleDeadline }
                Update-MyPortalStoreApps $storeApps $storeDeadline
            } catch { $failed = $true; Write-Output "Microsoft Store update error: $_" }
        }
        if ($featureStep) {
            try {
                $hold = Get-PatchRebootHold $plan.reboot
                if ($failed -or $rebootRequired -or (Pending-Reboot)) {
                    Write-Output 'Feature installation deferred until other patch operations have completed and any required restart has finished.'
                } elseif ($hold) {
                    Write-Output "Feature installation deferred because a policy restart is unavailable: $hold"
                } else {
                    $updates = New-Object -ComObject Microsoft.Update.UpdateColl
                    if (-not $featureStep.EulaAccepted) { $featureStep.AcceptEula() }
                    [void]$updates.Add($featureStep)
                    Install-PatchUpdates $featureSession $updates -feature
                }
            } catch { $failed = $true; Write-Output "Windows feature update error: $_" }
        }
    }
    $rebootRequired = $rebootRequired -or (Pending-Reboot)
    if ($policyScripts.Count -gt 0) {
        Complete-PolicyScripts $(if ($failed) { 'failed' } elseif ($holdForScript) { 'skipped' } else { 'success' })
        $rebootRequired = $rebootRequired -or (Pending-Reboot)
    }
    Write-Output "Reboot pending: $rebootRequired"
    if ($plan.windows -or $plan.manual_windows) {
        # Refresh the asset page's Windows updates list; a failed scan never fails the patch run.
        try { Send-MyPortalWindowsUpdateState } catch { Write-Output "Could not report Windows Update status: $_" }
    }
    if ($holdForScript -and $rebootRequired) {
        Write-Output 'Reboot deferred: a policy script failed. Reconsidered at the next policy run.'
    } elseif ($rebootRequired -and -not $failed -and $plan.reboot.reboot_mode -ne 'never') {
        $featureHold = Get-MyPortalPendingFeatureHold $pendingFeature $plan.feature_upgrade (Get-MyPortalUpdateBlocks)
        if ($featureHold) {
            Write-Output "Reboot deferred: $featureHold"
        } elseif (-not (Wait-WindowsUpdateIdle $idleDeadline)) {
            Write-Output 'Reboot deferred: Windows Update may still be installing. Reconsidered at the next policy run.'
        } else {
            $hold = Get-PatchRebootHold $plan.reboot
            if ($hold) { Write-Output "Reboot deferred by policy: $hold Reconsidered at the next policy run." }
            else {
                if ($pendingFeature) { Complete-MyPortalPendingFeature $pendingFeature $featureInstaller }
                $delay = [int]$plan.reboot.reboot_delay_minutes
                & shutdown.exe /r /t ($delay * 60) /d p:2:17 /c 'MyPortal: updates require a restart. Save your work.'
                if ($LASTEXITCODE -ne 0) { throw "Could not schedule restart ($LASTEXITCODE)." }
                Write-Output "Restart scheduled in $delay minutes."
            }
        }
    }
    if ($failed -or $scriptFailed) { exit 1 }
} finally {
    try { if ($policyScripts.Count -gt 0) { Complete-PolicyScripts 'failed' } }
    finally { $mutex.ReleaseMutex(); $mutex.Dispose() }
}
