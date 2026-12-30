# MyPortal built-in: give a local administrator account a new password.
# MYPORTAL_ADMIN_ACCOUNT is empty for the built-in Administrator, or the name of
# the account MyPortal creates and manages. The password is set through ADSI, not
# a cmdlet, and isn't passed as a parameter, so PowerShell's own logging never
# records it. Nothing here may print it.
$ErrorActionPreference = 'Stop'
$password = $env:MYPORTAL_ADMIN_PASSWORD
$name = [string]$env:MYPORTAL_ADMIN_ACCOUNT
$includeServers = $env:MYPORTAL_INCLUDE_SERVERS -eq '1'
Remove-Item Env:MYPORTAL_ADMIN_PASSWORD -ErrorAction SilentlyContinue
$managedNote = 'Managed by MyPortal. The password changes automatically.'
# status: set (the password changed), unchanged (it didn't) or skipped (this device is left alone).
$result = @{ status = 'unchanged'; account = $name; disabled = $false; message = '' }

#region Windows
function Get-DomainRole { [int](Get-CimInstance Win32_ComputerSystem).DomainRole }
function Get-LocalAccounts { @(Get-CimInstance Win32_UserAccount -Filter 'LocalAccount=True') }
function Test-LapsManages([string]$Account, [bool]$BuiltIn) {
    foreach ($path in 'HKLM:\Software\Microsoft\Policies\LAPS', 'HKLM:\Software\Microsoft\Windows\CurrentVersion\Policies\LAPS') {
        $policy = Get-ItemProperty $path -ErrorAction SilentlyContinue
        if ($policy.BackupDirectory) {
            return ($policy.AdministratorAccountName -eq $Account) -or ($BuiltIn -and -not $policy.AdministratorAccountName)
        }
    }
    $policy = Get-ItemProperty 'HKLM:\Software\Policies\Microsoft Services\AdmPwd' -ErrorAction SilentlyContinue
    if ($policy.AdmPwdEnabled) { return ($policy.AdminAccountName -eq $Account) -or ($BuiltIn -and -not $policy.AdminAccountName) }
    $false
}
function New-ManagedAccount([string]$Account) {
    $computer = [ADSI]"WinNT://$env:COMPUTERNAME,computer"
    $user = $computer.Create('User', $Account)
    $user.SetPassword($password)
    $user.SetInfo()
    try {
        $user.Description = $managedNote
        $user.SetInfo()
        $user.RefreshCache()
        $user.UserFlags = $user.UserFlags.Value -bor 0x10000  # the password doesn't expire; MyPortal changes it
        $user.SetInfo()
    } catch {
        # Without its description the account would look like someone else's next time.
        $computer.Delete('User', $Account)
        throw
    }
}
function Set-AccountPassword([string]$Account) {
    ([ADSI]"WinNT://$env:COMPUTERNAME/$Account,user").SetPassword($password)
}
function Add-Administrator([string]$Account) {
    $group = (New-Object Security.Principal.SecurityIdentifier 'S-1-5-32-544').Translate([Security.Principal.NTAccount]).Value.Split('\')[-1]
    try { ([ADSI]"WinNT://$env:COMPUTERNAME/$group,group").Add("WinNT://$env:COMPUTERNAME/$Account,user") }
    catch {
        $reason = $_.Exception.GetBaseException()
        if ($reason.HResult -ne -2147023518) {  # already a member
            throw "The account could not be added to the Administrators group: $($reason.Message.Trim())"
        }
    }
}
function Hide-Account([string]$Account) {
    # Keep it off the sign-in screen's list. It can still sign in where the name is typed.
    [Microsoft.Win32.Registry]::SetValue('HKEY_LOCAL_MACHINE\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon\SpecialAccounts\UserList', $Account, 0, 'DWord')
    # A hidden account is missing from the list "Run as administrator" may offer, so have it ask for a name.
    # A choice already made by policy is left alone.
    $prompt = 'HKEY_LOCAL_MACHINE\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\CredUI'
    if ($null -eq [Microsoft.Win32.Registry]::GetValue($prompt, 'EnumerateAdministrators', $null)) {
        [Microsoft.Win32.Registry]::SetValue($prompt, 'EnumerateAdministrators', 0, 'DWord')
    }
}
#endregion

try {
    if (-not $password) { throw 'MyPortal sent no password.' }
    $role = Get-DomainRole
    # On a domain controller this would change the domain's own Administrator.
    if ($role -ge 4) { $result.status = 'skipped'; throw 'Domain controllers have no local accounts.' }
    if ($role -ge 2 -and -not $includeServers) { $result.status = 'skipped'; throw 'Servers are left out in the settings.' }
    $accounts = Get-LocalAccounts
    if ($name) { $account = $accounts | Where-Object { $_.Name -eq $name } | Select-Object -First 1 }
    else {
        $account = $accounts | Where-Object { $_.SID -like 'S-1-5-21-*-500' } | Select-Object -First 1
        if (-not $account) { throw 'The built-in Administrator account was not found.' }
        $result.account = [string]$account.Name
    }
    if (Test-LapsManages $result.account (-not $name)) { $result.status = 'skipped'; throw 'Windows LAPS already manages this account.' }
    if (-not $account) { New-ManagedAccount $name }
    else {
        if ($name -and [string]$account.Description -notlike 'Managed by MyPortal*') {
            throw 'An account with this name already exists and MyPortal did not create it. Choose another name in the settings.'
        }
        $result.disabled = [bool]$account.Disabled
        Set-AccountPassword $result.account
    }
    $result.status = 'set'
    if ($name) {
        try { Hide-Account $name }
        catch { $result.message = "The account could not be hidden from the sign-in screen: $($_.Exception.GetBaseException().Message.Trim())" }
        Add-Administrator $name
    }
} catch {
    $result.message = $_.Exception.GetBaseException().Message.Trim()
}

$bytes = [Text.Encoding]::UTF8.GetBytes((ConvertTo-Json -InputObject $result -Compress))
# Written directly to stdout so PowerShell's formatting never wraps the long line.
[Console]::Out.WriteLine('##myportal-admin-password=' + [Convert]::ToBase64String($bytes))
[Console]::Out.Flush()
switch ($result.status) {
    'set' { Write-Output "New password set for $($result.account)." }
    'skipped' { Write-Output 'This device was skipped.' }
    default { Write-Output 'The password was not changed.' }
}
if ($result.message) { Write-Output $result.message }
if ($result.status -eq 'unchanged') { exit 1 }
