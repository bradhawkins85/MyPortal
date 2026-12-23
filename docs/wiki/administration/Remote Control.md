# Remote Control

Technicians connect to a device with **RustDesk** or **MeshCentral** from the asset's
**Scripts** card, or beside each asset linked to a ticket (`/admin/tickets/<id>`). Neither tool
has to be running all the time: MyPortal runs an **activation script** on the device through the
RMM agent, the script switches the tool on and reports how to connect, and MyPortal opens the
session for the technician.

The buttons only appear for devices with the RMM agent installed. Each device shows its RMM agent
status: a green tick when the agent is connected, an **O** when it is installed but has not
checked in for the last couple of minutes, and a cross when it is not installed. The `/assets`
list has the same status in its **RMM agent** column.

## RustDesk

RustDesk works out of the box with MyPortal's **built-in activation script**. Add the RustDesk
server config to MyPortal's `.env` file:

```bash
# RustDesk > Settings > Network > Export server config
RUSTDESK_CFG=0nI9...
# Optional overrides: leave blank to install with Chocolatey (Windows) or the latest GitHub release (macOS)
RUSTDESK_INSTALLER_URL=https://downloads.example.com/rustdesk-x86_64.exe
RUSTDESK_MACOS_INSTALLER_URL=https://downloads.example.com/rustdesk-aarch64.dmg
```

When a technician starts a RustDesk session, the RMM agent:

1. checks for an existing RustDesk installation; if it is missing on Windows, installs the
   `rustdesk` package with Chocolatey, so application patch policies keep it up to date. If
   RustDesk was removed without Chocolatey, which then still lists it, it is reinstalled
   (`RUSTDESK_INSTALLER_URL` makes Windows download that `.exe` instead). On macOS it downloads
   the latest stable release from `rustdesk/rustdesk` on GitHub for the Mac's processor
   (`RUSTDESK_MACOS_INSTALLER_URL` overrides the `.dmg`). An existing installation is used as it is;
2. installs the RustDesk service when it is missing (on macOS, the same launch daemon and
   launch agent that RustDesk's own **Install** button creates);
3. applies `RUSTDESK_CFG` (`rustdesk --config`), so the device uses your RustDesk server;
4. starts the RustDesk service;
5. sets a new one-time password that MyPortal generated for this session;
6. reports the RustDesk ID.

MyPortal then opens the session in the technician's RustDesk app. Every session sets a new
password, so an earlier session's password stops working. The built-in script runs on Windows
(PowerShell) and on macOS and Linux (Bash). Without `RUSTDESK_CFG` the device keeps its current
RustDesk server settings. Windows and macOS downloads and client commands have time limits,
so a failed installation or configuration returns an error instead of waiting indefinitely.
Linux still requires RustDesk to be installed beforehand.

### Stopping RustDesk when no one is connected

Technicians often leave RustDesk running after a session. The RMM agent checks the device once a
minute, and once the RustDesk service has run for `RUSTDESK_IDLE_STOP_MINUTES` (default 60) with no
one connected, it:

1. replaces the session password with a random one no one knows, so the password the technician
   was given stops working;
2. stops the RustDesk service and keeps it from starting again at boot: on Windows the service is
   set to **Manual**, on Linux the `rustdesk` unit is disabled, and on macOS the launch daemon and
   the signed-in user's launch agent are disabled;
3. records **RustDesk stopped after being idle** (`rmm.remote_control.rustdesk_idle_stop`) in the
   audit log against the device, or `rmm.remote_control.rustdesk_idle_stop_failed` with the error.

Someone counts as connected while RustDesk's connection manager (`rustdesk --cm`) is running,
which RustDesk starts for every incoming connection and ends after the last one closes, or while
RustDesk holds a connection to a relay server (port 21117). The idle clock restarts whenever a
connection is seen, and if the agent cannot tell, it leaves RustDesk running.

The next session started from MyPortal switches RustDesk back on as usual; technicians do not
need to do anything differently. The setting applies to every device with the RMM agent, whoever
started RustDesk, so RustDesk installs that customers leave running on purpose are stopped too.
Set it in `.env`:

```bash
# Minutes RustDesk may run with no one connected; 0 never stops it
RUSTDESK_IDLE_STOP_MINUTES=60
```

Agents read the setting every 15 minutes, so a change reaches them without a restart. The idle
stop needs RMM agent releases that include it; older agents keep RustDesk running.

### Moving existing Windows installs to Chocolatey

Windows devices where RustDesk was installed from the GitHub `.exe` are moved to Chocolatey
automatically, because Chocolatey's installer cannot install over them (it fails with MSI error
1603). Every five minutes MyPortal finds Windows devices with RustDesk, then for each one:

- waits while the device is busy with another script or someone has a RustDesk session open;
- backs up the current install, removes it, installs the Chocolatey `rustdesk` package, restores
  the device's RustDesk ID and keys, and re-applies `RUSTDESK_CFG` and `RUSTDESK_OPTIONS`. If the
  Chocolatey install fails, the previous install is put back so remote access keeps working;
- clears what would block the install: a record Chocolatey still holds for an old RustDesk that is no
  longer installed (even when Chocolatey cannot uninstall it), and any leftover RustDesk service,
  files or Windows registration;
- carries on when a Windows restart is pending.

A device that fails is retried after 15 minutes, then 30 minutes, 1 hour and so on up to once a day,
until it succeeds. Offline devices and busy devices are retried without increasing the delay. The
last error is kept per device in `rmm_rustdesk_conversions`. Devices that do not have RustDesk are
finished without changes. Setting `RUSTDESK_INSTALLER_URL` leaves existing installs as they are.
The conversion uses the Chocolatey sources already configured on the device.

To convert one device straight away, open its asset page and choose **Actions → RustDesk → Convert to
Chocolatey**. The option needs permission to run scripts and appears only while the device's RustDesk
did not come from Chocolatey. The conversion joins the
device's script queue and runs after the scripts already waiting. While someone has a RustDesk
session open it is held back and tried again later.

A device can be marked as Chocolatey by mistake, for example from an old Chocolatey record. To check it
again, choose **Actions → RustDesk → Recheck Chocolatey install** on its asset page. To check many,
open **RMM → Remote control → RustDesk installations**, filter the list, choose **Select all shown**
and then **Bulk actions → Convert or recheck selected**. A healthy Chocolatey install is left as it
is; any other is converted. The device shows as **Legacy** until the check reports back.

### macOS permissions

macOS only lets RustDesk see and control the screen once **Screen Recording** and
**Accessibility** are allowed for it, and no script can grant those. The first time, the
signed-in user approves RustDesk under **System Settings → Privacy & Security**, or you
pre-approve it with an MDM configuration profile (Privacy Preferences Policy Control) for
the bundle ID `com.carriez.rustdesk`. Until then a session connects but shows a black or
view-only screen.

To do something different, choose your own activation script instead (see
[Your own activation script](#your-own-activation-script)).

## Setting it up

Super admins set it up under **Scripts → Remote control** (`/rmm/remote-control`). For each
provider:

1. Turn it on. RustDesk and MeshCentral both use MyPortal's **built-in script** unless you
   choose another. MyPortal downloads the authenticated self-installing MeshCentral
   agent and sends it through RMM associated files, scoped to a device group named after the
   device's company, so the device lands in its
   company's group (a device already in the generic Tactical RMM group is moved here too). The
   script then reports the agent's node ID by running `MeshAgent -nodeid` on the device, the
   same way Tactical RMM reads it. MyPortal opens that node only after confirming it is in the
   company's group, and otherwise looks the device up in that group by its host name. Without the RMM agent,
   MeshCentral falls back to the ID custom field below, opening MeshCentral signed in.
2. To use your own script, add it to the Gitea repository's `Common/` folder and choose
   **Sync from Gitea**, then choose it and save. Only `Common/` scripts are offered, as they
   run on every company's devices. The script's parameters then appear under **Script
   values**. Fill them in with typed values or MyPortal variables, such as
   `{{company.variables.RustDeskConfig}}`, so each company can use its own settings. Secret
   values are kept encrypted; leave them blank to keep the saved value.
3. Optionally name an **ID custom field**. MyPortal uses that asset custom field when the
   script does not report an ID.

MeshCentral is configured once, in the `.env` file (one MeshCentral server per deployment, like
RustDesk):

- `MESHCENTRAL_SERVER_URL`, the site address, such as `https://mesh.example.com`.
- `MESHCENTRAL_USERNAME`, the user that technicians sign in as.
- `MESHCENTRAL_LOGIN_TOKEN_KEY`, printed by `node node_modules/meshcentral --logintokenkey` on
  the MeshCentral server. When moving from Tactical RMM, the same user and key Tactical uses
  work here. The settings page shows whether each is set, but only the `.env` file holds the
  values.

MyPortal signs in to MeshCentral using the configured login token, then downloads the
company-scoped installer for the endpoint's reported architecture. The installer is kept in
the encrypted run payload and delivered through the authenticated RMM file endpoint, with
size and checksum verification before execution. MeshCentral credentials stay on MyPortal.
The endpoint invokes the delivered agent with `-fullinstall` to copy it into its installed
location, register the service and start it. Windows uses the configuration embedded in the
executable. Linux and macOS also receive the company's `.msh` file and use `--copy-msh=1` to
install that configuration alongside the agent. MyPortal verifies the service is running and
removes the delivered files afterwards; the endpoint does not need to access MeshCentral's
download URL. **Require login for agent downloads** (`lockagentdownload`)
can stay enabled. The configured MeshCentral user must have access to the company's group.
The RMM agent must support associated files and report a supported architecture; update older
agents before starting a session.

## Connecting

In a ticket's asset list, the **RustDesk** icon beside each asset starts a remote desktop
session straight away.

On an asset's **Scripts** card, the **RMM** menu holds RustDesk and MeshCentral **Remote
desktop**, **File transfer** and **Terminal** sessions (RustDesk terminal needs RustDesk 1.4.1 or
later on the technician's computer), MeshCentral **Registry** sessions (Windows devices only),
**Run script**, and future RMM actions. In a ticket, the
**RMM** menu holds the MeshCentral sessions.

MyPortal shows the activation script's progress, then opens the session as soon as the device
reports back: RustDesk through a `rustdesk://` link carrying the ID and password (the browser may
ask to open RustDesk the first time), MeshCentral in a new tab already signed in on the device's
chosen view. The MeshCentral tab opens as soon as you choose the session and shows the script's
progress until the device is ready, so pop-up blockers do not stop it. The link is MeshCentral's
own `/?gotonode=<node id>&viewmode=<view>` address (11 desktop, 12 terminal, 13 files, 9 registry),
signed in with a login token, so nothing is installed on the MeshCentral server. MeshCentral has
no link option that starts the connection, so the technician presses **Connect** on the view it
opens.
The built-in scripts install the tool on first use: the RustDesk script applies `RUSTDESK_CFG`
and sets a one-time password, and the MeshCentral script runs the installer delivered by MyPortal into the
device's company group. An **Open … again** button stays in case the browser blocked it.

The device must be online: an activation script the device has not collected within 10 minutes
expires. A session's link and password are kept encrypted for 30 minutes and only shown to the
technician who started it (and super admins).

Connecting needs write access to **Scripts** for the device's company (on a ticket, the
ticket's company, whichever company is selected). Each connection is recorded in the
audit trail as `rmm.remote_control.start`, and the activation run appears in the device's run
history as **Remote control**.

## Your own activation script

Your own script decides what the device needs, for example installing the tool with the
company's settings when it is missing, otherwise resetting the access password, then
reporting how to connect.

### What the script reports

Print `session` values the same way as other [returned values](RMM%20Scripts.md#returning-values-to-myportal):

| Line | Provider | Meaning |
| --- | --- | --- |
| `##myportal[session.id]=123456789` | RustDesk | The RustDesk ID (spaces are ignored) |
| `##myportal[session.password]=...` | RustDesk | The password to connect with (optional) |
| `##myportal[session.node_id]=...` | MeshCentral | The device's MeshCentral node ID |

Or write `[{"scope": "session", "name": "id", "value": "123456789"}]` to
`$MYPORTAL_RESULT_FILE`. The values are blanked out of the run's output and shown masked in run
history. Other scripts cannot use `session` values.

### Example: RustDesk (Windows)

```powershell
<#
.SYNOPSIS
Switches RustDesk on for a remote session. Installs it when missing, sets a new
password, then reports the ID and password to MyPortal.
#>
param(
    [string]$InstallerUrl,  # RustDesk installer .exe, used only when RustDesk is missing
    [string]$Config         # Server config string (RustDesk Settings > Network > Export)
)
$ErrorActionPreference = 'Stop'
$exe = Join-Path $env:ProgramFiles 'RustDesk\rustdesk.exe'
if (-not (Test-Path $exe)) {
    if (-not $InstallerUrl) { throw 'RustDesk is not installed and no installer URL is set.' }
    $installer = Join-Path $env:TEMP 'rustdesk-setup.exe'
    Invoke-WebRequest -Uri $InstallerUrl -OutFile $installer -UseBasicParsing
    Start-Process $installer -ArgumentList '--silent-install' -Wait
    $deadline = (Get-Date).AddMinutes(2)
    while (-not (Test-Path $exe) -and (Get-Date) -lt $deadline) { Start-Sleep -Seconds 3 }
}
if (-not (Get-Service RustDesk -ErrorAction SilentlyContinue)) {
    & $exe --install-service | Out-Null
    Start-Sleep -Seconds 5
}
Start-Service RustDesk
if ($Config) { & $exe --config $Config | Out-Null }
$bytes = New-Object byte[] 9
[Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
$password = [Convert]::ToBase64String($bytes) -replace '[+/=]', 'x'
& $exe --password $password | Out-Null
$id = (& $exe --get-id | Out-String).Trim()
Write-Output "##myportal[session.id]=$id"
Write-Output "##myportal[session.password]=$password"
```

### Example: MeshCentral (Windows)

```powershell
<#
.SYNOPSIS
Makes sure the MeshCentral agent is installed and running, then reports its node ID.
#>
param(
    [string]$InstallerUrl  # MeshCentral agent download link for the company's device group
)
$ErrorActionPreference = 'Stop'
$exe = Join-Path $env:ProgramFiles 'Mesh Agent\MeshAgent.exe'
if (-not (Test-Path $exe)) {
    if (-not $InstallerUrl) { throw 'The MeshCentral agent is not installed and no installer URL is set.' }
    $installer = Join-Path $env:TEMP 'meshagent.exe'
    Invoke-WebRequest -Uri $InstallerUrl -OutFile $installer -UseBasicParsing
    Start-Process $installer -ArgumentList '-fullinstall' -Wait
    Start-Sleep -Seconds 10
}
Start-Service 'Mesh Agent'
$node = (& $exe -nodeid | Out-String).Trim()
Write-Output "##myportal[session.node_id]=$node"
```

Adjust both examples to match the scripts you already use to switch these tools on.
