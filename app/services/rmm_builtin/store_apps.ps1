# Updates Microsoft Store apps for a patch policy. Runs as LocalSystem, where the
# Store app and winget's Store source are unavailable, so Windows itself is asked
# to scan the Store through its device management provider (the
# EnterpriseModernAppManagement CSP's UpdateScan). The scan covers every Store app
# on the device and works in the background, so installed versions are watched.
function Get-MyPortalStoreVersion([string]$family) {
    $versions = @(Get-AppxPackage -AllUsers | Where-Object {
        [string]$_.PackageFamilyName -ieq $family -and
        @($_.PackageUserInformation | Where-Object { [string]$_.InstallState -eq 'Installed' }).Count -gt 0
    } | ForEach-Object { [version][string]$_.Version } | Sort-Object -Descending)
    if ($versions.Count -gt 0) { return $versions[0] }
}
function Start-MyPortalStoreScan {
    $provider = Get-CimInstance -Namespace 'root\cimv2\mdm\dmmap' -ClassName 'MDM_EnterpriseModernAppManagement_AppManagement01'
    if (-not $provider) { throw 'Windows cannot update Microsoft Store apps on this device.' }
    $result = Invoke-CimMethod -InputObject $provider -MethodName UpdateScanMethod
    if ($null -ne $result.ReturnValue -and [int]$result.ReturnValue -ne 0) {
        throw "The Microsoft Store update scan could not start ($($result.ReturnValue))."
    }
}
function Update-MyPortalStoreApps($apps, [datetime]$deadline, [int]$pollSeconds = 15) {
    $waiting = @()
    foreach ($app in $apps) {
        $family = [string]$app.package_id
        if ($family -notmatch '^[A-Za-z0-9.-]{3,50}_[A-Za-z0-9]{13}$') { throw 'Invalid Microsoft Store package.' }
        $name = if ($app.display_name) { [string]$app.display_name } else { $family }
        $version = Get-MyPortalStoreVersion $family
        if ($version) { $waiting += [pscustomobject]@{ name = $name; family = $family; version = $version } }
        else { Write-Output "$name is not installed from the Microsoft Store; skipped." }
    }
    if ($waiting.Count -eq 0) { return }
    Write-Output "Microsoft Store: checking for updates to $(($waiting | ForEach-Object { "$($_.name) $($_.version)" }) -join ', ')."
    Start-MyPortalStoreScan
    while ($waiting.Count -gt 0 -and (Get-Date) -lt $deadline) {
        Start-Sleep -Seconds $pollSeconds
        $left = @()
        foreach ($item in $waiting) {
            $version = Get-MyPortalStoreVersion $item.family
            if ($version -and $version -gt $item.version) { Write-Output "$($item.name) updated from $($item.version) to $version." }
            else { $left += $item }
        }
        $waiting = $left
    }
    foreach ($item in $waiting) {
        Write-Output "$($item.name) is still at $($item.version). It may already be the Store's latest version, be in use, or still be downloading."
    }
}
