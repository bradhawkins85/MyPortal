# RMM Patch Management

Open **Patch management** to configure Windows Update and Chocolatey application policies.
Apply migration **491** with the portal deployment. These jobs use the existing RMM
agent's PowerShell runner; no new agent version is required. Windows endpoints need
Windows PowerShell, an active RMM agent running as LocalSystem, and access to their
configured Windows Update service. For app policies, the RMM automatically installs
Chocolatey if missing, then syncs and verifies the company's sources from MyPortal
before installing applications. Devices need HTTPS access to
`https://community.chocolatey.org/install.ps1`, its package downloads and the
enabled company feeds. If installation or source sync fails, applications are not installed.

## Overview: devices and missing updates

**Patch management** opens on an overview of the Windows devices in the selected
company. Switch between **This company** and **Every company** to see the devices
of every company you can see in RMM together (super admins see every company).
**Every company** is offered when you can see more than one company.

Across companies, you can scan and install updates on the devices of companies
where you can run RMM scripts. Devices of companies where you can only view RMM
are listed with a *View only* chip and cannot be chosen.

- **Devices** lists each Windows device with what its latest Windows Update scan
  found: *Up to date*, *Updates missing*, *Important updates missing* (security
  or critical updates), *Not scanned yet* or *Scan problem*. Chips show when a
  device is offline, waiting for a restart, has a scan or patch job waiting, or
  has blocked updates. A scan older than two days is marked *Out of date*.
- **Missing updates** lists every update those devices reported as missing,
  grouped by KB number so the editions and architectures of one update appear
  once, with how many devices need it and how many can install it.

### Scan devices now

Devices scan once a day. For a quick refresh, select **Scan all devices** in the
page header, or tick devices in **Devices** and select **Scan selected**. Each
device scans the next time it collects work, usually within a few minutes;
offline devices scan when they next connect, within a day. Devices that already
have a scan waiting are not asked twice.

### Install chosen updates on many devices

In **Missing updates**, tick one or more updates and select **Install
selected…**. Choose the devices to install on and whether they may restart,
then select **Install**. Each device gets one patch job with the chosen updates
it is missing. Devices cannot be chosen when the updates are blocked for them,
need someone at the device, or a patch job is already waiting. Restarts happen
as soon as the installs finish, after the warning you choose. Results appear in
**Scripts → Run history**, and each device scans again when it finishes. For
more than one device you may need to [confirm it's you](../compliance/Security%20Configuration.md#confirming-risky-device-actions) first.

The same actions are available to API clients at `GET /api/rmm/patching/overview`,
`POST /api/rmm/patching/scan` and `POST /api/rmm/patching/install` (add
`view=all` for every company you can see in RMM).

## Start with a policy template

In **Patch management**, select **Browse templates**, then **Use template** to
open a prefilled policy. You can adjust its settings before saving.

- **Security updates** installs security, critical and definition updates weekly
  and leaves restarts to users.
- **Workstation maintenance** installs quality updates weekly after a seven-day
  deferral. It can restart outside active hours when no one is signed in.
- **Windows 11 feature rollout** targets 26H2 by default and checks for the next
  upgrade step daily. It can restart a device outside active hours when no one
  is signed in.

To patch an app with known vulnerabilities, open its card in **RMM > Vulnerabilities** and select
**Create patch policy** for a prefilled draft.

Review the company scope, schedule time zone and restart settings. For a pilot,
choose **Advanced device rules**, then **Preview matching devices** before
selecting **Save policy**. An enabled policy starts at its next scheduled run.
Use **Run now** on the saved policy to queue a run immediately.

## Scope and device rules

Policies belong to the currently selected company or to every company. Global
policies require a super admin; company changes require Scripts write permission.
Global policies are visible but read-only to other technicians.

Policies reuse Checks' complete advanced rule builder, including nested AND/OR,
asset/company custom fields, software, hardware and network predicates. Rules use
current server inventory and can be previewed before saving. Only Windows agents
appear in the preview or execute patches.

For each device, a matching company policy replaces a matching global policy for
Windows Update or for the same Chocolatey package ID. At the same scope the
highest policy ID wins. A disabled matching policy disables that target, including
its inherited policy. An unmatched company rule leaves the global policy in place.
A malformed saved rule matches no devices; malformed settings never execute.
Create separate application policies to give different apps different device filters.

## Schedule and results

Choose **Daily**, **Weekly** or **Custom cron** for the frequency, and set an
IANA time zone. The automation tick claims due policies once. Queued patch jobs
stay available until the policy's next scheduled run, so a device that is offline
at the scheduled time runs the job once when it next checks in. A job that is still
uncollected when the next window starts is cancelled and replaced by that window's
job, so missed windows never queue up repeat updates. When several policies are due
together, the job expires at the earliest of their next runs. **Run now** jobs
expire after 15 minutes and also honor
scope, targeting, enabled state and overrides. Only one active patch
job is queued per device; an endpoint mutex prevents concurrent patch operations.

At dispatch, the portal checks current inventory, policy versions and overrides.
Changed, deleted, disabled or newly overridden policies cancel queued work. Changes
after dispatch take effect on future runs. Multiple due policies on a device share
one patch job. Jobs that target a Windows release can run for up to four hours.
Other patch jobs have a two-hour limit. Results, selected policy names,
per-update outcomes, app commands and reboot decisions appear in **Scripts** run
history as **Patch policy**. Failures return a failed run; successful installation
is distinct from a completed restart. A run that times out may need review because
an installer can continue outside the PowerShell process.

## Pre and post scripts

A policy can run your own scripts on each device as part of patching. In the policy
editor's **Pre and post scripts** section, choose a script to run **Before patching**,
one to run **After patching**, or both, then fill in their values. Apply migration
**677** with the portal deployment; no new agent version is required.

Scripts come from the **Scripts** library. The list shows PowerShell scripts that are
enabled for Windows, run as System and have no associated files. A policy for every
company can only use scripts in the `Common` folder. Values can include MyPortal
variables such as `{{asset.name}}` or `{{company.variables.TenantId}}`, resolved for
each device. Secrets are stored encrypted and are not copied when you duplicate a policy.

- **The pre script** runs before the policy's updates. A script fails when it returns an
  exit code other than 0, stops with an error, reaches its time limit or is no longer
  available. Then **Skip this policy's updates** (the default) leaves them for the next
  run, and **Install the updates anyway** carries on. Other policies in the same job are
  not affected.
- **The post script** runs after patching, even if patching or the pre script failed, so
  it can start a service the pre script stopped. It runs before any restart MyPortal requests.
- **Restarts**: if a post script fails, or a failed pre script skipped its updates,
  MyPortal does not restart the device in that run and reconsiders it at the next one.
- **Pending restarts**: when a restart is already pending and the policy's updates wait
  for it, its scripts wait too.
- **Time limits**: each script can run for 1–60 minutes. The time is added to the job's
  two-hour limit, up to four hours in total. Jobs that target a Windows release keep their
  four-hour limit. A job stopped at its limit, aborted or cut off by a shutdown cannot run
  the post script.

When several policies share a job, all their pre scripts run first, then the updates, then
all their post scripts. Each policy runs its own scripts, so a script chosen in two policies
runs twice. The job uses each script's latest synced content when the device collects it.
Scripts do not run for updates or applications a technician installs by hand.

Scripts can read these environment variables:

| Variable | Value |
| --- | --- |
| `MYPORTAL_PATCH_PHASE` | `pre` or `post` |
| `MYPORTAL_PATCH_RESULT` | Post only, for the whole job: `success`, `failed`, or `skipped` when a failed pre script held back updates |
| `MYPORTAL_PATCH_REBOOT_REQUIRED` | Post only: `true` or `false` |

Script output, including `##myportal[asset.Name]=value` lines, appears in the patch job's
output in **Scripts → Run history**. A failed script marks the run as failed. If you use
application control, allow the script files the patch job creates under the RMM agent's
working folder.

## Windows Update

Select security, critical, rollup, general or definition updates and a deferral
period (0–90 days). The agent uses Windows Update COM APIs and the device's
configured update source (including WSUS), stable category identifiers, publication
age, EULA acceptance, download and installation. Download, partial installation and
per-update failures appear in run output. MyPortal skips hidden, installed, driver,
interactive and [blocked updates](#blocking-updates).

### Windows 11 feature upgrades

Set **Target Windows 11 release** to **24H2**, **25H2** or **26H2**. Select
quality update categories to maintain devices during the rollout, or clear the
categories for a feature-only policy. Select **Quality updates only** to install
the chosen categories without a feature rollout.

A policy that targets a release requires **Restart only when no user is signed in**
or **Restart even when users are signed in**. Schedule the rollout outside device
active hours. MyPortal commits the feature installation before requesting the
restart that completes it. If the device's restart settings prevent the restart,
MyPortal waits for a later policy run with an eligible window.
[Microsoft's feature update commit requirements](https://learn.microsoft.com/en-us/windows/win32/api/wuapi/nf-wuapi-iupdateinstaller4-commit)

Each run reads the installed Windows release and checks what the device's update
source offers. An applicable direct upgrade to the target takes precedence. If
the source offers a required intermediate release, the policy installs that step
first. For example, a device on 23H2 can install an offered 24H2 upgrade, restart,
then take the 26H2 update on a later run. Microsoft's 26H2 enablement package can
use either 24H2 or 25H2 once the required cumulative update is present.
[Microsoft's 26H2 enablement package requirements](https://support.microsoft.com/en-us/servicing/os/windows-11/2026/09/kb5121794-feature-update-to-windows-11-version-26h2)

If the source offers a required cumulative update for the next release, the
policy can install it even when the quality update categories are empty.
Prerequisite updates follow the policy deferral and update blocks.

Keep the policy scheduled until devices reach the target. Each run installs at
most one feature upgrade. After the restart, the next run checks the installed
release before attempting another step. Feature upgrades apply to Windows clients
with an eligible offer. MyPortal skips devices already at or beyond the target
and Windows 11 26H1 devices on the separate servicing branch.

**Scripts → Run history** shows the upgrade step, pending restart or reason the
device is waiting. If an offer is missing, check the configured update source,
WSUS approval and any Microsoft compatibility holds.
[Microsoft's safeguard holds documentation](https://learn.microsoft.com/en-us/windows/deployment/update/safeguard-holds)

## Chocolatey applications

The policy form's application search uses stored Chocolatey matches for the apps
currently listed in Software on active Windows devices. The default **Update
Chocolatey app list** scheduled task refreshes those matches daily. It searches
each distinct installed application name, saves only unambiguous package
ID or title matches, and skips names without a verified match. Matching ignores
release numbers and architecture/language suffixes such as `24.09 (x64)` or
`(x64 en-US)`, and Chocolatey's `(Install)` title suffix. Editions and channels
remain distinct; ambiguous results are skipped. It does not
download the full Chocolatey catalog.

Super admins can run the task now, change its schedule, disable or delete it
under **Admin → Scheduled tasks**, and recreate it with the **Update Chocolatey
app list** command. The refresh saves its results every 25 applications and
starts with the names checked longest ago, so a run interrupted by a restart,
deployment or the community feed's rate limit keeps what it found and the next run
(including the task's automatic retries) carries on with the rest. A lookup that
Chocolatey rejects or that keeps failing keeps that application's previous match.
After five failed lookups in a row the run stops, keeps its progress and reports
how many lookups were saved (apply migration **505**). A complete pass removes
matches for software no longer in the current inventory. Portal searches
use only this stored list; before the first refresh, no applications are listed.
The task result reports checked, matched, unmatched, ambiguous, rejected and failed applications.
The original installed name is stored with each verified package match and is
used by both Software upgrade checks and the patch policy application picker.
After updating MyPortal, run **Update Chocolatey app list** again to populate
these mappings for existing inventory.

**Run now** starts the refresh in the background and returns straight away; a full refresh
can take much longer than a web request is allowed to wait. The Scheduled tasks page shows
**Running in the background…** and refreshes when the run is recorded in the task's history.

Each policy specifies an exact package ID and exact installed application display
name. The agent reads Chocolatey's local package list and machine-wide 32/64-bit
Windows uninstall registry inventory, then queries the latest stable version from
`https://community.chocolatey.org/api/v2/`.

- Already managed by Chocolatey and older: `choco upgrade <id> --version=<latest> --yes ...`.
- Already managed by Chocolatey and current or newer: skip.
- Installed but not managed by Chocolatey, at or below the latest version:
  `choco install <id> --force --version=<latest> --yes ...` to bring it under
  Chocolatey management.
- Installed but not managed by Chocolatey and newer than the latest version:
  `choco install <id> --force --skip-automation-scripts --version=<latest> --yes ...`
  registers the app with Chocolatey without running the older installer, so it is
  never downgraded. Later versions are applied with `choco upgrade`.
- Absent: skip unless **Also install on devices where this app is missing** is enabled.

Application policies also offer two options, both off by default:

- **Ignore pending reboots** patches the app even when the device is already waiting
  for a restart. Windows updates, feature upgrades and other apps in the same run still
  wait for the restart, and a staged Windows feature update always holds every change
  until its restart completes. The setting never restarts the device.
- **Ignore checksums** passes Chocolatey's `--ignore-checksums` option, for installers a
  vendor updated in place. Only use it for packages you trust.

Commands pin the compared version and source. Registry names are exact,
case-insensitive matches. Ambiguous installations and version formats that cannot
be compared safely fail the app operation instead of guessing. Dotted numeric
versions are supported, with missing components padded by zero. Per-user apps are
outside the LocalSystem inventory. Chocolatey v1 and v2 local listing are supported.
Network/catalog/package errors are failures, never a signal that the app is absent.
Installer exit codes 1641 and 3010 indicate a required reboot; other nonzero
installation codes fail. Review packages before deployment: package scripts and
vendor installers can have their own restart behavior.

## Microsoft Store applications

Chocolatey can't update an app installed from the Microsoft Store. For those, choose the patch type
**Application via Microsoft Store** and pick the app from the Store apps found on your devices, or
enter its package family name (for example `Microsoft.PowerShell_8wekyb3d8bbwe`).

- Devices without the Store version of the app are skipped; the policy never installs it.
- Windows itself is asked to scan the Store, through the `UpdateScanMethod` of its
  `MDM_EnterpriseModernAppManagement_AppManagement01` management class. Windows can't be asked for
  one app only, so other Store apps on the device are updated too.
- The update happens in the background. The run waits up to 20 minutes for a newer version and
  records it. An app still at its old version is reported, not failed: it may already be the latest,
  be in use, or still be downloading.
- Chocolatey sources aren't used, and a pending restart doesn't hold Store apps back (a staged
  Windows feature update does).
- Windows Server and devices where the Store is blocked by policy may not support this. The run
  fails when Windows doesn't offer the management class.

## Managing packages without a script

Technicians with write access to `menu.rmm_scripts` can push Chocolatey packages
without writing a script. Package actions run the built-in patch job (shown in
**Scripts → Run history**) with the company's enabled Chocolatey sources, need an
active Windows agent, and never restart the device.

- **Asset page → Scripts → RMM → Install Choco Package**: opens a window to
  search the downloaded app list, choose an app (or enter a package ID) and push
  an action. Shown for Windows devices with the RMM agent.
- **Asset page → Software → Manage a Chocolatey package**: enter an exact
  package ID (suggestions come from the downloaded app list; any package in the
  company's enabled sources works), then choose the action and options.
- **Script automation → Chocolatey apps**: tick up to 20 apps from the downloaded
  app list (or add package IDs), choose the action and options, and push to every
  Windows device of the company or chosen devices. Devices already running a patch
  job are listed and skipped.

Each package form offers **Install**, **Upgrade** and **Uninstall** modes. These
run the corresponding Chocolatey command. Upgrade fails if Chocolatey does not
have the package installed; it does not install a missing package. Uninstall uses
the device's local package metadata, so the package need not remain in a feed.

**Force** is off by default and passes Chocolatey's force option when selected.
**Ignore pending reboots** is checked by default: the action proceeds even if the
device already needs a restart. Untick it to defer the action until the pending
restart is cleared. Neither choice restarts the device. The mode and options are
recorded in run history. These options apply to package pushes. The one-click
upgrade of an application from an asset's **Software** list also proceeds despite a
pending restart; scheduled patch policies keep their version checks and
pending-reboot deferral unless the application policy ignores pending reboots.

## Device Windows updates

Open a Windows asset with an RMM agent and choose **Windows updates** to see the updates the
device still needs and when each update was installed. Apply migrations **498** and **499** with the portal
deployment; no new agent version is required. Technicians with the `menu.rmm_scripts` permission
see the section; those who can run scripts can also scan and install.

- **Missing updates** lists what the device's configured update service (Windows Update,
  Microsoft Update or WSUS) still offers: classification, MSRC severity, release date, size, the
  date MyPortal first saw it missing and the last failed attempt with its error code. Drivers are
  not listed, matching patch policies. Updates hidden on the device by someone else are marked
  **Hidden on the device**.
- **Blocked updates** lists the updates the device needs that are blocked, what blocks them and
  whether the device has hidden them yet. **Blocks that reach this device** lists every block for
  the device, its company and every company, with **Unblock**.
- **Installed updates** shows each update's latest successful installation from the device's own
  Windows Update history, with who installed it (MyPortal, Windows automatic updates or another
  client). Updates later uninstalled are left out. Hotfixes Windows reports as installed but that
  are missing from its history, such as packages installed with DISM, are added with their install
  date.
- **Update history** lists every installation and uninstallation attempt with its result.
  Defender definition updates are limited to the latest 25 entries.

A built-in **Windows Update scan** runs through the RMM runner: once a day on connected
Windows devices, when a technician presses **Scan now** (the request waits up to 24 hours for an
offline device), and at the end of every patch job that installs Windows updates. Scans appear in
**Scripts** run history as **Windows Update scan**. A failed or uncollected scan is retried after six
hours. If part of a scan fails, for example the search for missing updates cannot reach WSUS, the
section shows the error and keeps what the device last reported for that part.

To push updates, select one or more missing updates (up to 100) and choose **Install selected
updates**. Choose whether the device may restart afterwards — never, only when no one is signed
in, or after warning signed-in users — and the warning time. The installation is a patch job, so it
follows the one-patch-job-per-device rule and its results appear in **Scripts** run history as
**Windows updates**. Patch policy categories, deferral and active hours do not apply to these
chosen updates. They install even when a restart is already pending, and any restart waits until
Windows Update has finished installing. Updates that need someone at the device cannot be installed remotely. Queued
installations expire if the device does not collect them within an hour.

### Blocking updates

Select missing updates and choose **Block selected updates** to block them for this device, this
company or every company (super admins only), with an optional reason. Patch management's
**Blocked Windows updates** card lists the blocks for the company, its devices and every company,
can block a KB number before any device reports it, and unblocks them. Device and company blocks
need Scripts write permission; blocks for every company need a super admin to add or remove.

A block names the update's KB number, which covers every revision and architecture of that
update; an update without a KB number is blocked by its update ID. Blocking a KB that is reused,
such as Defender's definition updates (KB2267602), blocks every update with that number.

- MyPortal never installs a blocked update: technicians cannot choose it and patch policies skip
  it, including jobs queued before the block (blocks are read when the device collects the job).
- The scan hides blocked updates on the device (`IUpdate.IsHidden`), so Windows automatic updates
  do not offer or install them, and shows again the updates MyPortal hid once they are unblocked.
  An update with a WSUS installation deadline can still be forced by WSUS; decline it there too. Updates someone else hid are left as they are. Blocking or unblocking from an asset
  page scans that device straight away; other devices apply the change at their next daily scan.
- Hidden updates stay hidden if the RMM agent is removed before they are unblocked; use Windows'
  *Show or hide updates* troubleshooter on the device in that case.

## Reboot management

The effective Windows Update policy controls reboot decisions for both Windows and
application patch jobs. Without an enabled matching Windows policy, app patching
never requests a restart. Quality-only policies leave restarts to users by default.

Choose **Leave restart to the user**, **Restart only when no user is signed in**,
or **Restart even when users are signed in**. Set active hours in the device's
local time (including overnight intervals) and a 5–120 minute warning countdown.
MyPortal only requests a restart if the entire countdown falls outside active
hours. The no-user mode checks Windows sessions, including disconnected RDP
sessions; a query failure prevents the restart. This is a check when scheduling,
not a continuous sign-in restriction during the countdown.

Existing pending restarts defer installation by patch policies. MyPortal waits
for Windows Update to finish installing before it requests a restart. The wait
deadline is about 100 minutes from job start, or 220 minutes for a job that
targets a Windows release. Pending restart flags and installer results trigger
the reboot decision. Failed patch runs leave the restart for a later run.
MyPortal reconsiders deferred restarts on the next policy run. Windows shutdown
countdowns display a warning and can force applications closed when they expire.
The portal does not disable native Windows/GPO or third-party installer reboot
settings, which can also initiate restarts. Test policy settings on a pilot group
before broader rollout.
