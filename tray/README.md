# MyPortal Tray App — Go Client

Cross-platform (Windows, macOS and Linux) tray application for the MyPortal helpdesk portal. On Linux it runs on desktops (with the tray icon) and on headless servers such as Proxmox VE (service only). Deployed via RMM; provides a server-driven system-tray menu, environment-variable display, and a push-to-device chat channel.

## Reporting and urgent work

Routine device heartbeats, Defender status and the Defender command fallback
poll run every 1–2 hours, with jitter to spread fleet traffic. Configuration
and the tray icon refresh automatically every six hours (plus up to 30 minutes
of jitter). Startup, an explicit refresh, an administrator's configuration
change, and **Check in now** can refresh them sooner. The network scanner
uses the cached configuration instead of fetching it every minute.

On Windows, a native subscription to Defender detection/remediation events
triggers immediate detection uploads through `/api/tray/defender/detections`.
Successful fingerprints are persisted so unchanged history is not uploaded
again; failed uploads retry after one minute. Routine protection status uses
its separate slower schedule. For the first 10 minutes after the service starts,
antivirus, real-time or tamper protection that reads as off is re-checked every
minute before the status is reported, because Defender can start after the tray
service on a reboot. Protection still off after that is reported as usual.
Excluded devices are not queried by PowerShell.
Defender commands wake the service over its existing WebSocket; queued wakeups
are retained for cross-worker delivery and reconnects. WebSocket keepalives,
chat, remote commands, and the RMM agent's 25-second job long poll remain active.

**Check in now** on the asset editor queues an audited, one-off RMM task and
wakes the tray service. It refreshes facts, thermal readings, hardware/software
inventory, configured monitoring checks and Windows event logs; the tray also
refreshes its configuration and Defender reports. It does not reschedule the
normal timers. The task's result lists completed and failed collection steps.
The existing hardware/software **Refresh now** actions also queue this task.
Update the tray and RMM agents to receive these changes; deploying server code
alone does not change an older agent's hardcoded timers. Older RMM agents show
an upgrade message in the new task's result rather than claiming success.

## Overseer

`myportal-tray-service overseer` runs as a separate service (**MyPortal
Overseer**: `MyPortalOverseer` on Windows and Linux, `io.myportal.overseer`
on macOS) installed by the MSI, the pkg and `install.sh` alongside the tray
service. Every minute it starts the tray service or RMM agent if either has
stayed stopped for 3 minutes; every 5 minutes it reports to
`/api/tray/overseer/report` with the tray device token and restarts a running
agent MyPortal has not heard from for 5 minutes on two consecutive reports.
It never restarts anything while MyPortal is unreachable, backs off repeated
restarts up to 2 hours, and reports every recovery (audited as
`tray.overseer.recover`). See `internal/overseer` and the *Overseer* section
of `docs/wiki/getting-started/Tray App.md`. Deploy MyPortal and migration
541 before updating trays; an overseer talking to an older MyPortal gets 404s
and only performs the local "is it running" check.

## Repository layout

```
tray/
├── service/          Privileged background daemon (Windows Service / macOS LaunchDaemon)
├── ui/               Per-session tray UI agent (runs as the logged-in user)
├── cmd/
│   └── tray-troubleshoot/   AI troubleshooting CLI (log collection + local LLM)
├── internal/
│   ├── api/          HTTP + WebSocket client for the MyPortal server
│   ├── agent/        AI troubleshooting agent (log collection, LLM prompt, safety)
│   ├── config/       Platform-aware config loader (registry / plist / env)
│   ├── ipc/          Local IPC between service and UI agent
│   ├── logger/       Structured logger with file rotation
│   ├── notify/       Push-notification helpers
│   ├── overseer/     Overseer service: keeps the tray and RMM agent connected
│   └── updater/      Auto-update checker (6-hour timer, deferred install)
├── chat-shell/       Minimal Electron chat window (dedicated app for support chat)
│   ├── main.js       Electron main process — session isolation + window management
│   ├── preload.js    Security preload (context isolation)
│   └── package.json  electron-builder config for Windows portable exe + macOS .app
├── scripts/          Text-only build helpers, including macOS icon generation
├── installer/
│   ├── windows/      WiX v7 MSI project + PowerShell RMM deployment script
│   └── macos/        pkgbuild scripts + LaunchDaemon/LaunchAgent plists + bash RMM script
├── Makefile          Cross-compile Windows + macOS from Linux CI (CGO=0 + nowebview tag)
└── .github/workflows/tray-build.yml   Build, test, and release workflow
```

## Build

### Prerequisites

- Go 1.22+
- For native UI builds: CGO toolchain for the target platform
- For MSI packaging: .NET SDK 8+ and WiX v7 (`dotnet tool install --global wix --version "7.*"`).
  WiX v7 requires accepting the FireGiant OSMF EULA — the Makefile passes
  `-acceptEula wix7` per https://docs.firegiant.com/wix/osmf/.
- For macOS chat-shell icon and installer packaging: Xcode command-line tools with `iconutil`, `pkgbuild`, `productbuild`, and `hdiutil` (macOS only)
- For chat shell: **Node.js 22.12+** and npm (required only on the native host runner for each platform)

### Cross-compile (CGO=0, no webview — for RMM deployment)

```sh
cd tray
make build-all         # Windows amd64 + macOS amd64 + macOS arm64
make build-windows
make build-darwin-amd64
make build-darwin-arm64
```

Binaries land in `dist/<platform>/`.

### Build the macOS app icon

The macOS chat-shell app icon is generated during the build from a text-only
recipe so binary icon assets are not committed to the repository. Run this on
macOS with Xcode Command Line Tools installed:

```sh
cd tray
make build-macos-icons
# or, from tray/chat-shell:
npm run build:icons:mac
```

The target creates `tray/chat-shell/build/icon.icns`, which electron-builder
uses for the packaged `myportal-tray-chat.app`. The generated `.icns` and
`.iconset` intermediates are build outputs and should not be committed.

### Build the dedicated chat shell

The chat shell is a minimal Electron app that opens the MyPortal support chat
in an isolated window completely separate from the user's browser sessions.
It **must be built on the target platform** (electron-builder constraint). The macOS build runs the icon generation script before invoking electron-builder.

```sh
# On a Windows host — produces dist/windows/chat-shell/ with the
# myportal-tray-chat.exe executable and persistent Electron runtime files
make build-chat-shell-win

# On a macOS host — produces dist/darwin/myportal-tray-chat-darwin-{amd64,arm64}.zip
make build-chat-shell-mac
```

In CI these targets run as separate jobs on `windows-latest` and `macos-latest`
runners respectively. The resulting artifacts are downloaded into `dist/` before
the MSI / .pkg installer jobs run.

The Windows MSI workflow imports the same password-protected self-signed
code-signing certificate on every build. It signs and verifies the Go agents,
the executables in the Electron chat-shell runtime, and the final MSI with
SHA-256 before uploading the installer. Keeping one PFX means every release has
the same publisher identity and certificate thumbprint until the certificate is
deliberately rotated.

#### Set up the Windows signing certificate

Run the setup script once on a trusted Windows workstation with PowerShell 5.1
or later. Do not run it for each release:

```powershell
cd tray
.\scripts\New-WindowsSigningCertificate.ps1 -OutputDirectory .\signing
```

The script prompts for a PFX password and creates three files:

- `myportal-tray-signing.pfx` — private certificate; store this securely.
- `myportal-tray-signing.pfx.base64` — value for the GitHub Actions secret.
- `myportal-tray-signing.cer` — public certificate for endpoint trust policy.

In the GitHub repository, open **Settings → Secrets and variables → Actions**
and create these repository secrets:

| Secret | Value |
| --- | --- |
| `WINDOWS_SIGNING_CERTIFICATE_PFX` | Entire contents of `myportal-tray-signing.pfx.base64` |
| `WINDOWS_SIGNING_CERTIFICATE_PASSWORD` | Password entered when generating the PFX |

Delete the local base64 file after configuring GitHub. Retain an access-controlled
backup of the PFX and its password; losing either requires certificate rotation.
Deploy `myportal-tray-signing.cer` to **Trusted Root Certification Authorities**
and **Trusted Publishers** on managed endpoints before installing the signed
agent. A self-signed certificate is not trusted automatically.

To rotate an expiring or compromised certificate, run the script again, replace
both GitHub secrets together, deploy the new `.cer` to endpoints, and retain the
old public certificate while older signed releases remain in use. Never commit
the PFX, password, base64 file, or generated certificate to this repository.

### Build installer packages

```sh
# Windows MSI (requires WiX v7 on a Windows host — WiX does not support
# building on Linux/macOS, see wixtoolset/issues#7154). The Makefile
# automatically passes `-acceptEula wix7` to satisfy the FireGiant OSMF
# EULA (https://docs.firegiant.com/wix/osmf/).
# The chat shell is not part of the MSI; see "Chat app download".
make build-msi          # produces dist/windows/myportal-tray.msi

# macOS .pkg (requires pkgbuild/productbuild — macOS only)
# The chat shell is not part of the pkg or DMG; see "Chat app download".
make build-pkg          # produces dist/darwin/myportal-tray.pkg

# macOS .dmg wrapping the .pkg (requires hdiutil — macOS only)
make build-dmg          # produces dist/darwin/myportal-tray.dmg

# Build all binaries + MSI (+ .pkg and .dmg on macOS)
make package-all
```

The built installers must be copied to `app/static/tray/` on the MyPortal server so
they are served at `/static/tray/myportal-tray.msi`, `/static/tray/myportal-tray.pkg`, and `/static/tray/myportal-tray.dmg`.
The `scripts/upgrade.sh` handles this automatically: Windows hosts can build the MSI when WiX is installed, and macOS hosts can build the PKG/DMG when Xcode command-line tools are installed. On Linux hosts, build the installers separately on their native platforms and copy them into `app/static/tray/`.

### With native webview (requires CGO)

Remove the `nowebview` build tag and provide the appropriate CGO cross-compiler.  
See `Makefile` comments for details.

## Tests

```sh
cd tray
go test -tags nowebview -count=1 ./...
```

## Chat client architecture

When a user clicks **Support Chat** in the tray menu, `openChatWindow` uses a
three-tier launch strategy:

| Tier | Method | Isolation |
|------|--------|-----------|
| 1 | **Dedicated chat shell** (`myportal-tray-chat`) | Full — Electron `persist:myportal-tray-chat` session partition, completely separate from all browsers; the tray service downloads it when chat is enabled (see below) |
| 2 | Chromium-based browser in `--app=` mode with `--user-data-dir` isolation | Partial — separate profile but same browser binary |
| 3 | Default system browser | None — shares user's browser session |

The server-side `chat_client_mode` config field (set per device in the admin UI)
controls this behaviour:

| Value | Behaviour |
|-------|-----------|
| `""` / `"app"` (default) | Try tier 1 → 2 → 3 in order |
| `"browser"` | Skip directly to tier 3 (rollout safety valve) |
| `"shell"` | Same order as `"app"`: tiers 2 and 3 are used only until the chat shell has been downloaded |

The chat shell binary is installed to:
- **Windows**: `%ProgramFiles%\MyPortalTray\chat-app\<build>\myportal-tray-chat.exe`, with `chat-app\current.json` naming the build in use
- **macOS**: `/Library/MyPortal/Tray/chat-app/<build>/myportal-tray-chat.app`, with `chat-app/current.json` naming the build in use

### Chat app download

The MSI, pkg and DMG do not include the chat shell, which made up most of their
size. The release workflows publish it separately, signed like every other
release asset, and MyPortal caches it with the installers:

| Device | Asset |
|---|---|
| Windows | `myportal-tray-chat-windows.zip` |
| Mac with Apple silicon | `myportal-tray-chat-darwin-arm64.zip` |
| Mac with an Intel processor | `myportal-tray-chat-darwin-amd64.zip` |

`internal/chatapp` (run by `chatAppLoop` in the service) then:

1. waits a random time of up to 15 minutes once chat is enabled, so a fleet
   does not download at once, and checks again about every 6 hours;
2. asks `GET /api/tray/chat-app` for the build on offer, and stops if its
   `build_id` is already installed. The build ID hashes the files the chat
   shell is built from, so most tray releases need no new download;
3. verifies the SHA-256 and release signature before unpacking, and refuses a
   release older than the installed one;
4. unpacks into its own folder, then switches `current.json` to it.

Devices in `browser` mode do not download it. An installed copy is kept, and
kept up to date, when chat is turned off. Uninstalling deletes it: the MSI runs
`myportal-tray-service.exe remove-chat-app`, and `uninstall.sh` removes the
whole install folder. A Mac upgraded from a package that bundled the chat shell
can keep using that copy until the download replaces it.

## Classic Outlook signatures

When a company enables **Classic Outlook** sync on the portal's Signature
management page, the per-user UI agent on Windows keeps each user's Classic
Outlook signature in line with the company's current primary template
(`ui/outlook_signatures*.go`). It runs about 45 seconds after the UI starts,
then hourly and whenever the service relays `config_changed`:

1. Reads the email address of every mail account in the user's Outlook
   profiles (`HKCU\Software\Microsoft\Office\16.0|15.0\Outlook\Profiles`).
2. Posts those addresses to `POST /api/tray/outlook-signatures`. The portal
   renders the signature only for addresses on the company's email domains that
   match an active staff record, and returns `enabled: false` when the company
   has not opted in.
3. Writes `MyPortal (<address>).htm/.rtf/.txt` to the user's signatures folder
   (`%APPDATA%\Microsoft\Signatures`, or its localised name), only when the
   content changed or a file is missing.
4. Sets that signature as the account's new-message and reply/forward default,
   sets it as the default for accounts added later
   (`Common\MailSettings\NewSignature`/`ReplySignature`), and turns on the
   per-user `DisableRoamingSignatures` switches so Outlook's cloud signature
   sync does not replace the files.

Signatures the user created themselves are never modified or deleted.
Outlook for Mac keeps signatures in its own database and is not managed.

This sync never goes through Exchange Online, so it keeps working when the
portal's Exchange Online deployment fails. Deploying a template on the portal
also sends `config_changed` to the company's connected devices so they sync
straight away.

Users can refresh on demand with the **Refresh Email Signatures** menu item
(`refresh_signatures` node). The portal only sends it to companies with
Classic Outlook sync enabled and a published signature template, and adds it
before *Quit* when the menu does not place it. The item is hidden on macOS
and Linux. A manual refresh rewrites every signature file, even unchanged
ones, and shows a notification with the result.

## Configuration

### Network scanning

When network scanning is enabled by the portal, the Windows service uses the
Windows PowerShell and .NET networking APIs already included with Windows. On
Windows Server 2012 R2 and older systems, it uses WMI and `arp.exe` compatibility
fallbacks instead of the newer NetTCPIP module. It
discovers hosts with ICMP, the neighbor table, reverse DNS, and a bounded scan
of common TCP ports. Each connected network is limited to its local `/24`, so
the tray no longer installs or requires Nmap on Windows. macOS and Linux builds
continue to use Nmap.

### Windows

Registry key: `HKLM\Software\MyPortal\Tray`

| Value        | Type   | Description                              |
|--------------|--------|------------------------------------------|
| `PortalURL`  | REG_SZ | Full URL of the MyPortal server          |
| `EnrolToken` | REG_SZ | Per-company install token from admin UI  |
| `AutoUpdate` | REG_SZ | `true` / `false` (default `true`)        |

### macOS

File: `/Library/Preferences/io.myportal.tray.env`

```
MYPORTAL_URL=https://portal.example.com
ENROL_TOKEN=<token>
AUTO_UPDATE=true
```

### Linux

File: `/etc/myportal-tray/tray.env` (root only), written by `install.sh`:

```
MYPORTAL_URL=https://portal.example.com
ENROL_TOKEN=<token>
AUTO_UPDATE=true
```

The service is installed in `/opt/myportal-tray` as the `MyPortalTrayService`
systemd unit and keeps its state in `/var/lib/myportal-tray`. A computer with a
desktop also gets `myportal-tray-ui`, which `/etc/xdg/autostart/myportal-tray.desktop`
opens in each user's session. It is pure Go (no CGO): the icon is shown through
the StatusNotifierItem D-Bus protocol, which KDE, Cinnamon, XFCE, MATE and
Budgie show; GNOME needs the AppIndicator extension. Notifications use
`notify-send` and dialogs `zenity` or `kdialog`. Without the UI the install is
headless: check-ins, configuration, commands, network scans, self-updates and
the RMM agent install all work, and chat or notifications are logged instead of
shown.

## Architecture

See [docs/tray_app.md](../docs/tray_app.md) for the full architecture document.

## Deployment

### Linux (desktops and servers such as Proxmox VE)

`make package-linux` (or the **Build Linux Tray** workflow on each release)
builds `myportal-tray-linux.tar.gz` with amd64 and arm64 binaries and the
install scripts. MyPortal serves the cached copy at
`/static/tray/myportal-tray-linux.tar.gz`:

```sh
curl -fsSL https://portal.example.com/static/tray/myportal-tray-linux.tar.gz | tar -xz -C /tmp
sudo /tmp/myportal-tray/install.sh --url https://portal.example.com --token TOKEN
```

`install.sh` automatically adds the tray icon when an X11 or Wayland desktop
session is installed and installs only the service on headless servers. Detection
also works over SSH and does not require `--headless` on servers, even if their
default systemd target is `graphical.target`. Use `--desktop` or `--headless` to
override detection, and `--no-auto-update` to turn off self-updates. Self-updates download
the same tarball and run `install.sh --upgrade` in its own transient systemd
unit, keeping the settings, the enrolment and the headless or desktop choice.
Remove it with `sudo /opt/myportal-tray/uninstall.sh` (`--purge` also forgets
the enrolment, `--with-rmm` also removes the RMM agent).

### Windows (PowerShell, RMM one-liner)

```powershell
.\installer\windows\install.ps1 -PortalURL 'https://portal.example.com' -EnrolToken 'TOKEN'
```

If the tray is already installed the script exits successfully without
reinstalling.

To exclude the installed Tray binaries and runtime data from Microsoft Defender,
run the RMM exclusion script as LocalSystem or an administrator. The script is
idempotent and defaults to `%ProgramFiles%\MyPortalTray` and
`%ProgramData%\MyPortal\tray`:

This script only excludes the Tray agent itself. Exclusions and scheduled scans
configured on the portal's **Windows Defender** page are applied by the agent
(see below).

```powershell
.\integrations\tacticalrmm\set-tray-defender-exclusions.ps1
```

Custom paths can be supplied when an installation uses non-standard locations:

```powershell
.\integrations\tacticalrmm\set-tray-defender-exclusions.ps1 `
    -ExclusionPath 'C:\Apps\MyPortalTray', 'D:\MyPortalData'
```

### Windows Defender policy and Tamper Protection

When Windows Defender management is enabled for a company, the service
reconciles the portal policy every five minutes:

- **Exclusions** (path, process, extension) are added with `Add-MpPreference`.
  The agent records what it added in `%ProgramData%\MyPortal\tray\defender-policy.json`
  and only ever removes those entries, so exclusions set locally or by another
  tool are left alone. Defender has no registry exclusions; registry entries
  are reported as unsupported.
- **Scheduled scans** set `ScanParameters`, `ScanScheduleDay` and
  `ScanScheduleTime`. The original schedule is restored when the portal
  schedule is disabled.

The agent never attempts a change that Tamper Protection could block:

- Exclusion changes are skipped while Tamper Protection is on, unless Defender
  reports that Tamper Protection does not cover exclusions
  (`HKLM\SOFTWARE\Microsoft\Windows Defender\Features\TPExclusions` = 0).
- Settings controlled by Group Policy or Intune (`DisableLocalAdminMerge`, a
  managed scan schedule) are skipped because the local value would be ignored.
- Every change is verified by reading the preferences back. A change Defender
  discards is reported and not retried until the policy or the device's
  protection settings change.

The outcome of each setting is shown in the portal's **Policy** column.

### macOS (bash, RMM one-liner)

```bash
MYPORTAL_URL='https://portal.example.com' ENROL_TOKEN='TOKEN' bash installer/macos/install.sh
```

If the tray is already installed the script exits successfully without
reinstalling.

### macOS — Tactical RMM

Use `integrations/tacticalrmm/install-tray-macos.sh` instead of the generic
one-liner above. Add it to TRMM as a **bash** script (run as **root**) and
configure the required variables as protected Script Variables:

| Variable | Required | Description |
|---|---|---|
| `MYPORTAL_URL` | ✅ | Full URL of the MyPortal server |
| `ENROL_TOKEN` | ✅ | Per-company install token |
| `AUTO_UPDATE` | — | `true` (default) or `false` |
| `PORTAL_API_KEY` | — | MyPortal API key — enables immediate TRMM sync |
| `TRMM_AGENT_ID` | — | Set to `{{agent.agent_id}}` (required with `PORTAL_API_KEY`) |

When `PORTAL_API_KEY` and `TRMM_AGENT_ID` are provided the script also waits
for initial enrolment and calls `/api/tray/trmm-sync` to link the device
immediately. See `docs/wiki/integrations/Tactical RMM Tray Agent Sync.md` for
the full setup guide.


### macOS uninstaller

The macOS package bundles an uninstaller at `/Library/MyPortal/Tray/uninstall.sh`:

```bash
sudo /Library/MyPortal/Tray/uninstall.sh
# Remove config, enrolment state, and logs as well:
sudo /Library/MyPortal/Tray/uninstall.sh --purge
```

The default uninstall stops launchd jobs and removes installed binaries/plists while preserving configuration, state, and logs for troubleshooting or reinstall.

## AI Troubleshooting Agent

`internal/agent` is a small, self-contained Go package that produces an
AI-assisted diagnosis on the device: it collects recent platform logs
(Windows Event Log + common app logs on Windows; `log`/`Console` subsystems
+ common app logs on macOS), scrubs secrets and truncates to a safe sample,
asks a **local LLM** for actionable guidance, and returns the guidance plus a
sanitized gzip log bundle. Raw logs are never uploaded unsanitised and the
LLM only ever produces advisory text — it cannot execute anything.

- **Server-driven:** a technician triggers it via
  `POST /api/tray/{device_uid}/troubleshoot`; the service runs it in a
  goroutine when it receives the resulting `troubleshoot` WebSocket command,
  then POSTs the result to `/api/tickets/{ticket_id}/troubleshoot-complete`.
- **CLI:** `cmd/tray-troubleshoot` wraps the same `agent.NewAgent()` for
  one-off / development use.

### Build / run the agent

```sh
cd tray
make build-agent                    # -> dist/agent/tray-troubleshoot (CGO=0)
make test-agent                     # unit tests for internal/agent
make run-agent ARGS="-prompt 'WiFi keeps dropping' -llm-base-url http://127.0.0.1:11434 -llm-model llama3"
```

### CLI flags

| Flag | Default | Description |
| --- | --- | --- |
| `-prompt` | `Investigate recent errors on this endpoint.` | Problem description for the LLM |
| `-endpoint` | OS hostname | Endpoint identifier reported to the server |
| `-llm-base-url` | — | Local LLM base URL (OpenAI-compatible); leave empty (or use `-no-llm`) to skip the LLM and produce the bundle only |
| `-llm-model` | — | Model name to use |
| `-llm-api-key` | — | API key (sent as `Authorization: Bearer …`) |
| `-window` | `24h` | Log time window (`time.Duration`) |
| `-out` | (none) | Path to write the gzip log bundle (only written when provided) |
| `-no-llm` | `false` | Skip the LLM call, produce the bundle only |

Guidance is printed to stdout (or `(no guidance)` in `-no-llm` mode). The
log bundle is written to `-out` when provided (otherwise only its size is
reported). Ctrl-C cancels an in-flight LLM call.

## AI Health Check

`internal/healthcheck` runs the endpoint side of the portal's AI health check
(`health_check` WebSocket command, see `docs/wiki/administration/Health Check.md`):

- **Snapshot** — on Windows a fixed, read-only PowerShell script
  (`health_windows.ps1`, passed on standard input to Windows PowerShell)
  reads built-in metrics: disk health, reliability counters and SMART failure
  prediction, volume free space and dirty (chkdsk) bits, defrag/TRIM state and
  hard-disk fragmentation, thermal zones and CPU throttling, memory, boot
  performance, crashes and WHEA errors, problem devices, updates, security and
  battery. macOS uses `system_profiler`, `pmset` and `sysctl`.
- **Hardware sensors** — the bundled LibreHardwareMonitor library reads CPU,
  GPU and motherboard sensors. On physical Windows workstations, when the server
  allows it (`HEALTH_CHECK_PAWNIO_ENABLED`), the service installs the pinned
  PawnIO driver for the length of the check and always removes it before
  reporting back. On Windows Server (ProductType `ServerNT`/`LanmanNT`) it is
  never installed, and any existing PawnIO is uninstalled. A marker in the state folder makes the next service start
  remove it if the service stopped part-way. The bundle is extracted to a
  folder only SYSTEM and Administrators can use, and deleted afterwards.
- **Logs** — the allowlisted logs the server asks for, through `internal/agent`.

Release builds embed the sensor bundle; build it on a host with the .NET SDK
before `make build-windows` (the MSI workflow does this and then runs the
Windows tests of `internal/healthcheck` on the runner):

```sh
cd tray
make sensor-bundle    # python3 sensor-bundle/build.py
```

Without it, health checks still run and report that hardware sensors are not
part of the build.

## Security model

- The install token is **single-company** and **rotatable** from the admin UI.
- The device exchanges the install token for a **long-lived per-device auth token** stored in the platform credential store (DPAPI / Keychain System). The install token is then discarded.
- Env-var values are read client-side and only reported when the server explicitly lists them in the allowlist. The server never requests them wholesale.
- The WebSocket endpoint authenticates via the per-device bearer token; revoked devices are rejected immediately.
- The chat shell runs in an isolated Electron session partition (`persist:myportal-tray-chat`) and only loads URLs from the configured portal origin; external links are delegated to the system browser.

## Phases

| Phase | Status | Notes |
|-------|--------|-------|
| 1 — Server foundation | ✅ Shipped | Migrations, REST endpoints, admin UI |
| 2 — Realtime / chat-start | ✅ Shipped | WS handler, tech-initiated chat |
| 3 — Windows client MVP | ✅ Shipped | Service + UI agent + WiX MSI + nowebview build |
| 4 — macOS client MVP | ✅ Shipped | LaunchDaemon + LaunchAgent + pkgbuild |
| 5 — Hardening | ✅ Shipped | Auto-update, diagnostics upload, version endpoint |
| 6 — Dedicated chat shell | ✅ Shipped | Electron chat shell; 3-tier launch strategy; `chat_client_mode` server flag |
| 7 — Polish | 🔄 Partial | Notification push, versions admin page; localization deferred |

### RMM agent version alignment

On Windows and macOS, the privileged tray service checks an existing MyPortal
RMM agent at startup and every 30 minutes. After a tray upgrade it downloads the
RMM build from the same release, verifies its SHA-256, and replaces the older
agent while preserving its enrolment and state. It first downloads the matching
platform binary and `.sha256` file directly from the public
`bradhawkins85/MyPortal` GitHub release, without sending the device token.
If GitHub lookup, download, or checksum verification fails, it uses MyPortal's
version-aware package API and verifies that download too. Deployment commands
also install the tray's matching version. Missing agents still follow the company's RMM
deployment policy.

The Release workflow publishes the RMM binaries alongside the tray installers
under the same release tag, whenever either agent changed. Keep the portal's version-aware package API available for fallback downloads.
The portal caches requested releases separately so gradual tray rollouts continue
to receive matching RMM builds. The **Update Tray Icon Installer** scheduled task
downloads both tray installers and RMM builds. It retains each downloaded RMM
release in a versioned cache as well as the latest cache, so matching fallback
downloads work while GitHub is unavailable. Older cached releases are preserved.
If a build is unavailable or a download fails, the
tray leaves the current agent in place and retries. If replacement startup fails,
it attempts to restore and restart the previous binary. Synchronisation does not
require old RMM agents to support self-updates.
