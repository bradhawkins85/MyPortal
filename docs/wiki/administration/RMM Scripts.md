# RMM Scripts

**Scripts** (left menu → Scripts, `/rmm/scripts`) runs PowerShell, Bash and zsh scripts on a
company's devices through the MyPortal RMM agent, and shows each run's exit code, output and
any values the script sent back.

Scripts are written and reviewed in a **Gitea** repository. MyPortal loads each script, works
out which values it needs, and gives technicians a field for each one when they run it. The only
thing MyPortal writes to the repository is its folder layout (see
[Repository layout](#repository-layout)).

Scripts can be pushed manually, run on a schedule, or run automatically when the RMM agent is
first installed on a device (see [Schedules and onboarding](#schedules-and-onboarding)). They
also switch on RustDesk and MeshCentral for [Remote Control](Remote%20Control.md). Windows
devices also send their event logs to MyPortal (see [RMM Event Logs](RMM%20Event%20Logs.md)),
every device sends its hardware and installed software (see [RMM Inventory](RMM%20Inventory.md)), and
[RMM Checks](RMM%20Checks.md) watch disk space, CPU, memory, services and more.
[Patch management](RMM%20Patch%20Management.md) configures scoped Windows Update,
Chocolatey application updates and reboot policies. [Live tools](RMM%20Live%20Tools.md)
open a real-time terminal, task manager, service manager, file browser, registry editor,
disk usage scanner and CPU/memory monitor on a device.

## Gitea

### The bundled Gitea

The bare-metal installer and the Docker installer both run a Gitea for you, so scripts work
straight after installing:

- Gitea is served at **`/gitea`** on the portal's own address, for example
  `https://portal.example.com/gitea/`. Choose **Open Gitea** on the Scripts page to go there.
- The installer creates a Gitea administrator called `myportal`, a private repository
  `myportal/rmm-scripts`, and a token for MyPortal that can write to repositories (so MyPortal can
  create its folders), and fills in the `GITEA_*` settings
  below. The administrator's password is in `/etc/gitea/admin-credentials` (bare metal) or
  `/opt/myportal-docker/gitea-admin.txt` (Docker). Technicians don't need it: they sign in with
  MyPortal (see [Signing in to Gitea](#signing-in-to-gitea)).
- Self-registration is off. Public repositories can be read without signing in; the script and `Private-Files` repositories stay private.
- Repository uploads accept all file types up to **1 GB (1024 MiB) per file**, including
  installers and other supporting files. This limit is applied on install and upgrade for
  both bare-metal and Docker deployments. An external Gitea server needs its own upload
  and reverse proxy limits configured separately.
- Every upgrade checks Gitea: it is installed if missing, moved to the Gitea version the release
  ships with, and its address follows `PORTAL_URL`. Its data is kept, and a Gitea problem never
  stops a MyPortal upgrade (the next one retries).
- Backups include Gitea's data (`gitea-*.tar.gz`; see [Backups](Backups.md)).

On bare metal Gitea runs as the `gitea` service (`systemctl status gitea`) with its data in
`/var/lib/gitea`. On Docker it is the `gitea` container (`myportal-docker logs gitea`) with its
data in the `myportal_gitea_data` volume.

To use your own Gitea server instead, set `GITEA_BASE_URL` (and the other settings below) to it;
the installers then leave Gitea alone. Set `GITEA_PROVISION=false` to stop them running Gitea
without connecting another one.

### Public Files and Private Files

Besides the script repository, the installers keep two file repositories under the same owner:

- **`myportal/Public-Files`** is public. All staff and users can open **Downloads** in the
  menu (`/downloads`), and anyone with the repository link can browse and download files
  without signing in. Technicians with **Script editing → Write**, including super
  administrators, can upload files using Gitea's **Add file → Upload file** action. Share a
  file's **Raw** link for a direct download.
- **`myportal/Private-Files`** is private, with a `Common/` folder and a folder per company
  under `Companies/` (see [Repository layout](#repository-layout)). It has no public link:
  its files reach endpoints only when a script lists them with **Add file** (see
  [Associated files](#associated-files)). Technicians get the same read or write access to it
  as to the script repository, so they can upload files there.

Installations made before this change had a public repository named `Public`; the next install
or upgrade renames it to `Public-Files`, and Gitea redirects old links to the new name.
MyPortal also moves an existing `Files/` folder from the script repository into
`Private-Files` (files over 50 MB stay behind and are logged so you can move them by hand) and
updates script file associations to the new paths. Runs queued before the move must be queued
again.

Changes to technician roles update access to both repositories during the usual account
reconciliation, and existing technicians receive access on their next visit or background
check. For an external Gitea server, create a public repository named `Public-Files` (allow
anonymous repository viewing) and a private repository named `Private-Files`, both with a
`main` branch under the configured script repository owner; the installers leave external
servers alone.

### Signing in to Gitea

Technicians open the bundled Gitea already signed in with their MyPortal account; there is no
separate Gitea password. Who can sign in is set by the **Script editing** permission (RMM group)
in Administration → Roles:

| Script editing | In Gitea |
| --- | --- |
| No access | The Gitea sign-in page; **Open Gitea** is hidden on the Scripts page |
| Read | Can view and download the script repository |
| Write | Can change scripts and create branches; only super administrators merge pull requests into the main branch |

Super administrators always have write access. The permission covers the whole repository,
including every company folder, and any one of a technician's company roles is enough.

Technicians with write access can change every script in `Common/` and in the company folders,
but not the `.myportal-company` files that link each folder to its company, or the files at the
top of the repository. Without that, a technician could link a folder to another company and
run its scripts on that company's devices. Every ten minutes MyPortal sets a branch protection
rule on the scripts branch and on `Private-Files` so that only super administrators who have
opened Gitea, and MyPortal's own account, can change those files or merge pull requests.
Renaming or deleting a company folder therefore needs a super administrator. The rule replaces
the push and merge settings of any rule you made yourself for that branch; other settings, such
as required approvals, are kept. A super administrator who opens Gitea for the first time can
change the link files once the next ten-minute check has run.

- The first visit creates the technician's Gitea account, named after the start of their email
  address and their MyPortal user id (for example `jsmith-12`), and adds it to the script
  repository.
- Gitea keeps no session of its own for these accounts. Signing out of MyPortal, or losing the
  permission, signs the technician out of Gitea on their next click.
- Every ten minutes MyPortal also lowers or removes the account's repository access to match the
  technician's roles, which stops any access token they created in Gitea from reaching the
  scripts.
- The `myportal` administrator still signs in with its password.

This works through the proxy that serves `/gitea`: it asks MyPortal who is signed in and passes
that to Gitea, which accepts it only from the proxy. It needs the bundled Gitea; a Gitea server
you connect yourself keeps its own accounts.

### Connecting another Gitea server

1. Create a repository in Gitea for your scripts and a personal access token with the
   `write:repository` scope. A read-only token still loads scripts, but MyPortal cannot create
   its folders and sync shows a warning.
2. Set these values in `.env` (the **Gitea scripts** module, `gitea`, is on by default under
   Administration → Modules):

   | Setting | Meaning |
   | --- | --- |
   | `GITEA_BASE_URL` | Address of your Gitea server, e.g. `https://git.example.com` |
   | `GITEA_PUBLIC_URL` | Address technicians open, when it differs from `GITEA_BASE_URL` (a path such as `/gitea` is relative to the portal) |
   | `GITEA_API_TOKEN` | Token with `write:repository` access to the repository |
   | `GITEA_SCRIPTS_REPOSITORY` | `owner/name` of the repository |
   | `GITEA_SCRIPTS_BRANCH` | Branch to load (default `main`) |
   | `GITEA_SCRIPTS_PATH` | Optional folder inside the repository that holds `Common` and `Companies`; leave blank for the repository root |
   | `GITEA_VERIFY_SSL` | `false` only for a self-signed test server |
   | `GITEA_WEBHOOK_URL` | Optional: MyPortal's address as your Gitea server reaches it, for push webhooks; defaults to `PORTAL_URL` |

3. On the Scripts page, a super admin chooses **Sync from Gitea** once. After that, changes load
   on their own (see *Automatic updates* below).

Sync loads every `.ps1`, `.sh`, `.bash` and `.zsh` file (up to 1 MB) in the folders below.
Subfolders become groups in the library. Unchanged files are skipped, and a script deleted from
Gitea disappears from the library while its past runs keep the exact version that ran.
Sync also refreshes the list of `Private-Files` files offered by a script's **Add file** editor.

### Automatic updates

MyPortal registers a push webhook on the scripts repository and on `Private-Files`, so adding,
editing or deleting a script, or uploading, moving or deleting a stored file, updates MyPortal a
few seconds later without **Sync from Gitea**. Pushes that arrive together share one refresh.
The webhooks are checked every ten minutes and recreated if someone removes them, and only
pushes to the configured branch count. `Public-Files` needs no webhook: its downloads are served
straight from Gitea.

Gitea signs each delivery with a secret derived from `SESSION_SECRET`; MyPortal ignores unsigned
or wrongly signed requests. The webhook needs `PORTAL_URL` (or `GITEA_WEBHOOK_URL`) to be set.
The bundled Gitea is configured on install and upgrade to allow webhooks to the portal's own
address (`[webhook] ALLOWED_HOST_LIST`); the Docker installer points it at its internal proxy.
For a Gitea server you manage yourself, allow MyPortal's host in its `ALLOWED_HOST_LIST` if it
resolves to a private address. **Sync from Gitea** still works at any time, for example if a
delivery was missed while MyPortal was offline.

### Repository layout

MyPortal keeps these folders at the top of the repository (or of `GITEA_SCRIPTS_PATH`):

- **`Common/`**: scripts any company can run. Organise them in subfolders as you like.
- **`Companies/`**: one folder per MyPortal company, for example `Companies/Contoso Ltd/`.
  Scripts in a company's folder, and its subfolders, are offered and run only on that company's
  devices.

The **`Private-Files`** repository has the same layout for the files scripts deploy:

- **`Common/`**: files shared across companies, such as installers, executables, documents
  and supporting scripts.
- **`Companies/`**: one folder per MyPortal company for its stored files, for example
  `Companies/Contoso Ltd/`. These folders have their own `.myportal-company` markers, so
  they can be renamed independently of the script folders.

MyPortal creates these folders itself, along with a folder for every company, on each sync and
every ten minutes, so a new company gets its folder without anyone touching Gitea. Archived
companies do not get a new folder. Git cannot store an empty folder, so each company folder
holds a small `.myportal-company` file that records which company it belongs to; leave it in
place. Because of that file a super administrator can rename a company folder in Gitea and it stays linked. A
folder you make yourself under `Companies/` is linked to the company with the same name.
The same folder maintenance applies to `Private-Files`.

Upload and download stored files directly in Gitea. The bundled Gitea allows all repository
upload types, including `.exe` and `.vbs`, on both bare-metal and Docker installations.
This uses `[repository.upload]` settings `ENABLED = true` and `ALLOWED_TYPES = */*`, applied
on install and upgrade. Gitea applies these settings to the whole instance; file size and
upload count limits still apply (by default 50 MB per file and five files per upload).
For an externally managed Gitea server, configure these settings in its `app.ini` and restart
Gitea yourself.

Files in `Private-Files` are not imported into MyPortal's runnable script library, even when
they have a supported script extension. The existing **Script editing** permission controls
access to the whole repository, including all stored company files; company folders organise
files and do not restrict who can view them in Gitea.

Scripts anywhere else in the repository, and scripts in a `Companies/` folder that matches no
company, are not loaded; sync lists them as skipped.

Installations set up before this layout was added gave MyPortal a read-only token. With the
bundled Gitea, the next install or upgrade replaces that token with one that has the
`write:repository` scope. With another Gitea server, Sync and the file editor say the token
needs write access: create a new token with the `write:repository` scope (Gitea → Settings →
Applications) and put it in `GITEA_API_TOKEN`. Then move existing scripts into `Common/` or a
company folder.

## Writing scripts

### Associated files

Open a script in **Scripts**, then use its **Files** section to add a `Private-Files` file and
an absolute endpoint file path, including the filename. The editor lists the files this script
can use from the stored `Private-Files` list, so it opens quickly even on large repositories.
The list refreshes by itself when files are added, moved or deleted in `Private-Files` (see
*Automatic updates*); **Sync from Gitea** refreshes it on demand and also creates any missing
`Private-Files` folders.
Queueing a run still checks each file in Gitea. **Script editing → Write** permission
is required to add, edit or remove these associations. They are stored in MyPortal and kept
when the script is synced again.

For example, associate `Common/setup.exe` with `C:\Tools\setup.exe`, then have the
PowerShell script use `C:\Tools\setup.exe`. A shell script might associate
`Common/helper.sh` with `/opt/myportal/helper.sh`. Paths are relative to the top of
`Private-Files`; `GITEA_SCRIPTS_PATH` applies only to the script repository.

- Common scripts can use files under `Common/`. Company scripts can also use files under
  their own company's folder in `Companies/`, including folders linked by a
  `.myportal-company` marker. Files from another company cannot be associated or delivered.
- Common scripts can also use a company's files through `Companies/{company}/`, for
  example `Companies/{company}/setup.exe`. The file picker lists the files of the
  company you are viewing in this form. Each run uses `{company}` as the folder of the company
  it runs for, so every company that runs the script needs its own copy of the file; a run
  for a company without it fails before the script starts.
- Each script may associate up to 20 files, up to 50 MB each. Every destination must be a
  different absolute local path for the endpoint's operating system. Windows paths must
  include the drive letter. UNC paths, relative paths and `..` are rejected.
- When a run is queued, MyPortal reads each Gitea file and calculates its MD5, SHA-256 and
  size. The run keeps that exact Git file version, so a later Gitea update does not change an
  already queued run's files.
- If Gitea omits a file's content because of its blob API size threshold, MyPortal
  downloads the raw file at the queued commit and verifies its Git hash. No Gitea
  size-setting change is needed for files within the 50 MB limit. Runs queued before
  commit pinning was added must be queued again if Gitea omits their file content.
- Before starting the script, the RMM agent compares the file already at each destination
  with the queued checksums and size. Matching files are reused without a download.
  Missing or different files are downloaded through MyPortal with the agent's token;
  endpoints never receive Gitea credentials.
- Downloads go to a temporary file beside the destination. The agent checks the downloaded
  size, MD5 and SHA-256 on disk before replacing the destination, and checks the final file
  again. An interrupted or corrupt download leaves the previous file intact and prevents
  the script from starting. Parent folders are created automatically. Existing file
  permissions are preserved; new files use owner-only read, write and execute permissions
  on Unix. Prepared files remain at their destinations after the script ends.
- All required files must be ready before the script runs. Preparation is included in the
  run timeout. File-bearing runs execute one at a time on an endpoint to prevent concurrent
  runs from replacing one another's dependencies. Run output records whether each file was
  reused or downloaded and verified.

Install the updated RMM agent on endpoints before using associated files. Agents advertise
support at enrolment and check-in; MyPortal refuses file-bearing runs for older agents.
Manual, scheduled, onboarding, tray, event log and check-triggered runs all use this flow.

The file APIs are:

| Method and path | Purpose |
| --- | --- |
| `GET /api/rmm/scripts/{id}/files` | List saved associations and available `Private-Files` paths; requires Script editing write access |
| `PUT /api/rmm/scripts/{id}/files` | Replace the list with `{"files": [{"source_path": "Common/setup.exe", "destination": "C:\\Tools\\setup.exe"}]}`; an empty list removes all associations |
| `GET /api/rmm/agent/runs/{id}/files/{index}` | Download the pinned file at the zero-based index; requires the assigned agent's bearer token and a non-expired dispatched or running job |

### Parameters

PowerShell scripts use a normal `param()` block. MyPortal reads each parameter's type,
default, `Mandatory`, `ValidateSet` choices, and its help from comment-based help
(`.PARAMETER`), `HelpMessage`, or a comment on the line above or beside it.

```powershell
<#
.SYNOPSIS
  Checks free disk space.
.PARAMETER Drive
  Drive letter to check.
#>
param(
    [Parameter(Mandatory)] [string] $Drive,
    [int] $MinFreeGB = 10,          # Warn below this
    [ValidateSet('Low', 'High')] [string] $Level = 'Low',
    [switch] $Force
)
```

Bash and zsh have no param block, so declare one with the same syntax in the comment header
at the top of the script. The agent passes the values as `--Name value` pairs in this order; a
switch that is on is passed as `--Name` alone, and list values are joined with commas.

```bash
#!/bin/bash
# Restarts a service and reports its status.
#
# param(
#   [Parameter(Mandatory)] [string] $Service,  # Service to restart
#   [int] $Wait = 5
# )
```

Field types: text, whole number, number, yes/no (`[bool]`), switch, choice (`ValidateSet`),
list (`[string[]]`) and secret (`[securestring]`, `[pscredential]`, or any name containing
password, secret, token or API key). Secrets are shown as a password box and masked in run
history.

### Environment variables

Environment variables are found automatically: `$env:NAME` in PowerShell, and `$NAME`,
`${NAME}` or `${NAME:-default}` in Bash and zsh (upper-case names only). Variables the script
sets itself before reading, and standard system variables such as `PATH` or `TEMP`, are not
offered.

### Returning values to MyPortal

A script can update **asset custom fields** (Administration → Asset custom fields) on the
device it ran on, and **company variables** (Edit company → Variables) of the device's company.
Either print lines like:

```powershell
Write-Output "##myportal[asset.BitLocker Status]=On"
Write-Output "##myportal[company.Tenant ID]=contoso"
```

or write JSON to the file named by the `MYPORTAL_RESULT_FILE` environment variable, as a list
or grouped by scope:

```json
[{"scope": "asset", "name": "BitLocker Status", "value": "On"}]
```

```json
{"asset": {"BitLocker Status": "On"}, "company": {"Tenant ID": "contoso"}}
```

A script can only set values it declares: its own source must contain the
`##myportal[scope.Name]` marker for each value, as in the `Write-Output` lines above. A script
that writes the result file instead declares its values in a comment:

```powershell
# ##myportal[asset.BitLocker Status] ##myportal[company.Tenant ID]
```

Undeclared values are skipped and listed on the run, so a compromised device cannot change
other fields or variables. MyPortal fills field and variable values into a script's inputs as
plain text, so a value that looks like `{{…}}` is never expanded.

Names match the field or variable name, ignoring case. Checkbox fields take `true`/`false`,
and date fields take a `YYYY-MM-DD` date. Values for names that don't exist, and image fields,
are skipped and listed on the run, so create the field or variable first.

Remote control activation scripts also print `session` values, such as a RustDesk ID; see
[Remote Control](Remote%20Control.md).

The agent also sets `MYPORTAL_RUN_ID` for every run.

### Drafting a script with AI

**Scripts → Actions → Draft a script with AI** writes a first draft from a plain-English
description. Say what to check, what to change and what to report back, choose the language and
select **Write script**. You need permission to run scripts.

The draft is only shown on the page. MyPortal does not save it or run it: read it, copy it, try it
on one device and commit it to Gitea like any other script. Leave passwords and customer names out
of the description.

### Lines to check

A script's page, and every AI draft, lists risky lines with their line numbers: erasing disks,
deleting folders or backups, turning off protection, running code straight from the internet,
passwords written into the script, restarts, new admin accounts and so on. These are fixed checks,
not AI. An empty list does not mean the script is safe, so still read it.

## Browsing scripts

The Scripts page is laid out like **Edit company**. The list on the left shows the Gitea folders
as a tree (for example **Common** › **disk**), each with the number of scripts inside. Folders
start collapsed, apart from the ones holding the open script; select a folder to expand or
collapse it, or use **Expand all** and **Collapse all**. Typing in **Find a script** opens the
folders with matching scripts and hides the rest. It looks at each script's name, path and
description, not its type, so "power" doesn't list every PowerShell script. Clearing it (or pressing Esc) puts the folders
back as they were. On wide screens the list stays in place while the script details scroll. **Overview** shows the totals, recent
runs and the devices with the RMM agent. Choose a script to see, on the right:

- **Description**, from the script's comment-based help (`.SYNOPSIS`) or leading comment, with
  its default timeout and when it was last synced.
- **AI summary**: what the script does on the device, what it leaves behind and anything to
  check before running it. It is written with the Ollama module the first time a technician
  with write access opens the script, and again once the script changes in Gitea. Choose
  **Regenerate** to write a new one. Without the Ollama module the card says so.
- **Inputs**: the parameters and environment variables it asks for, their types, defaults
  (sensitive defaults are hidden) and help text.
- **Usage and recent runs**: everywhere the script is linked to run (schedules, onboarding
  steps, checks — as the test or as a failure action — event log rules, script result rules
  that run it as the follow-up, patch policies, ticket automations, tray menu items, health check fixes and
  remote control activation), each with its scope, whether it is on and a link to edit it;
  how many times it ran in the last 90 days and when it last ran; and its latest runs.
  Super admins see every company's links and runs (with a Company column); technicians see
  links that reach the selected company (every-company links included) and that company's
  runs. A script with nothing switched on that runs it and no runs in 90 days is flagged as
  possibly no longer needed.
- **Script**: the source devices receive, as loaded at the last sync, with **Copy** and, for
  technicians who can sign in to Gitea, **Edit in Gitea**.

## Timeouts and platforms

Each script has its own **Offline wait timeout** on `/rmm/scripts`. Super
administrators can choose at least one minute, or **0 for Forever** (the default).
This controls how long a queued script waits for an offline agent to collect it:
300 minutes allows five hours; 2880 minutes allows two days. Once that window
expires, the script will not run when the device returns.

Technicians can override **Offline wait timeout** when running a script or saving
a schedule or onboarding step. Leave it blank to inherit the script's current
setting; enter 0 to wait forever even if the script has a finite default. These
settings survive Gitea sync. Existing queued runs retain the wait selected when
queued. A schedule does not queue another copy while its previous run is pending.

**Execution timeout** is separate. Super administrators set each script's default
(1 to 240 minutes, ten by default) on the script's page; technicians can override it
when running or scheduling, and the setting survives Gitea sync. It starts when
the agent collects the script, regardless of how long the script waited offline.
For example, a script can wait two days and still have a ten-minute execution
limit. MyPortal allows five extra minutes for the agent to report the result.
Forever applies only to the offline wait and needs no agent update.

Open each script to set its **Allowed platforms**: Windows, Mac, Linux or BSD.
PowerShell scripts default to Windows; Bash and zsh scripts default to Mac and Linux.
These settings survive Gitea sync. Clear all platforms to prevent execution everywhere.
Device script pickers show only compatible scripts, and script device selectors and
scheduled targets exclude incompatible platforms. Onboarding skips incompatible steps
and continues. The server checks platform permissions again before dispatching queued
runs. A compatible shell must still be installed, including PowerShell (`pwsh`) on
Mac/Linux if you explicitly enable a PowerShell script there.

## Running a script

Scripts default to **Sequential** execution on each device. A super administrator
can open a script, choose its **Execution mode**, and select **Save execution setting**:

- **Sequential** waits for active sequential and parallel scripts to finish, runs
  alone, and keeps later ordinary scripts queued. Use this for tasks such as chkdsk
  and defrag that must not overlap.
- **Parallel** shares up to four ordinary agent slots with other parallel scripts
  and waits behind earlier sequential scripts.
- **Run Anyway** bypasses the queue and starts regardless of other active scripts,
  even when all four ordinary slots are occupied. Other scripts do not wait for it.
  Use this for scripts that have no impact on other tasks or urgent actions such as
  rebooting. A reboot may interrupt other running scripts.

Each device has its own queue. These modes apply to manual and scheduled runs;
onboarding always runs sequentially, overriding the script's mode. Settings apply
to newly queued runs and survive Gitea sync. Existing scripts remain sequential
unless an administrator changes their mode.

Run Anyway requires migration 495 and an updated RMM agent. Deploy MyPortal first,
then update agents. An older agent fails a Run Anyway run with an update message.
Sequential and parallel scripts continue to work on older agents. Run Anyway still
verifies script checksums and required files and applies the configured timeout;
it bypasses the ordinary file-preparation lock, so choose it only when associated
file destinations can also be used independently.

Choose **Run** on a script, **Run a script** at the top of the page, or **Run script** on
an asset's page. Then:

1. Tick the devices to run it on. Assets without an agent are also listed, labelled **Waiting for RMM agent**.
2. Fill in each field with a value, or pick **Use a variable…** to insert a MyPortal variable
   such as `{{asset.custom.BitLocker}}`, `{{company.variables.Tenant ID}}`, `{{asset.name}}` or
   `{{company.name}}`. Variables are filled in separately for each device, so one run can give
   every device its own value. Leaving an optional field empty uses the script's default.
3. Set how long the script may run before the device stops it.
4. Choose who it runs as under **Run as**.
5. Under **When**, keep **Now** to send it straight away, or choose **Later** and pick a
   date and time (in your own time zone) — for example to reboot a server at 4am — then
   select **Schedule script**.

### Run a script later

A script run with **When** set to **Later** is queued straight away, with the values
and variables captured as usual, but no device collects it before the chosen time.
Until then the run history shows it as **Scheduled for** that time, and it can be
cancelled there like any queued run. At the chosen time it joins the device's queue
like a script run then, following the script's execution mode; an offline device
collects it when it next connects. The **Offline wait timeout** starts at the
scheduled time, not when you scheduled it. A time can be chosen up to a year ahead.

For a script that should run again and again, use a [schedule](#schedules) instead.

### Queue before the agent is installed

Technicians can queue scripts from an asset's **Scripts** card or the script library
before the RMM agent is installed, including while the asset is offline. The run
appears in history as **Queued** and can be cancelled there. Installing the agent
is a separate action; queueing a script does not install it.

When an active agent for the same asset and company connects and polls for work,
it collects the pending runs through the normal device queue. The script content,
entered values and resolved variables are captured when queued. Platform, shell,
associated file paths and agent capabilities are checked before execution; an
incompatible script is not sent to the device.

The **Offline wait timeout** starts when the script is queued (or at its
scheduled time when run later), including time waiting for installation. Choose **Forever** (0) to wait indefinitely, or set a
limit so the run expires if the agent does not collect it in time. The execution
timeout starts separately when the agent collects the script.

### Run as System or the logged in user

Every manual run, schedule and onboarding step has a **Run as** setting:

- **System** (the default) runs the script as the agent's own account: LocalSystem on
  Windows, root on macOS and Linux. Use it for installs, services, machine-wide settings
  and anything that needs administrator rights.
- **Logged in user** runs the script as whoever is signed in to the device, with their
  rights, profile, `HKEY_CURRENT_USER`, mapped drives and environment. On Windows the
  agent uses the user at the console, or the first active Remote Desktop session when
  nobody is at the console, and starts the script hidden on that user's desktop. On macOS
  it uses the owner of the console; on Linux, the active graphical session on `seat0`.
  If nobody is signed in, the run fails with *No user is logged in on this device* rather
  than running as System. Associated files are still downloaded by the agent's own
  account before the script starts, so put them where the user can read them.

Each script also has a **Default Run As**, System unless a super admin changes it. Open
the script, choose **Default Run As**, and select **Save Run As**. The run form starts
on the script's default, and the API uses it when a request leaves `run_as` out. Runs
that do not choose an account (event log rules, script result rules, health check
remediations, the tray menu, remote control activation and ticket automations without
**Run as**) use the script's default too. Schedules and onboarding steps keep the account
they were saved with; changing the default affects only ones you save afterwards.

The choice is saved with schedules and onboarding steps, captured on each queued run,
shown in the run's details, and kept when you **Retry** a run. Patching and Windows
Update jobs always run as System.

Running as the logged-in user needs migration 508 (the script default needs 530) and an updated RMM agent: agents report
`run_as_user_supported: true` on check-in. Deploy MyPortal first, then update agents. An
older agent fails a **Logged in user** run with an update message instead of running it as
System. System runs work on every agent.

The panel on the right shows what each device receives. Values are encrypted until the device
collects them and are deleted when the run finishes.

A run is **Waiting for device** until the device collects it, then **Sent**, **Running**, and
finally **Completed** (exit code 0), **Failed**, **Timed out**, or **Aborted**. A run the device has not
collected within 24 hours **expires**. Choose **Cancel** in the asset's Scripts list (or in a
run's details) while it is still **Waiting for device**. Once the agent has picked it up
(**Sent** or **Running**), choose **Abort** instead: the run is marked **Aborted** at once, so
scripts queued behind it can start, and the agent stops the script, including the programs it
started, and skips everything it has not done yet. A step it is part-way through (such as a
DISM cleanup) is not rolled back. The agent normally stops the script within a few seconds;
agents older than this change keep running it to the end, but its result is ignored.
Choose **View** on a run to see its output, errors, the values sent, and which custom values
were updated.

On the asset's Scripts list, a run that is **Scheduled** for later offers **Run now**, and a run
waiting behind another script on the same device offers **Run next**. Either moves the run to the
front of the device's queue (dropping any scheduled time) and marks it **next in line**; it starts as
soon as the device is free, ahead of other queued scripts. A script the device is already running
is not stopped; choose **Abort** on it if the new run must start straight away. When several runs are
moved to the front, the one moved most recently runs first. Each move is recorded in the audit log.

Each time the agent asks for work it also tells MyPortal which runs it is still executing. A run
MyPortal shows as **Sent** or **Running** that the agent no longer has (the agent service or
the device restarted mid-script, or the agent could not deliver the result) is marked
**Failed** straight away, keeping any output already received, instead of blocking the device's
queue until the script's timeout runs out. The agent retries sending a result for up to 30
minutes, so a MyPortal restart does not lose it. This needs the updated agent; with older agents
such runs still end as **Timed out** once the script's timeout and five minutes have passed.

**Retry** is available for **Expired**, **Timed out**, **Failed**, and **Aborted** runs. It opens the run
editor with the original device, timeout, run as setting and saved inputs selected. Review the values and
re-enter any secret values typed directly into the previous run; variable references are
kept and resolved again. Retrying uses the current script and creates a new manual attempt,
keeping the original result in history. Run, run now/next, retry, cancel and abort actions require Scripts write access.

Built-in actions that have no saved script, such as commands, software deployments, patching and
application upgrades, Windows Update scans and installs, printer scans and printer changes, tray agent
repairs and agent uninstalls, also offer **Retry** when they fail, time out, expire or are aborted.
It sends the action to the device again exactly as before, without opening the editor, and the new
attempt appears at the top of the list (a software deployment's page follows the new attempt).
Each failure can be retried once, for 7 days; after that, start the action again from where it was
started. Patch jobs are still checked against the current policies and Chocolatey sources when the
device collects them. Remote control sessions are not retried this way; choose **Connect** to start
a new session. Retry appears in both the asset's Scripts list and **Recent runs** on the Scripts page,
which also offers **Run now** and **Run next** for waiting runs.

### Execute a command

To run something that is not a saved script, open the device's asset page and choose
**RMM** > **Execute command**. Pick the shell (**PowerShell** or **Command Prompt** on
Windows; **Bash**, **Zsh**, or **PowerShell** where `pwsh` is installed on macOS and
Linux), type the command, and choose **Run as** **System** or **Logged in user** as for
a script. Several lines run as one script, and the exit code of the last command is the
run's exit code. The run opens in the result viewer with live output, appears in the
device's script history as **Command**, and shows the command under **Values sent**.

Commands need the same Scripts write access as running a script, and every command is
recorded in the audit log (`rmm.command.run`) with the shell, run as setting and the
command text. Command Prompt needs an updated RMM agent, which reports `cmd` among its
shells; an older agent refuses with an update message. Commands have no parameters or
associated files and cannot be retried; run them again instead.

## Schedules and onboarding

Choose **Schedules and onboarding** on the Scripts page (`/rmm/automation`). Both use the same
editor as a manual run: pick a script and fill in its values, typing them or using MyPortal
variables. The values are saved encrypted, and variables are filled in for each device every
time the script runs, so a schedule always sends a device its current custom field values.
Secret values show as `••••••` when you edit them again; leave them like that to keep the saved
secret.

### Schedules

RMM schedules are separate from MyPortal's scheduled tasks. Each schedule has:

- **Devices**: every device with the RMM agent, devices with any of the chosen
  [tags](Tags.md) (a tag on a company counts for all of its devices), devices you pick,
  or **Devices that match rules** using the same fields and operators as [Checks](RMM%20Checks.md#advanced-device-rules).
  Devices added later are included automatically, except when you pick devices.
- **When**: every hour, every day, every Monday, the 1st of the month, or your own cron
  expression (`minute hour day month weekday`), in the time zone you choose (`CRON_TIMEZONE`
  by default). The editor shows the next three times it will run.

MyPortal checks for due schedules every 30 seconds. A device that is still working on (or has
not yet collected) the previous run from the same schedule is skipped rather than given a
second one. Offline devices wait for the script’s offline wait timeout or its schedule override (indefinitely with Forever). If
MyPortal was down when a schedule was due, it runs once when MyPortal is back, not once per
missed time. **Run now** runs a schedule straight away, **Turn off** pauses it, and the
**Last run** column shows how many devices it reached and why any were skipped. Runs started
by a schedule show the schedule's name in **Started by** in the run history.

### Onboarding scripts

Onboarding scripts run once, after a device's RMM agent enrols with MyPortal and sends
its first hardware and software inventory snapshot. A reinstall that keeps the agent's
identity does not run them again. Each company has its own ordered list of steps, and the steps run one at a time in that order: the next step is sent
only after the previous one reports back.

Each step can run on **every device**, devices with **any of the chosen tags**, or
**devices that match rules**. Existing steps keep their tag filters. A tag on the company
counts for all of its devices. Devices outside the selection skip the step.
Step targeting is evaluated after that first snapshot has been saved. Pending onboarding
survives service restarts.
Automatic tags are refreshed before tag matching; device rules use current inventory
just before each step is queued.

If a step fails, times out, expires, is cancelled or aborted, the steps after it are not run and the
onboarding is marked **Stopped**, unless that step is set to **Carry on with the next step if
this one fails**. A step whose script has been removed from Gitea fails the same way, and a
step deleted while a device is part-way through is skipped.

Tick **Skip existing assets** on a step to run it only on devices enrolled after the option
was turned on. Devices that were already enrolled, for example existing devices getting the
RMM agent for the first time, skip the step, so setup scripts meant for new machines never
run on devices you already manage. A device counts from when it first enrolled with the tray
app (or, without one, when its RMM agent enrolled). Editing the step keeps the original
cut-off; turning the option off runs the step on every device again. Apply migration **512**
first.

**Add Chocolatey packages** adds a step that installs apps instead of running a script:
tick apps from the downloaded Chocolatey app list (or enter package IDs, up to 20) and
choose every device, devices with any of the chosen tags or devices that match rules. The step runs the built-in patch
job with the company's enabled Chocolatey sources, updates apps that are already installed,
never restarts the device and shows in Scripts run history. Only Windows devices run it;
others skip it. Apply migration **506** first. See
[RMM Patch Management](RMM%20Patch%20Management.md) for how packages are installed.

#### Onboarding steps for every company

Super admins can set **Runs for** to **Every company's devices** when adding a script or
Chocolatey step, so one step covers every client instead of being added to each company.
Every-company steps are listed under **Every company** on each company's Onboarding scripts
section, run before that company's own steps, and are reordered among themselves. Only
scripts in the Common folder can be used, and a Chocolatey step installs with each device's
company's Chocolatey sources. Use device rules to choose where the step applies, for example
**Asset tag** equals `Workstation` AND **Company name** is not `Company ABC` runs on every
workstation except Company ABC's. Other users see these steps but cannot change them.
Apply migration **573** first.

**Onboarding history** shows each device's progress; choose **View** to see every step and
open its run. **Run onboarding** runs the current steps on a device again, for example after
adding a step, and **Stop onboarding** cancels the rest of a running sequence.

Schedules for every company can only use scripts in `Common/` and are added and changed only
by super admins; everyone else sees them read-only.

## Acting on a script's result

**Script result rules** (Scripts → **Script result rules**, `/rmm/scripts/result-rules`) read
what a script reports when it finishes on a device, and then raise a ticket or run another
script. Open a script and use its **When it finishes** section to see the rules that watch it
or to add one.

Each rule has:

- **When this script finishes**: one script, or **Any script**. Rules apply to every run of the
  script however it started: manually, on a schedule, during onboarding, from an event log rule,
  check, ticket automation, the tray menu or another result rule. MyPortal's own jobs (patching,
  Windows Update and printer scans, remote control, tray repair, agent uninstall and **Execute command**) are
  never watched. An offboarding script run before an uninstall is watched like any other run.
  Runs that expire, are cancelled or aborted, or are lost by a restarting agent never report a
  result, so they do not trigger rules.
- **Applies to**: runs on this company's devices, or (super admins only) every company. Rules
  for every company can only use scripts in `Common/`.
- **Conditions**, matching **all** or **any** of them:

  | Check | Comparisons |
  | --- | --- |
  | Output, Error output, Output or error output | contains, does not contain, is, is not, starts with, ends with, is one of, is not one of, matches the regex, does not match the regex, is less than, is at most, is greater than, is at least, is empty, is not empty |
  | Exit code | is, is not, is one of, is not one of, is less than, is at most, is greater than, is at least |
  | Result | is, is not, is one of, is not one of: Completed, Failed or Timed out |
  | Returned value | as for Output, for a value the script returned (see [Returning values to MyPortal](#returning-values-to-myportal)); enter its name. Values count even when no custom field or variable has that name |

  Text comparisons ignore case. Number comparisons read the whole text as a number, or else the
  first number in it, so `Free: 12.5 GB` is 12.5. Regular expressions ignore case, `^` and `$`
  match at each line, and they read the first 200,000 characters. A pattern that takes longer
  than half a second gives up and does not match, so a slow pattern cannot hold up MyPortal.
  A timed-out run has no exit code, so only "is not" style exit code checks match it.
- **Then**:
  - **Create a ticket** for the device's company with the device linked. The description
    includes the script, device, result, exit code, output, error output and returned values
    (each output up to 20,000 characters). Choose the priority and, optionally, a subject using
    variables such as `{{asset.name}}`, `{{result.exit_code}}` or `{{result.groups.1}}`.
    **Update the open ticket for the device** (the default) adds later matches as internal
    updates while the ticket is not closed; **Raise a new ticket every time** does what it says.
  - **Run another script** on the same device as an ordinary run, shown as **Script result
    rule** in run history. Save the rule once to see the script's fields, then fill them in with
    values or variables:

    | Variable | Value |
    | --- | --- |
    | `{{result.output}}`, `{{result.errors}}` | The output and error output (first 8,000 characters) |
    | `{{result.exit_code}}`, `{{result.status}}` | The exit code and result (Completed, Failed or Timed out) |
    | `{{result.script}}`, `{{result.run_id}}` | The script that finished and its run |
    | `{{result.values.Name}}` | A value the script returned, such as `{{result.values.BitLocker Status}}` |
    | `{{result.match}}`, `{{result.groups.1}}` | What the first matching regex condition found, and its groups (named groups work too: `{{result.groups.drive}}`) |

    The asset and company variables work as usual. Tick **Pass the result to the script as
    environment variables** to also give the script `MYPORTAL_PREVIOUS_OUTPUT`,
    `MYPORTAL_PREVIOUS_ERRORS`, `MYPORTAL_PREVIOUS_EXIT_CODE`, `MYPORTAL_PREVIOUS_STATUS`,
    `MYPORTAL_PREVIOUS_SCRIPT`, `MYPORTAL_PREVIOUS_RUN_ID` and `MYPORTAL_PREVIOUS_VALUES` (the
    returned values as JSON). These are sent encrypted like other values and need no agent
    update.

    The follow-up run records the run and rule that started it. A chain of result rules stops
    after five scripts in a row, and the rule's last result then says it was not run, so rules
    cannot keep running each other.

For example, to clean up a disk when a check script reports less than 10 GB free, watch
`Check-Disk` with **Output is less than 10**, and run `Cleanup-Disk` with its `Drive` field set
to `{{result.values.Drive}}`. To raise a ticket whenever any script fails, watch **Any script**
with **Exit code is not 0**.

Each rule's list entry shows how often it matched and what it last did. Read access shows the
rules; write access adds, changes, turns off and deletes the company's rules. Every change is
recorded in the audit trail (`rmm.script_result_rule.*`). Apply migration **518** first.

## Running scripts from ticket automations

The **My Portal RMM Script** ticket automation action runs a script on the devices linked to a
ticket, so an automation can try to fix a problem before a technician touches the machine. For
example, a *Ticket created* automation filtered to low disk space tickets (such as those raised by
a [disk space check](RMM%20Checks.md) or an [event log rule](RMM%20Event%20Logs.md)) can run your
disk clean-up script and move the ticket to **Resolved** if it works.

Add the action to an automation (**Automation → Ticket automations**) with a payload such as:

```json
{
  "ticket_id": "{{ ticket.id }}",
  "script": "Cleanup-Disk",
  "values": {"Drive": "C"},
  "success_status": "resolved"
}
```

| Field | What it does |
| --- | --- |
| `script` | The script to run: its Gitea path (`rmm/Common/Cleanup-Disk.ps1`), its name (`Cleanup-Disk`) or its ID. A script in the company's own folder wins over one in `Common/` with the same name. The form lists every active script. |
| `asset_id` | Run only on this linked asset. Without it the script runs on every linked device with the RMM agent (up to 20). |
| `values` | The script's parameters and environment variables, keyed by name (`Drive`) or as in the run form (`param:Drive`, `env:SITE_URL`). Values may use `{{ticket.*}}`, `{{asset.*}}` and `{{company.variables.*}}`; they are filled in for each device like a schedule's. A blank field whose script default is a MyPortal variable is filled from that default. |
| `timeout_seconds` | Defaults to the script's own timeout. |
| `run_as` | `system` (default) or `user`, the user logged in to the device. |
| `success_status` | Ticket status to set once the script completes successfully (exit code 0) on every device it was queued on. Leave it out to leave the status alone. |

The script is queued as an ordinary RMM run and shows as **Ticket automation** in run history.
When the device reports back, the outcome, exit code and the end of the output are added to the
ticket as an internal note. A run that expires before the device collects it (24 hours), never
reports back or is cancelled or aborted gets a note too. Notes and status changes made this way do not fire
further ticket automations.

The action is **skipped** when the ticket has no linked asset, no linked device has the RMM agent,
the same script from a ticket automation is still queued or running on the device, or the script
cannot run on the device's platform. It **fails** when the script cannot be found for the
ticket's company, a value does not match a script field, a mandatory value is missing, or
`success_status` is not a ticket status. The action is hidden when the RMM feature is disabled.
Apply migration **509** first.

## Who can use it

The **Scripts** permission (RMM group in Roles) controls access per company. Read access shows
the library, runs, schedules and onboarding; write access also runs, cancels and aborts scripts and
manages schedules and onboarding steps for the company. Only super admins sync from Gitea and
manage every-company schedules. Generating an AI summary needs write access. Every sync, run,
cancel, abort, AI summary and change to a schedule or onboarding step is recorded in the audit trail.

Running a command, a script on more than one device, or a schedule asks you to
[confirm it's you](../compliance/Security%20Configuration.md#confirming-risky-device-actions) with a passkey or an
authenticator code. The same applies when you change onboarding scripts.

## The RMM agent

The RMM agent (`myportal-rmm`) is a separate program from the tray app, built for Windows,
macOS and Linux by the **Build RMM agent** workflow. It enrols with the tray device's token so
it joins the same company and asset, then waits for runs.

Each tray device has one RMM agent. While that agent is connected, MyPortal refuses to enrol a
second agent for the device, and re-enrolling the agent needs its own saved token (which a
redeploy from the tray app sends automatically). If the agent was reinstalled without its saved
state, the new agent takes over once the old one has been offline for 30 minutes; the old
agent is marked *replaced* and its token stops working.

### Removing PawnIO

RMM agents released before the PawnIO fix installed the PawnIO driver, which caused
`SYSTEM_THREAD_EXCEPTION_NOT_HANDLED` (0x7E) crashes. Updated agents remove it at startup. To
remove it sooner, add `docs/examples/rmm/Remove-PawnIO.ps1` from the MyPortal repository to
`Common/` in Gitea, sync, and run it as System on the affected Windows devices. It runs
PawnIO's registered uninstaller silently and fails (exit code 1) if PawnIO is still registered
afterwards. It also removes PawnIO that other software installed. An agent released before
the fix reinstalls PawnIO when its service next starts, so update the agent as well.

The tray app's [Health Check](Health%20Check.md) may install PawnIO on a physical computer for
the few minutes it takes to read hardware sensors, and removes it before it reports back. If
the RMM agent starts during that time it removes PawnIO early and the check reports fewer
sensors.

### Printers

An asset's **Printers** section (Windows devices with the RMM agent) lists the printers installed
on the computer: name, status (from `PrinterStatus`), jobs in its queue (`JobCount`), local or network connection, driver, port and its IP address,
whether it is shared, location, which signed-in users connected it and whose default it is, and
when it was first and last seen. Sort by any column heading, search the list, or filter the
Status, Type, Shared and Presence columns from their headers.

MyPortal collects the list with a built-in PowerShell scan (`Get-Printer` and `Get-PrinterPort`,
plus each signed-in user's printer connections and default printer) run through the existing
agent's script runner, so no agent update is needed. Connected devices scan once a day, and
**Scan now** asks for a fresh list (RMM scripts write access). Scans appear in the device's script
run history as **Printer scan**. A printer the latest scan did not report is shown as
**No longer seen** with the date it was last seen, and is removed once it has not been seen for
over a year. Printers that are still installed are always listed. Per-user connections are only
seen while that user is signed in; they stay listed between scans like any other printer.

Technicians who can run scripts can tidy the list from each printer's **Actions** menu:

- **Rename…** gives a printer installed on the device a more useful name (for example
  "Reception colour laser"). It runs `Rename-Printer` on the device; print jobs, sharing and the
  driver are unchanged. Connections to a print server (`\\server\printer`) are named by the
  server and cannot be renamed.
- **Remove…** deletes a printer from the device with `Remove-Printer`. For a print server
  connection it also removes the machine-wide connection and the connection of every signed-in
  user; users who are not signed in keep it. The printer driver stays installed.
- **Remove from list…** (printers no longer seen) only clears MyPortal's record; nothing is sent
  to the device.

Renames and removals run as a built-in **Printer rename** / **Printer remove** script through the
RMM agent, show as *Rename pending* or *Removal pending* until the device reports back, and are
recorded in the audit log (`rmm.printers.rename`, `rmm.printers.remove`). If the device reports a
failure, the printer is left as it was and the run's output explains why.

The device's printers are also available as JSON from `GET /api/rmm/assets/{id}/printers`.

### Health check

Once the agent is deployed, **Run health check** in an asset's Actions menu runs the AI
[Health Check](Health%20Check.md) on the computer: a read-only review of its drives, chkdsk and
defrag state, temperatures, crashes, performance, updates and security, with the steps that
bring it back to optimal performance. It needs RMM scripts write access, like **Check in now**.

### Upgrading an asset's agent

Choose **Upgrade agent** under **Agent maintenance** in an asset's Actions menu (on the asset
page or the Assets list). MyPortal compares the device with the latest release: the newer of the
version published under **Admin > Tray > Versions** and the tray release cached on the server.

- When the tray app is behind, it is sent an update. After restarting it upgrades the RMM agent to
  its own version.
- When the tray app is current but the RMM agent is behind, the RMM agent is reinstalled at the
  tray app's version, the same way as a repair.
- When both are current, nothing is sent and MyPortal says so.

Offline devices collect the queued upgrade when their tray app reconnects. Upgrades appear in the
audit trail, and RMM agent reinstalls also appear in the asset's install history.

### Repairing an asset's agent

Choose **Repair RMM agent** from an asset's Actions menu or its Scripts card.
The action works even when MyPortal still has an agent record for a machine whose
agent has been removed. It also installs agents that have never been installed.
An active MyPortal tray registration on Windows or macOS and RMM Scripts write
access are required. Offline devices collect the queued repair when their tray
app reconnects. Repair attempts appear in the asset's install history and audit trail.

The tray downloads the RMM release matching its own version and checks its SHA-256
before replacing anything. It reinstalls the service, refreshes enrolment using the
tray's token, and checks that the service is running and an authenticated check-in
reaches MyPortal. A failed repair reports the error; when an old binary exists,
the installer restores it and attempts to restart its service.

Tray restarts, including those after updates, check the RMM version immediately
and retry every 30 minutes. Previously enrolled agents whose binary has disappeared
are restored from the matching release. Devices without saved RMM enrolment remain
subject to the company's automatic deployment setting or a manual push.

Deploy the portal change together with tray and RMM builds from the same release.
The new tray build provides refreshed enrolment and verification; the matching RMM
build provides the `verify` command. Older tray builds perform their existing install
behavior until updated. Publish matching RMM assets and checksums alongside the tray
installers; unavailable or mismatched releases are rejected and retried.

### Uninstalling the agents

Super admins choose **Uninstall agents** from a device's **Actions** menu on **Assets** or on its
asset page to remove both the MyPortal Tray Agent and the RMM agent, with their services, files,
settings and enrolment. It runs through the RMM agent on Windows, Linux and macOS, so the device
needs one; an offline device collects it when it next connects (within 24 hours).

- **Offboarding script** (optional): any script the device can run, from the script library. It
  runs first, with its default values, to clean up whatever else MyPortal put on the device. The
  agents are removed only when it finishes with exit code 0; when it fails, times out, expires or
  is aborted, both agents stay installed and the uninstall stops there. A script with required
  inputs and no defaults cannot be chosen.
- The removal is the built-in **Uninstall MyPortal agents** run. It hands the removal to a
  process outside the RMM agent (a SYSTEM scheduled task on Windows, a transient systemd unit on
  Linux, a one-off LaunchDaemon on macOS) and finishes. About 30 seconds later that process
  removes the tray (its MSI on Windows) and then the RMM agent, and deletes itself. Its log stays
  at `%WINDIR%\Temp\myportal-uninstall.log` or `/var/tmp/myportal-uninstall.log`.
- When the run completes, MyPortal retires the device's RMM agent and revokes its tray
  registration, so neither is accepted again. The asset and its history stay; delete it
  afterwards if it is no longer needed. Reinstalling the tray app registers the device again.

Both runs appear in the device's script history (**Offboarding before uninstall** and **Agent
uninstall**) and the request is in the audit trail (`rmm.agent_uninstall.run`). The API is
`POST /api/rmm/assets/{id}/uninstall` with `{"offboarding_script_id": 12}` or `null`.

### Deleting an asset

**Delete**, in the same menus (super admins), removes the asset from MyPortal and leaves the
device alone. Its tray and RMM agent stay installed and enrolled but forget the asset, so the next
time they check in MyPortal registers the device again as a new asset. Use **Uninstall agents**
first to keep a device out of MyPortal.

### Pushing the agent from MyPortal

The tray app installs the agent on Windows and macOS devices, so a device needs the tray app
first:

- **One device**: on **Assets**, open the device's **Actions** menu, or its page's **Scripts**
  card, and choose **Repair RMM agent** (write access to RMM scripts). The asset page shows
  whether the install is queued, running or failed, and why.
- **A whole company**: super admins tick **Install the RMM agent automatically** on the
  company's tray settings (**Edit company > Tray settings**). MyPortal then pushes the agent to
  every device of the company without it, and to each new device when its tray app connects. A
  failed install is retried once a day.

Only tray app 0.8.4 and later can install the agent. When a device runs an older tray app,
MyPortal holds the install and tells the tray app to update itself to the newest version
published under **Admin > Tray > Versions**; the install goes out once the updated tray app
reconnects. If no new enough tray version is published there, the push is refused with that
reason, so publish one first. A push reaches a connected device straight away; an offline device gets it when it next
connects. The tray app downloads the agent build from MyPortal, checks its SHA-256, puts it in
`%ProgramFiles%\MyPortal RMM` (Windows) or `/Library/Application Support/MyPortal RMM` (macOS),
enrols it and installs its service. MyPortal fetches the builds from the newest GitHub release
that has them (`GITHUB_TRAY_MSI_REPO`) with the **Update tray icon installer** scheduled task,
or on the first push. Each push is a tray command, recorded in the audit trail.

### Install history

Every attempt to install the agent is kept for the device, whoever started it (a technician, a
company-wide push or an automatic install when the tray app connects), including pushes
MyPortal could not send (no tray app, a tray app too old with no newer version published, or
no agent build yet) with the reason. Each attempt shows one of:

| Result | Meaning |
| --- | --- |
| Not sent | MyPortal refused the push; the details say why. |
| Waiting for device | Queued until the device's tray app connects. |
| Waiting for tray update | The tray app was told to update itself first. |
| Installing | The tray app has the install and has not reported back yet. |
| No report | The tray app was sent the install over 2 hours ago and never reported back. |
| Failed | The tray app reported a failure; the details hold its error. |
| Installed | The tray app installed the agent. |

The asset page's **Scripts** card lists the latest ten attempts under **RMM agent install
history** (open while the device has no agent). On **Assets**, a device without the agent shows
its latest attempt under the **RMM agent** indicator; hover it for the reason. The history is
also at `GET /api/rmm/assets/{id}/agent-installs`.

### RMM actions on the Assets list

Once a device has the agent, technicians with write access to RMM scripts get its RMM actions in
the device's **Actions** menu on **Assets**:

- **Run script**: opens the run editor with the device already chosen.
- **RustDesk** and **MeshCentral** remote desktop, file transfer and terminal sessions, when
  those providers are switched on under [Remote Control](Remote%20Control.md). A status box in
  the corner of the page follows the session until it opens.
- **RMM agent and install history**: the device's Scripts card.

### Finding devices by agent status

Open the funnel in the **RMM agent** heading on **Assets** and tick one or more of:

| Choice | Meaning |
| --- | --- |
| Online | The agent is connected now. |
| Stale | The agent is installed but has not connected for over 14 days. |
| Offline | The agent is installed but not connected, and was seen in the last 14 days. |
| Not installed | The device has no RMM agent. |

Every column heading has a filter. They apply to all assets, not only the page shown, and the
filters in use are listed above the table with a button to remove each one.

### Bulk actions on the Assets list

Super admins and technicians (helpdesk technicians with write access to assets) get a
checkbox column at the far left of **Assets**. Tick devices, or use the header checkbox to
select every row on the page shown, then choose an action from **Bulk actions** in the page header:

| Action | Applies to | How it runs |
|---|---|---|
| Run script | Devices with the RMM agent | Opens the run editor with every selected device chosen. |
| Execute command | Devices with the RMM agent | One command form; it goes to the selected devices that offer the chosen shell. |
| Install package | Windows devices with the RMM agent | One Chocolatey form, pushed through `POST /api/rmm/chocolatey/push`. |
| Check in now | Devices with the RMM agent | `POST /api/rmm/assets/{id}/checkin` per device. |
| Run health check | Devices with the RMM agent and the tray app | `POST /api/assets/{id}/health-checks` per device. |
| Upgrade agents, Repair RMM agent | Devices whose tray app can take the RMM agent | The same agent pushes as the row menu. |
| Wake on LAN | Any device | `POST /api/wol/assets/{id}/wake` per device. |
| Uninstall agents | Devices with the RMM agent (super admins only) | One uninstall form, queued per device. |
| Delete assets | Any device (super admins only) | `DELETE /assets/{id}` per device. |

Each action goes to the same endpoint as the row's own menu item, once per device, so the
usual permission checks, audit entries and run history apply to every device. Items that none
of the selected devices can take are disabled; devices that cannot take an action are skipped
and named in the confirmation. A notice afterwards lists how many devices the action reached
and why any failed.

To install it by hand, as an administrator:

```text
MYPORTAL_TRAY_TOKEN=<tray device token> myportal-rmm enrol --url https://portal.example.com
myportal-rmm install
```

It runs scripts as the service account (SYSTEM on Windows, root on macOS and Linux). On
Windows it uses Windows PowerShell; on macOS and Linux it runs PowerShell scripts only when
`pwsh` is installed. Shell scripts do not run on Windows.

### Device rules for scripts

Schedules and onboarding steps share the Checks rule editor. Combine nested **AND** and
**OR** groups across asset and agent details, company details, hardware, operating system,
IP subnets, installed software, tags, asset custom fields and company variables. Numeric
ranges, version comparisons, list matching and presence checks use the same semantics as
Checks. Choose **Preview matching devices** to see current matches in the selected scope
that can use the script. Missing inventory cannot satisfy negative comparisons; use
**Is not set** explicitly when you want to match missing values.

Schedules evaluate rules each time they run, including **Run now**. Onboarding evaluates
rules before each step runs. Devices added later are included when they match.
