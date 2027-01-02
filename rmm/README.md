# MyPortal RMM agent

`myportal-rmm` runs scripts pushed from MyPortal's **Scripts** page and reports
their exit code, output and custom values back. It is a separate program from
the tray app, with its own version, build workflow
(`.github/workflows/build-rmm-agent.yml`) and service:

| Platform | Service | State and work folder |
| --- | --- | --- |
| Windows | `MyPortalRMMAgent` (LocalSystem) | `%ProgramData%\MyPortal RMM` |
| macOS | LaunchDaemon (root) | `/Library/Application Support/MyPortal RMM` |
| Linux | systemd unit (root), binary in `/opt/myportal-rmm` | `/var/lib/myportal-rmm` |

The state folder holds the agent's token, so only the service account and
Administrators can use it. On Windows the agent gives it a protected access list
at start-up, and removes anything in it that the service did not create (a link,
or a file owned by another user) before reading its state.

## Install

The tray app installs the agent when MyPortal pushes it: from the Assets page
for one device, or automatically for every device of a company that has
**Install the RMM agent automatically** on (see
`docs/wiki/administration/RMM Scripts.md`). By hand, as an administrator:

```sh
MYPORTAL_TRAY_TOKEN=<tray device token> myportal-rmm enrol --url https://portal.example.com
myportal-rmm install
```

Enrolment uses the tray device's token, so the agent joins the tray device's
company and asset. The token is read from the environment (or
`--tray-token-file`), never the command line. `myportal-rmm uninstall` removes
the service.

### Agent key

Each agent has its own Ed25519 key pair (`internal/agentkey`), kept in
`rmm-state.json` with the token. The public key is sent with every enrolment;
an agent enrolled by an older release makes a key on its next start and
registers it once with `POST /api/rmm/agent/key` (MyPortal keeps the first key).
Once MyPortal has the key:

- Re-enrolling an agent that is still in use needs its current token **and**
  a signature from its key over
  `myportal-rmm-enrol-v1\nagent_uid=<uid>\ncurrent_token_sha256=<hex>\npublic_key=<new key>\n`,
  which `myportal-rmm enrol` adds itself. A token copied off the device is not
  enough, and because the token changes on every enrolment a captured request
  cannot be replayed. An agent offline for 30 minutes can still be replaced by
  a reinstall, as before.
- A live tools socket opens only after the agent answers
  `{"type": "challenge", "nonce": …}` with
  `{"type": "auth", "signature": …}` over
  `myportal-rmm-live-v1\nagent_uid=<uid>\nsession_id=<id>\nnonce=<nonce>\n`.

Job polling and results still use the bearer token alone.

## How it works

The agent long-polls `GET /api/rmm/agent/jobs`, runs up to four scripts at a
time and reports each result to `/api/rmm/agent/runs/{id}/result`, retrying for
up to 30 minutes if MyPortal cannot be reached. Each poll sends
`executing=<run IDs>`: every run it has collected and not yet reported. MyPortal
fails any other run it thinks the agent has (lost to a service or device restart,
or an undeliverable result), so it stops blocking the device's queue straight away
rather than at its timeout. The poll's answer lists runs a technician **Aborted**
under `stop`; the agent cancels them, which ends the script's process tree, and
leaves them out of later polls. A panic while running a job is reported as a
failed run. Deploy MyPortal before updating agents; older agents do not send
`executing`, so neither applies to them.
While agents wait, each MyPortal worker checks the run queue once every two
seconds for all of them, and job polls update the agent's last-seen time at
most every 45 seconds, so database load stays flat as more agents come online.
Scripts default to sequential execution per device. A super administrator can
choose **Sequential**, **Parallel**, or **Run Anyway** under **Execution mode** on
its Scripts detail page. Parallel runs share four ordinary agent slots. Sequential
runs wait for ordinary active runs and block later ordinary runs. Run Anyway
bypasses queued scripts, sequential runs, all four occupied slots, and the ordinary
file-preparation lock. It does not hold up other scripts. Use it for independent
tasks or urgent actions such as rebooting; it still verifies script checksums and
associated files and observes the script timeout.

Onboarding runs always execute sequentially, overriding every script mode.
Execution settings are captured when runs are queued and survive Gitea sync.
Deploy MyPortal and migration 495 before updating RMM agents for Run Anyway.
Agents advertise `run_anyway_supported: true` on enrolment and check-in; Run Anyway
runs fail with an update message on older agents. Sequential and parallel execution
continue to work without an agent update.
For three minutes after the service starts, collected scripts wait before they
run (Check in now and Check now do not), and on Windows each run pauses two seconds between
writing its script files and starting the interpreter. Application control such
as ThreatLocker records which process created a file shortly after it is written
and may still be starting with Windows; without these pauses a script can be
checked before `myportal-rmm.exe` is recorded as its creator, so rules allowing
files *Created By* the agent do not match. Polling continues meanwhile, so the
device stays connected.

Jobs are PowerShell, Bash, Zsh or, on Windows, `cmd` (Command Prompt, used for
ad hoc commands: the text is written to a `.cmd` file after `@echo off` and run with
`cmd /D /Q /C`). Windows agents list `cmd` in their shells.

Each job says who to run it as: `"run_as": "system"` (the service account, the
default) or `"user"` for the user logged in to the device. For a user run the agent
finds the signed-in user (Windows: the console session, else the first active
Remote Desktop session, via `WTSQueryUserToken`; macOS: the owner of `/dev/console`;
Linux: the active session on `seat0` from `loginctl`), gives that user the run's
working folder, and starts the interpreter with the user's token and environment
(Windows: `CreateProcessAsUser` on `winsta0\default`, hidden; macOS and Linux:
the user's uid, gid and groups, `HOME`, `USER` and session bus). With nobody
signed in the run fails without starting. Agents advertise
`run_as_user_supported: true`; MyPortal fails user runs on older agents with an
update message.
While executing, it sends cumulative stdout/stderr snapshots once a second to
`/api/rmm/agent/runs/{id}/output`. The technician's result view refreshes every
second, follows new lines when scrolled to the bottom, and preserves the scroll
position when reading earlier output. Failed snapshots retry on the next tick;
the final result always includes captured output. Output remains capped at 1 MiB
per stream on the agent and 1,000,000 characters in MyPortal, with a visible
truncation notice. Session credential markers are masked before live storage.

Deploy MyPortal before updating RMM agents to enable live reporting. Older agents
continue to report final results; MyPortal also decodes their PowerShell CLIXML
errors, including previously stored runs. New agents use a PowerShell file wrapper
and text output to avoid serialized error records. See
`internal/runner` for how parameters, environment variables and custom values
are passed, and `docs/wiki/administration/RMM Scripts.md` for the script
conventions.

Scripts may also have associated Gitea files and absolute endpoint destinations.
The agent advertises `script_files_supported: true` on enrolment and check-in.
Before running a job it reuses destination files whose size, MD5 and SHA-256
match the manifest, or downloads the pinned version from
`GET /api/rmm/agent/runs/{id}/files/{index}` using its bearer token. Downloads
are verified in a temporary file and at the final destination. Any failure
stops the run before the script starts; existing files survive failed downloads.
File-bearing runs are serialized and file preparation shares the run timeout.
Gitea credentials stay on MyPortal.

On Windows it also sends event logs: it asks `GET /api/rmm/agent/event-logs/config`
which logs to collect (Application and System, plus extras chosen per company
or device), reads new entries with `wevtutil` and posts them to
`/api/rmm/agent/event-logs`, remembering its place in `eventlog-cursors.json`.
On Linux and macOS the same call names log files (and `journal`, the systemd journal, or `unified`, serious events from the macOS unified log);
new lines are sent the same way, with the place kept in `logfile-cursors.json`. Files a
device does not have are skipped.
See `internal/eventlog` and `docs/wiki/administration/RMM Event Logs.md`.

For checks it asks `GET /api/rmm/agent/checks/config` what to measure (CPU,
memory, disks, network, ping targets, services, files, processes and installed programs) every five minutes and, while
the device has such checks, posts the measurements to
`/api/rmm/agent/checks/report` once a minute. A service check can have it start,
restart or stop the service. See `internal/checks` and
`docs/wiki/administration/RMM Checks.md`.

Every platform also sends a hardware and software inventory: once shortly after
the service starts, then whenever `GET /api/rmm/agent/inventory/config` says one
is due (daily, or when a technician presses **Refresh now** on the asset page).
See `internal/inventory` and `docs/wiki/administration/RMM Inventory.md`. On Windows,
Microsoft Store apps are sent with the source `store` and their `package_family`.

## Disk health and certificates

While a device has a **Disk health** check, `GET /api/rmm/agent/checks/config`
answers `"disk_health": true` and every check report carries `"disk_health"`: one
entry per physical disk with its name, model, serial, `healthy` (SMART passed,
`null` when unknown), status, wear percent, temperature, reallocated and pending
sectors and power-on hours, or an `error`. The agent reads disks at most every
30 minutes with `smartctl --scan -j` and `smartctl -a -j` (Windows without
smartmontools: `Get-PhysicalDisk` and `Get-StorageReliabilityCounter`). See
`internal/checks/diskhealth*.go`.

**Certificate expiry** checks are listed under `"certificates"` as
`{"source", "target"}`: `endpoint` (`host:port`, a TLS handshake with
verification on; when it fails the presented certificate is read from the
verification error), `file` (PEM or DER, up to 1 MB) or `store` (Windows
`Cert:\LocalMachine\My`, filtered by subject). The report's `"certificates"`
gives each target's subject, issuer, expiry (`not_after_utc`) and thumbprint, or
an `error`. See `internal/checks/certificates.go`.

## Proxmox VE

On a Proxmox VE host (it has `/etc/pve` and `pvesh`) the inventory snapshot gets
a `proxmox` section and, while the device has a **Proxmox VE** check,
`GET /api/rmm/agent/checks/config` answers `"proxmox": true` and every check
report carries it too: the pve-manager version, cluster quorum and nodes, every
guest in the cluster, this node's storage, `zpool list` health and the last ten
`vzdump` tasks (inventory adds the subscription and the count of pending apt
updates). Everything is read locally with `pvesh get ... --output-format json`,
`pveversion` and `zpool`, so no API token is needed. See `internal/proxmox`.

## SNMP

While a device has **SNMP** checks, `GET /api/rmm/agent/checks/config` lists the
network devices it polls under `"snmp"`: host, port, version (v1, v2c or v3), the
community string or v3 user, security level, protocols and passwords, and the
OIDs to read. The agent sends one SNMP GET per device each report (UDP, 3 second
timeout and one retry, up to 20 OIDs per request; `github.com/gosnmp/gosnmp`)
and reports each OID's value as text under `"snmp"` in the check report, or why
it could not be read. MyPortal compares the values. Credentials are only held in
memory for the poll and never logged. See `internal/checks/snmp.go`.

**Synology NAS** checks need whole tables, so the config lists those devices under
`"snmp_walks"`: the same connection fields, the `checks` (IDs) each device is read
for and the `roots` to walk. The agent walks them with GETBULK (GETNEXT for v1) and
reports every value it found under `"snmp_walks"` with the same `checks`, or an
error and no values when any part failed. A device is given 30 seconds and 2,000
values. MyPortal works out what the values mean.

Linux servers, Proxmox VE included, get the agent through the headless Linux
tray (`tray/installer/linux/install.sh`), which enrols the device and installs
the agent like the Windows and macOS tray apps.

## Patch management

Windows Update and Chocolatey policies run as built-in PowerShell jobs through the
existing runner, with policy targeting rechecked before dispatch. They appear in
Scripts run history. Missing Chocolatey installations are installed automatically
before company sources are synced and applications are installed. See
`docs/wiki/administration/RMM Patch Management.md` for scope, schedule and reboot behavior.
Deploy MyPortal and migration 491 to enable policies; no agent upgrade is required.

## Live tools

A technician can open **Live tools** on a device's asset page for an
interactive session without RustDesk or MeshCentral (remote desktop is not
part of this). MyPortal lists requested sessions in the job poll (`live`); the
agent connects back over a WebSocket to `/ws/rmm/agent/live/{id}` with its
bearer token, signs MyPortal's challenge when it has a registered key (see
*Agent key*), and MyPortal relays JSON between it and the technician's browser.
The agent advertises `live_tools_supported: true` on enrolment and check-in;
MyPortal only offers sessions to agents that do. See `internal/live`.

One session serves all of these, each streamed over the same socket:

- **Terminal** — a real shell on a pseudo console (PTY on Linux and macOS,
  ConPTY on Windows), running as the agent account. Up to four at once.
- **Task manager** — running processes with CPU, memory, user and threads,
  and ending a process (optionally its whole tree). The agent and PID 0/1/4
  are protected.
- **Service manager** — list services and start, stop, restart or change the
  start type (Windows services, systemd units, launchd jobs).
- **File browser** — browse drives and folders, rename, delete, make folders,
  and upload/download files in verified chunks (SHA-256).
- **Registry editor** (Windows) — browse hives, read and write values and
  create or delete keys, with the hive roots and top-level keys protected.
- **Disk usage** — a concurrent, ncdu/gncdu-style scan that totals every
  folder so large files and folders are easy to find, with drill-down and
  delete. Stays on the starting drive/filesystem by default.
- **Real-time CPU and memory** — per-core CPU, memory and swap/page-file use,
  network throughput, process count and uptime, sampled once a second.

Deploy MyPortal with migration 544 before updating agents. Nothing in a
session is stored beyond the live relay; only that a session happened, who
started it and when is audited.

## RustDesk idle stop

`internal/rustdesk` stops a RustDesk service that technicians left running.
Every minute, while MyPortal's `GET /api/rmm/agent/rustdesk/idle-config` gives a
non-zero `idle_stop_minutes` (`RUSTDESK_IDLE_STOP_MINUTES`, read every 15
minutes), the agent checks whether the RustDesk service runs and whether anyone
is connected: a RustDesk connection manager process (`--cm`, `--cm-no-ui`) or an
established RustDesk connection to a relay on port 21117. On Windows the process
and connection lookup runs in PowerShell only while the service is running; on
Linux it reads `/proc`; on macOS it uses `launchctl`, `ps` and `lsof`.

Once the service has run that long with no one connected, the agent sets a random
password through `rustdesk --password`, stops the service so it stays off after a
restart (Windows: startup type Manual; Linux: `systemctl disable`; macOS:
`launchctl disable` and `bootout`), and reports to
`POST /api/rmm/agent/rustdesk/idle-stop` for the audit log. A failed check never
stops RustDesk, and a failed stop is retried after another full idle period.
MyPortal's activation scripts turn the service back on for the next session.

## Develop

```sh
go test ./...
GOOS=windows go vet ./...
GOOS=darwin go vet ./...
go build ./cmd/myportal-rmm
```

## Temperatures

At service startup and every regular detailed check-in (every two hours),
the agent sends available endpoint temperature sensors in Celsius. Each reading
has an identifier, sensor name and hardware name. Collection is bounded to 20
seconds and 256 sensors; missing hardware, inaccessible sensors and failed reads
never prevent check-in. macOS currently reports collection as unsupported.

Linux reads hwmon sensors from sysfs, falling back to ACPI thermal zones when
hwmon is absent.

Windows reports collection as unsupported. Earlier Windows agents used
LibreHardwareMonitor with the PawnIO kernel driver, and machines running them
crashed with `SYSTEM_THREAD_EXCEPTION_NOT_HANDLED` (0x7E). At service startup the
agent now removes PawnIO if it is registered: it runs the registered uninstall
command (adding `-silent` if it is missing) and confirms the registration is gone. This
also removes PawnIO that other software installed. The agent also deletes the
`%ProgramData%\MyPortal RMM\LibreHardwareMonitor` folder. Removal runs in the
background with a two-minute limit. Failures are logged, leave check-in working
and are retried at the next service start.

MyPortal keeps the latest snapshot for the asset's Scripts section. It ignores
temperatures from Windows agents, including older ones that still send them, and
hides temperatures for Windows assets. It also stores
temperature samples in the existing stats database independently of enabled
checks, and displays sensor graphs in Machine stats with its 24-hour, 7-day and
30-day ranges and configured retention. History uses server receipt time and the
configured stats sample period. If the stats database is unavailable, check-in
and the latest snapshot still work. Missing readings do not become zero-degree
samples. Older agents and job polling preserve the last snapshot and its timestamp.
Deploy MyPortal and migration 487 before updating agents.

The `myportal-rmm verify` command checks that the agent service is running and
sends an authenticated check-in using its saved enrolment. The tray uses this
after repairs and reports failure if either check fails.

### Chocolatey application catalog and company sources

Deploy MyPortal with migration **494** before updating the RMM agents. Missing
Chocolatey installations are installed automatically before source sync. Patch management browses and
searches the stable Chocolatey community catalog. Selecting an application fills
its package ID and display name; adjust the display name to match device inventory.
The asset Software table checks visible rows against that catalog and offers
**Upgrade** for a unique exact name/package match with a newer numeric version.
Ambiguous names, unknown version formats, per-user applications, and versions
already current or newer are not automatically upgraded. One-off upgrades are
verified against current inventory again at dispatch and appear in Scripts run
history. They do not reboot the device.

Package selection on the asset page and Script automation offers Install,
Upgrade and Uninstall modes, an optional Force flag, and Ignore pending reboots
(checked by default). Unticking the latter defers the action while a reboot is
pending. Upgrade refuses to install missing packages; Uninstall uses local
metadata without requiring the package to remain in an enabled feed. Package
pushes record these options in run history and never request a device restart.

Define available repositories in MyPortal's `.env` (or process environment):

```dotenv
CHOCO_SOURCE_DEFAULT='-n=chocolatey -s="https://community.chocolatey.org/api/v2/"'
CHOCO_SOURCE_CUSTOM='-n=nexus -s="https://repo.example.com/repository/chocolatey/" -u username -p "password with spaces"'
CHOCO_SOURCE_CUSTOM1='-n=internal -s="https://packages.example.com/chocolatey/"'
CHOCO_SOURCE_CUSTOM2='-n=another -s="https://another.example.com/chocolatey/"'
```

Enabled numbered sources are tried in numeric order (`CUSTOM1`, `CUSTOM2`,
`CUSTOM3`, and so on), followed by unnumbered `CUSTOM`, with `DEFAULT` last.
Disabled sources are skipped. Agents assign and verify positive Chocolatey source
priorities in that order during daily checks and before app management. Package
lookups use the first enabled source containing the package, even if a later feed
has a newer version. Installation is pinned to the selected version; Chocolatey
uses the configured source priorities to resolve that version and its dependencies.
Default is used only when no preferred source contains the package; a repository
error stops the job instead of silently changing feeds.

`CUSTOM` and any positive numbered suffix are supported, including gaps. Source
names (`-n`) must be unique. Default is always enabled for every company as the
lowest-priority fallback; each Custom source is disabled until enabled for that
company. Company administrators can manage the Custom toggles at
`/admin/companies/{company_id}/chocolatey-sources`; super admins also see them in
the company edit settings. Names are displayed, and URLs/passwords stay out of
those settings and audit records. Store real credentials only in the deployment
ENV, not in version control. Shell-quote values containing spaces; source strings
are parsed as data and never evaluated as commands.

The Windows RMM agent checks sources on startup and every 24 hours without
requiring a patch policy or queued action, retrying failures after 15 minutes.
Before app management it fetches current company sources again, reconciles and
verifies them under the same mutex as app installation, and stops on failure.
If Chocolatey is missing, the job first installs it using the official installer
at `https://community.chocolatey.org/install.ps1`. Installation and source sync
must both succeed before an application can be installed. Devices need outbound
HTTPS access to that installer and its package downloads, plus the enabled feeds.
Repositories outside the enabled company list are disabled, including locally
added repositories. Enabled sources are recreated to apply URL and credential
changes. All-disabled companies perform no app management. Source definitions
and credentials are refreshed at dispatch as well for older agents running new
portal jobs; **the updated agent is required for the independent daily check**.

Catalog listings and asset upgrade checks use stored Chocolatey matches for
applications currently listed in Software on active Windows agents (migrations
**496** and **497**). The **Update Chocolatey app list** scheduled task is created
by default (daily at 04:23 in the scheduler's time zone). It deduplicates installed
application names across devices and versions, then searches Chocolatey for each
name. Only an unambiguous, exact package ID or title match is saved; missing and
ambiguous matches are skipped. It does not enumerate the public repository.

Super admins can run, reschedule, disable or delete the task under **Admin →
Scheduled tasks**, or recreate it with the **Update Chocolatey app list** command.
A failed lookup keeps the previous list; a successful refresh removes matches no
longer in the current inventory. Task results report applications checked,
matched, unmatched and ambiguous, plus packages stored and removed. Searches in
the portal use only the stored matches, including before the first refresh,
when the list is empty. Run the task after receiving the first Software inventory.

Installation/version resolution still uses the company's enabled feeds. A
private-only company therefore needs matching packages in its own feed.
The portal needs outbound HTTPS access to `community.chocolatey.org` for catalog
listings.
