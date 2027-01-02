# MyPortal Tray App

A cross-platform (Windows + macOS) tray application that gives end-users a
branded helpdesk shortcut, exposes server-driven custom menus, and keeps a
chat channel open with the helpdesk team. The tray app is **deployed
independently** via SyncroRMM / TacticalRMM — it is **not** bundled with
the MyPortal server.

This document covers the architecture, security model, RMM deployment, and
troubleshooting. The HTTP / WebSocket API reference lives in
[`docs/api/tray.md`](api/tray.md).

---

## 1. Architecture

Every endpoint runs **two** cooperating components:

| Component | Privileges | Lifetime | Role |
| --- | --- | --- | --- |
| **Tray service** | `LocalSystem` (Windows) / `root` (`LaunchDaemon` on macOS) | Long-running, survives reboots and user switching | Holds the persistent connection to MyPortal, performs enrolment, dispatches commands, collects facts, manages auto-update |
| **Tray UI agent** | Logged-in user, per interactive console session | Spawned by the service when a console session appears, terminated on logoff/lock | Renders the tray icon, menus, notifications, and chat window |

```
┌────────────────────┐  WebSocket  ┌────────────────────┐
│   MyPortal server  │◀───────────▶│   Tray service     │  privileged daemon
│  /ws/tray/{uid}    │             │   (SYSTEM/root)    │
└────────────────────┘             └─────────┬──────────┘
                                             │ named pipe / unix socket
                                             ▼
                                  ┌────────────────────┐
                                  │   Tray UI agent    │  per console session
                                  │   (user context)   │
                                  └────────────────────┘
```

On Windows the service and UI talk over the `\\.\pipe\myportal-tray` named
pipe. Only SYSTEM and Administrators can create or own it, signed-in users can
only connect, and the UI checks that the process serving the pipe runs as
LocalSystem before it trusts any chat or notification from it. If another
process already holds the pipe name, the service retries for two minutes and
then logs `IPC server: … chat delivery disabled`.

### Why split service from UI?

* On Windows, services run in **session 0** which cannot draw UI in the
  active interactive session. Using `CreateProcessAsUser` against the
  active console session token (`WTSGetActiveConsoleSessionId` /
  `WTSQueryUserToken`) gives us a UI process in the user's session.
* On macOS, `LaunchDaemons` cannot show UI; `LaunchAgents` can, and they
  run per-user. The daemon signals the agent via a local socket. launchd
  starts the agent at login; the daemon also checks every minute and loads
  or starts it for the console user if launchd has not (for example after
  an upgrade), so the menu-bar icon returns without a fresh login. An agent
  the user quit is left alone until a chat needs it.
* This separation is also our defence against showing chat windows in
  background (RDP/SSH) sessions — chat is delivered **only** to the
  **active console session**.

### Overseer

A third service, **MyPortal Overseer** (`MyPortalOverseer` on Windows and
Linux, `io.myportal.overseer` on macOS), runs next to the tray service and the
RMM agent. Its only job is to keep both of them connected to MyPortal. It is
installed and updated with the tray (it is the same executable started as
`myportal-tray-service overseer`) but runs as its own process, so it keeps
working when the tray service is stopped or stuck.

| Check | How often | What it does |
| --- | --- | --- |
| Is each service running? | Every minute | A tray service or RMM agent that is installed and enabled but has been stopped for 3 minutes is started. The wait lets installers, updates and repairs stop and replace a service without interference. A service set to **Disabled** is left alone. |
| Is MyPortal hearing from it? | Every 5 minutes | The overseer reports to `POST /api/tray/overseer/report` with the tray device's token. MyPortal answers with how long ago it last heard from the tray's live connection and from the RMM agent (worked out on the server, so a wrong device clock does not matter). A running service MyPortal has not heard from for 5 minutes, on two reports at least 5 minutes apart, is restarted. On Windows a service that does not stop within 45 seconds has its process ended. |

The overseer never restarts anything while it cannot reach MyPortal itself:
when the network or the server is down a restart cannot help. Repeated
recoveries of the same service back off (10 minutes, then 20, 40 … up to 2
hours) and the back-off resets once the service is connected again. Before
the tray has enrolled, and for an RMM agent MyPortal does not know about, only
the "is it running" check applies.

Every start and restart is sent with the next report and recorded in the
audit log as `tray.overseer.recover` against the tray device, with the
service, the reason (for example "MyPortal last heard from the RMM agent
20m0s ago") and whether it worked. **Admin → Tray → Devices** shows each
device's overseer version and when it last reported; *Not reporting* means
the device runs a tray release without the overseer or the overseer cannot
reach MyPortal.

Logs: `overseer.log`, in the same folder as the tray service's `service.log`,
and `journalctl -u MyPortalOverseer` on Linux. Uninstalling the tray removes the
overseer first, so it cannot restart services that are being removed.

---

## Reporting frequency and Check in now

Updated agents separate routine reporting from urgent work:

| Work | Automatic schedule |
| --- | --- |
| Tray facts/heartbeat and routine Defender status | Every 1–2 hours, with jitter |
| Tray configuration and icon | Every 6 hours, plus up to 30 minutes of jitter |
| RMM device facts and thermal status | Every 2 hours |
| RMM inventory due lookup | Every 2 hours; snapshots remain daily unless requested |
| Defender detections | Local Windows events trigger immediate uploads; failed uploads retry |
| Script execution | Existing 25-second RMM long poll; queued scripts wake it early |

WebSocket keepalives, chats, administrator commands, and configured monitoring
checks/event-log collection retain their responsive channels. Defender commands
use WebSocket wakeups instead of a 15-second REST poll; a 1–2 hour fallback
poll recovers missed wakeups. Startup, explicit configuration changes, and manual
refreshes can update the tray sooner than its automatic six-hour interval.

After a computer restarts, the tray service can start before Windows Defender.
For the first 10 minutes it re-checks any antivirus, real-time or tamper
protection that reads as off once a minute, and reports it as off only if it
stays off. A genuine problem is therefore reported up to about 10 minutes after
a restart. Update the tray agent to receive this change.

Technicians with permission to run RMM scripts can choose **Check in now** in
the asset editor. It queues an audited task that performs device facts, thermal
status, hardware/software inventory, configured checks, and Windows event logs
without waiting for their timers. The tray service is also asked to refresh
its facts, configuration, and Defender reports. Follow the task in the asset's
run history to see completed or failed steps. The existing hardware/software
**Refresh now** buttons use the same task. Normal schedules are unchanged.

Deploy updated tray and RMM agents to activate these schedules and the native
full-check-in task. Older RMM agents show an update-required result for the new
task. A server-only update cannot replace an installed agent's timers.

## 2. Server-side data model

Migration `migrations/235_tray_app.sql` creates four tables and two
companion columns:

* `tray_install_tokens` — short-lived per-company tokens used by the
  installer. Hashed at rest.
* `tray_devices` — one row per enrolled endpoint. Stores the long-lived
  `auth_token` hash, status (`pending` / `active` / `revoked`), facts,
  and last-seen metadata.
* `tray_menu_configs` — menu templates. `scope ∈ {global, company, tag,
  device}`; resolution precedence is **device &gt; tag &gt; company &gt; global**
  (most specific enabled config wins). Individual items can carry advanced
  device rules — see
  [Device-specific menu items](#43-device-specific-menu-items-advanced-rules).
* `tray_command_log` — audit trail of commands the server pushes to a
  device (chat invitations, refresh, ping).

Plus:

* `chat_rooms.tray_device_id` (nullable FK) — links a Matrix room to the
  device that originated it.
* `companies.tray_chat_enabled` (boolean) — per-company toggle for
  technician-initiated chats. Default off.

Migrations are applied automatically at startup and are idempotent.

---

## 3. HTTP & WebSocket API

| Path | Method | Auth | Purpose |
| --- | --- | --- | --- |
| `/api/tray/enrol` | POST | Install token in JSON body | Exchange the install token for a per-device `auth_token` |
| `/api/tray/config` | GET | Bearer auth_token | Resolved menu + branding + env-var allowlist + chat toggle |
| `/api/tray/chat-app` | GET | Bearer auth_token | Version, build ID, SHA-256, signature and download path of the chat app for `?os=windows\|darwin&arch=amd64\|arm64` (default Windows); 404 when no signed build is cached |
| `/api/tray/heartbeat` | POST | Bearer auth_token | Liveness ping; updates console user, IP, agent version |
| `/api/tray/overseer/report` | POST | Bearer auth_token | Overseer report: local service state and recoveries (audited); returns seconds since MyPortal last heard from the tray WebSocket and the RMM agent |
| `/api/tray/device-key` | POST | Bearer auth_token | Register the device's Ed25519 public key once (409 when a different key is registered) |
| `/ws/tray/{device_uid}` | WS | Bearer/`X-Tray-Token` header, then a signed challenge when the device has a key | Bidirectional command channel |
| `/api/tray/{device_uid}/chat/start` | POST | Authenticated technician | Create a Matrix room and push `chat_open` |
| `/api/tray/admin/install-tokens` | GET / POST | Super admin | List / create install tokens |
| `/api/tray/admin/install-tokens/{id}/revoke` | POST | Super admin | Revoke an install token |
| `/api/tray/admin/deployment-links` | GET / POST | Super admin | List / create deployment URLs |
| `/api/tray/admin/deployment-links/{id}/revoke` | POST | Super admin | Revoke a deployment URL and its install token |
| `/deploy/{slug}` | GET | Deployment URL slug | Public download page for one company |
| `/deploy/{slug}/windows.exe`, `/windows.msi` | GET | Deployment URL slug | Company-specific signed Windows installers |
| `/deploy/{slug}/windows.intunewin` | GET | Deployment URL slug | The company MSI packaged for Microsoft Intune |
| `/deploy/{slug}/macos.zip` | GET | Deployment URL slug | pkg plus its settings file |
| `/api/tray/admin/deployment-links/{id}/rebuild` | POST | Super admin | Queue a new Windows installer build |
| `/api/tray/build-agent/jobs/claim` | POST | API key | Build agent claims the next build |
| `/api/tray/build-agent/jobs/{id}/artifacts/{msi\|exe}` | PUT | API key | Build agent uploads an installer (raw body) |
| `/api/tray/build-agent/jobs/{id}/complete`, `/fail` | POST | API key | Build agent finishes or reports a failure |
| `/deploy/{slug}/install.ps1`, `/install.sh` | GET | Deployment URL slug | RMM install script with the token filled in |
| `/api/tray/admin/configs` | GET / POST | Super admin | List / create menu configurations |
| `/api/tray/admin/configs/{id}` | PUT / DELETE | Super admin | Update / delete (item `target_rules` are validated; invalid rules return 422) |
| `/api/tray/admin/configs/targeting/fields` | GET | Super admin | Advanced rule fields and operators (same catalogue as RMM checks) |
| `/api/tray/admin/configs/targeting/preview` | POST | Super admin | Preview active tray devices matching a scope + an item's rule tree |
| `/api/tray/admin/devices` | GET | Helpdesk technician | List enrolled devices |
| `/api/tray/admin/devices/{id}/revoke` | POST | Super admin | Revoke a device, its RMM agents, its open connection and popup chat sessions |
| `/api/tray/{device_uid}/troubleshoot` | POST | Helpdesk / super admin | Ask an active device to run the AI troubleshooting agent for a ticket (queues + pushes a `troubleshoot` WS command) |
| `/api/tickets/{ticket_id}/troubleshoot-complete` | POST | Device bearer | AI agent reports generated guidance + sanitized log bundle for a ticket (multipart) |
| `/api/health-checks/{id}/device-status` | POST | Device bearer | Health check progress (see [Health Check](../administration/Health%20Check.md)) |
| `/api/health-checks/{id}/device-result` | POST | Device bearer | Health check snapshot and redacted log bundle (multipart) |
| `/api/tray/minidumps` | POST | Device bearer | Windows blue screen dumps the device decoded; only a summary is sent, never the dump file (see [Minidump Analysis](../administration/Minidump%20Analysis.md)) |

All endpoints appear in the Swagger UI at `/docs` per project convention.

### WebSocket protocol (JSON, line-delimited)

When the device has registered a key, the first message after the socket
opens is a challenge. The device must answer within 15 seconds or the
socket closes with code 4401, and nothing else is sent until it does:

* Server: `{"type": "challenge", "nonce": "<random>"}`
* Device: `{"type": "auth", "signature": "<base64 Ed25519 signature>"}` over
  `myportal-tray-ws-v1\ndevice_uid=<device_uid>\nnonce=<nonce>\n`

**Server → device:**
* `{"type": "ping"}`
* `{"type": "config_changed", "version": <n>}`
* `{"type": "chat_open", "room_id": <int>, "matrix_room_id": "...", "subject": "..."}`
* `{"type": "show_notification", "title": "...", "body": "..."}`
* `{"type": "run_menu_action", "node_id": "..."}` *(only for whitelisted server-defined actions)*
* `{"type": "troubleshoot", "ticket_id": <int>, "command_id": <int>, "prompt": "...", "llm_base_url": "...", "llm_model": "..."}` *(AI troubleshooting: the device collects sanitized local logs, asks a local LLM for guidance, then POSTs the result back to `troubleshoot-complete`. Fields are flat top-level JSON. MyPortal never sends its LLM API key to devices, so this direct mode only works with an LLM the device can reach without one; the ticket AI troubleshooter calls the LLM from the server instead.)*
* `{"type": "troubleshoot", "ticket_id": <int>, "command_id": <int>, "mode": "collect_logs", "log_requests": [{"source": "System", "reason": "...", "hours": 24}]}` *(Multi-stage troubleshooter: the device collects only the allowlisted log sources named, scrubs them and uploads them to `troubleshoot-complete`; the server analyses them. No LLM credentials are sent.)*
* `{"type": "health_check", "command_id": <int>, "health_check_id": <int>, "phase": "snapshot"|"logs", "log_requests": [...], "extra_log_folders": [...], "extra_event_logs": [...], "allow_pawnio": <bool>, "event_days": <int>}` *(AI health check: the device reads a read-only health snapshot (and, on physical Windows hardware when allowed, hardware sensors through a temporarily installed PawnIO driver), collects the named allowlisted logs and uploads them to `/api/health-checks/{id}/device-result`. See [Health Check](../administration/Health%20Check.md).)*

**Device → server:**
* `{"type": "pong"}`
* `{"type": "heartbeat", "console_user": "...", "agent_version": "..."}`
* `{"type": "env_snapshot", "values": {"USERNAME": "..."}}`
* `{"type": "chat_message", "room_id": <int>, "body": "..."}`
* `{"type": "chat_typing", "room_id": <int>}`
* `{"type": "menu_invoked", "node_id": "..."}`
* `{"type": "error", "code": "...", "message": "..."}`

---

## 4. Menu node schema (`payload_json`)

Each entry in `payload_json` is a JSON object:

| `type` | Other fields | Renders as |
| --- | --- | --- |
| `label` | `label` | Static disabled text |
| `link` | `label`, `url` | Opens URL in default browser |
| `submenu` | `label`, `children: [node, …]` | Nested submenu |
| `display_text` | `label`, `text_id` | Opens a small window with the configuration's `display_text` |
| `env_var` | `label`, `name` | Reads the env var (must be on the allowlist) and shows the value in a popup |
| `open_chat` | `label` | Opens the helpdesk chat window |
| `rmm_script` | `label`, `script_id`, `entries`, `confirm`, `node_id` | Runs a MyPortal RMM script (from Gitea) on this computer through its RMM agent |
| `separator` | — | Horizontal divider |

A built-in default menu is returned when no configuration matches a
device — see `app/services/tray.py::_default_menu()`.

### 4.1 Company-conditional menu nodes

Any menu node can include company visibility conditions. The server evaluates
these conditions against the company assigned to the tray device before sending
the menu payload to the agent. This lets admins expose a TRMM script, link,
submenu, or any other node only to the companies where it applies.

| Field | Type | Description |
| --- | --- | --- |
| `visible_company_ids` | array of integers | Optional allowlist. When present, the node is shown only when the device's `company_id` is in this list. |
| `hidden_company_ids` | array of integers | Optional denylist. When present, the node is hidden when the device's `company_id` is in this list. |

Example TRMM script node visible only for company IDs `12` and `34`:

```json
{
  "type": "TRMM_Script",
  "label": "Run onboarding script",
  "script_id": 123,
  "script_name": "Onboarding",
  "visible_company_ids": [12, 34]
}
```

The **Tray Settings → Menu configurations** (`/admin/tray#menu-configurations`) menu-node editor exposes these as
**Show only for companies** and **Hide for companies** dropdown fields on
every row. Empty submenus are removed after their children are filtered out.

### 4.1a Running a MyPortal RMM script from the tray

Choose the `rmm_script` node type in **Tray Settings → Menu configurations** (`/admin/tray#menu-configurations`), pick
a script synced from Gitea and fill in its parameters and environment
variables. Values can use MyPortal variables such as `{{asset.name}}`,
`{{asset.custom.Name}}` or `{{company.variables.Name}}`, resolved for each
computer when the item is clicked. Tick **Ask the user before running** to show
a Yes/No prompt first.

```json
{
  "type": "rmm_script",
  "label": "Clear Teams cache",
  "script_id": 12,
  "script_name": "Clear-TeamsCache",
  "node_id": "4cf9cfa49e6f3f8c",
  "confirm": true,
  "entries": {"param:Restart": "true", "env:TENANT_ID": "{{company.variables.TenantId}}"}
}
```

When clicked, the tray calls `POST /api/tray/rmm-script` with only `script_id`
and `node_id`. MyPortal checks the item is in that device's resolved menu,
that the script is available to the device's company and that the computer has
an active MyPortal RMM agent, then queues the run with the values saved on the
item. `entries` are never sent to the tray. The run shows in RMM run history as
started from the **Tray menu**; a second click while it is still queued or
running is refused. Saved values are visible to anyone who can edit tray
configurations, so put secrets in a company variable and reference it.

---

### 4.2 Displaying an environment variable in the tray menu

Follow these steps to add a menu item that shows the value of a Windows or macOS environment variable when a user clicks it.

**Step 1 — Identify the variable name**

Decide which environment variable you want to surface. Common examples:

| Variable | Platform | Typical value |
| --- | --- | --- |
| `USERNAME` | Windows | `jsmith` |
| `USERDOMAIN` | Windows | `CORP` |
| `COMPUTERNAME` | Windows | `LAPTOP-001` |
| `USER` | macOS | `jsmith` |
| `HOSTNAME` | macOS | `jsmith-mbp` |

The variable name is **case-insensitive** — `username` and `USERNAME` are treated the same way.

**Step 2 — Add the variable to the configuration allowlist**

The tray client will only read variables that are explicitly listed in the resolved configuration's allowlist. Values are read on the client device and are **never** sent to the server.

1. Go to **Tray Settings → Menu configurations** (`/admin/tray#menu-configurations`) and open (or create) the configuration you want to edit.
2. In the **Environment variable allowlist** field, enter the variable names as a comma-separated list, for example:

   ```
   USERNAME,USERDOMAIN,COMPUTERNAME
   ```

3. Save the configuration.

**Step 3 — Add an `env_var` menu row**

In the same configuration, use the **Menu nodes** list editor and add a row with type `env_var`. Populate the required fields:

| Field | Type | Description |
| --- | --- | --- |
| `type` | string | Must be `"env_var"` |
| `name` | string | Exact environment variable name, e.g. `"USERNAME"` |
| `label` | string | Menu item text shown to the user |

Example values for an `env_var` row:

```json
Type: `env_var`  
Name: `USERNAME`  
Label: `Logged-in user`

If you need advanced nesting, you can still use the **Advanced JSON** toggle to edit raw JSON directly.
```

**Step 4 — Save and verify**

1. Click **Save configuration** in the admin UI.
2. The server broadcasts a `config_changed` WebSocket message to all devices that match this configuration's scope. The tray client reloads its menu automatically within a few seconds.
3. Right-click the tray icon on the target device. You should see the menu items you added.
4. Click a **"Logged-in user"** (or equivalent) item — a small popup window displays the current value of that variable. If the variable is not set on the device, the popup shows `(not set)`.

**Troubleshooting**

| Symptom | Cause | Fix |
| --- | --- | --- |
| Menu item shows `(not set)` | The variable is not in the user's environment | Confirm the variable exists by running `echo %USERNAME%` (Windows) or `echo $USERNAME` (macOS) in a terminal logged in as that user |
| Menu item does not appear at all | The variable name is not in the allowlist | Re-check the **Environment variable allowlist** field in the configuration — names must match exactly (the check is case-insensitive) |
| Menu does not refresh | Device is offline or WebSocket is disconnected | The client re-fetches config on reconnect; restart the tray service if the issue persists |

---

### 4.3 Device-specific menu items (advanced rules)

Any menu item can carry **advanced device rules**, built with the same rule
builder RMM checks use (Tray Settings → Menu configurations → edit an item →
*Only show on devices that match rules*). The item is shown only on devices
whose inventory matches, for example:

* devices with a particular app installed (`Installed software name`
  contains `AutoCAD`),
* devices at one site (`Location` equals `Brisbane office`),
* a type of client (`Company tag` is one of `Legal`, or a company custom
  variable),
* any mix of those, with nested AND / OR groups.

The rules are stored on the node as `target_rules` (a rule tree, validated on
save) and combine with the company conditions in §4.1. Each tray device asks
for its own menu (`GET /api/tray/config`), so the server filters the items per
asset. The configuration itself is still chosen by scope (device &gt; tag &gt;
company &gt; global).

* Items without rules are always shown.
* An item whose rules do not match is removed; a submenu with rules hides its
  whole subtree, and a submenu emptied by filtering is removed.
* `target_rules` is never sent to the device.

Inventory comes from the linked asset's MyPortal RMM agent (hardware,
software, network) when there is one; otherwise from the asset, company, tags
and custom fields plus the tray device's own hostname, OS and IP. Without an
RMM agent software rules never match. Items with rules are hidden from a
device with no company, from one whose inventory cannot be loaded, and when
their rules cannot be read.

**Preview matching devices** on an item shows which active tray devices in the
configuration's scope match its rules. Saving any configuration pushes
`config_changed` to connected devices; inventory changes (such as installing
an app) are picked up the next time the device fetches its config (start-up,
the next `config_changed`, or a manual refresh from the tray).

Menu-level rules from the first version of this feature are no longer used:
migration 514 disables any configuration that was saved with them, keeping
the rules in `tray_menu_configs.target_rules`. Move them onto items and
re-enable the configuration.

## 5. Security model

* **Tokens.** Install tokens and per-device auth tokens are 32-byte
  URL-safe random values. Only their SHA-256 hashes are stored (column
  `*_hash`); a 12-character `*_prefix` is kept for display so admins can
  identify which token is which without exposing the secret.
* **Re-enrolment.** An install token is shared by every device in the
  company, so it cannot re-key a device that is already in use. Calling
  `/api/tray/enrol` again with the same `device_uid` only works for a device
  that enrolled in the last 7 days and has never checked in (a tray retrying
  after a lost response); it returns 409 otherwise. To enrol a machine again,
  revoke and delete its device in MyPortal first. Once enrolled, the Windows
  tray removes the install token from `HKLM\Software\MyPortal\Tray`.
* **Device keys.** The tray service makes its own Ed25519 key pair on first
  start and keeps the private key in `device-key` in its state folder,
  readable only by SYSTEM/root and Administrators. It sends the public key
  when it enrols; devices enrolled by older releases register it once with
  their device token (`POST /api/tray/device-key`). From then on the
  WebSocket, which carries every command MyPortal sends the device, opens
  only after the device signs a fresh challenge, so a device token copied
  from a log, a backup or the network is not enough to receive the device's
  commands. The first key a device registers is kept; the portal refuses a
  different one. If a reinstall replaced the key but kept the device's
  token, the tray logs that the portal holds a different key and stays
  offline: a super administrator chooses **Reset key** for the device under
  Tray → Devices, and the device registers its new key on its next
  connection. The device list shows *Device key registered* for devices that
  have one. The HTTP endpoints still accept the device token alone.
* **Scoped auth.** Tray tokens authenticate **only** the `/api/tray/*`
  device endpoints and the `/ws/tray/*` socket. They cannot call any
  other API. Admin endpoints require an authenticated user with the
  super-admin (or, for read-only device list, helpdesk-technician) flag.
* **Env-var allowlist.** A device may only request env vars listed in
  the resolved configuration's `env_allowlist`. The server **never**
  receives env values automatically — they are read on the client and
  shown only to the local user.
* **Per-company chat toggle.** `companies.tray_chat_enabled` (default
  `false`) gates technician-initiated chats. Super admins bypass this
  check.
* **Chat app download.** The Windows and macOS installers do not include the chat app.
  Devices with chat enabled download it from MyPortal within about 15 minutes
  and install it only if the release signature is valid. Until then chat opens
  in an Edge or Chrome app window, or in the default browser on a Mac with
  neither. Later tray updates download it again only
  when the chat app itself changed.
* **CSRF.** All token-bearer endpoints are exempt from session-cookie
  CSRF because they cannot be triggered from a browser cookie context.
* **Rate limiting.** Configure `TRAY_ENROL_RATE_LIMIT` and
  `TRAY_HEARTBEAT_RATE_LIMIT` in `.env`.
* **Sanitisation.** Display text passes through `sanitize_rich_text` on
  save; the same allowlist as the rest of the portal applies.
* **Matrix dependency.** Chat features are gated on `matrix_enabled` —
  when Matrix is disabled, `chat_enabled` is `false` in
  `/api/tray/config` and `chat/start` returns 404.

---

## 6. RMM deployment

### Deployment URLs

**Tray Settings → Deployment URLs** (`/admin/tray#deployment-urls`) creates a
private magic link for one company. Whoever opens it gets a page with
*Download for Windows* and *Download for macOS* buttons, so no token needs to
be typed or pasted. The company-specific packages are only ever served by
MyPortal through that link; nothing is published to GitHub, and the public
release installers (MSI, pkg, DMG) are built exactly as before.

* **Windows** downloads a signed setup `.exe` (`MyPortal-Tray-<Company>-Setup.exe`), with the matching `.msi` linked
  for IT teams. Both are built for that company by the Windows build agent,
  with `MYPORTAL_URL` and `ENROL_TOKEN` baked in as MSI property defaults (a
  command-line value still overrides them). Until a build server is set up, or
  while a build is running, the page says the Windows installer is being
  prepared. See [Tray Build Server](Tray%20Build%20Server.md).
* **Microsoft Intune** can deploy the same MSI from
  `<link>/windows.intunewin`, linked on the download page and under
  *Microsoft Intune* on the admin page once the Windows build is ready.
  MyPortal packages the MSI on the server the first time it is downloaded,
  the same way `IntuneWinAppUtil.exe` does, so no extra tooling is needed on
  the build server. In Intune, add an app of type **Windows app (Win32)** and
  upload the file; the install command (`msiexec /i ... /qn`) and MSI
  details are filled in from the package. Because the tray updates itself and
  each MSI has a new product code, replace the MSI detection rule with a file
  rule: `%ProgramFiles%\MyPortalTray`, `myportal-tray-service.exe`, *File or
  folder exists*.
* **macOS** downloads a zip with the cached `myportal-tray.pkg`, its
  `myportal-tray.env` settings and `Install MyPortal Tray.command`, which
  writes the settings and runs the pkg after asking for the Mac password.
* **Linux** computers run `curl -fsSL '<link>/install.sh' | sudo bash` in a
  terminal; the page shows this command when the server has the Linux package
  cached. It adds the tray icon on desktops and installs only the background
  service on servers. Add `-s -- --headless` after `bash` to skip the icon.
* **RMM tools** can use the one-liners shown on the admin page:
  `irm '<link>/install.ps1' | iex` on Windows, or
  `curl -fsSL '<link>/install.sh' | sudo bash` on macOS and Linux.
  If the tray is already installed, these scripts make no changes and exit
  successfully with "MyPortal Tray is already installed", so rerunning a
  deployment policy is safe.

Each link owns its own company install token, and both expire together after
the period chosen when the link is created: 1, 7, 30 or 90 days, 1 year, or
no expiry (default 7 days). An admin can revoke any link at any time from the
Deployment URLs page, including links with no expiry.
Once a link expires or is revoked its page stops working, and any package
already downloaded from it can no longer enrol new devices. Revoking also
deletes the link's built installers. Devices already enrolled are unaffected.

`{{ tray.deploymentUrl }}` inserts a company's deployment URL into
automations, scheduled tickets, notifications, ticket canned responses,
message templates and email signatures. It resolves for the company in the
current context (for example the ticket's company), using the active link
that stays valid longest; links with no expiry come first and the newest wins
a tie. It is empty when the company has no active link or `PORTAL_URL` is not
set. `{{ TRAY_DEPLOYMENT_URL }}` and `{{ tray_deployment_url }}` are aliases.
The link is a credential: the slug is stored as an HMAC hash for lookup and
encrypted so admins can copy it again, and every `/deploy` response is sent
with `Cache-Control: no-store` and `Referrer-Policy: no-referrer`.

### Tactical RMM ticket URL Action

MyPortal can open its ticket form directly from a Tactical RMM agent and link
the resulting ticket to that agent's synced asset. First import the Tactical
RMM assets so that the `TrayAgentID` agent custom field contains the enrolled
MyPortal tray device UID. Then add a URL Action under **Settings → Global
Settings → URL Actions** with this pattern (replace the hostname):

```text
https://portal.example.com/api/tray/ticket-form/url-action?TrayAgentID={{agent.TrayAgentID}}
```

The variable name is case-sensitive. Tactical RMM URL-encodes the custom-field
value. The URL Action needs a signed-in MyPortal helpdesk technician (or super
admin): anyone else is sent to the login page first and returns to the form
afterwards, because a device UID alone is not a secret. MyPortal accepts only
an active tray device that is linked to an asset, then redirects the browser
to a short-lived encrypted MyPortal ticket form.
The URL Action never exposes the internal asset or device database ID.

### Windows (PowerShell)

```powershell
$url   = 'https://portal.example.com'
$token = 'PASTE-INSTALL-TOKEN-HERE'
$dir   = Join-Path $env:TEMP ('myportal-tray-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $dir | Out-Null
icacls.exe $dir /inheritance:r /grant:r '*S-1-5-18:(OI)(CI)F' '*S-1-5-32-544:(OI)(CI)F' | Out-Null
Invoke-WebRequest -Uri "$url/static/tray/myportal-tray.msi" -OutFile "$dir\myportal-tray.msi"
msiexec.exe /i "$dir\myportal-tray.msi" `
    MYPORTAL_URL="$url" ENROL_TOKEN="$token" /qn
```

### macOS (bash)

```bash
URL='https://portal.example.com'
TOKEN='PASTE-INSTALL-TOKEN-HERE'
DIR="$(mktemp -d)"
curl -fsSL --proto =https "$URL/static/tray/myportal-tray.pkg" -o "$DIR/myportal-tray.pkg"
sudo /bin/sh -c "
    umask 077
    echo MYPORTAL_URL=$URL  >  /Library/Preferences/io.myportal.tray.env
    echo ENROL_TOKEN=$TOKEN >> /Library/Preferences/io.myportal.tray.env
"
sudo installer -pkg "$DIR/myportal-tray.pkg" -target /
```

The admin **Install tokens** page generates these snippets pre-filled
with the portal URL and a freshly-minted token (shown once). They download
into a new folder with a random name that other local users cannot change:
a fixed path such as `C:\Windows\Temp\myportal-tray.msi` or
`/tmp/myportal-tray.pkg` could be swapped for another installer before it runs
with administrator rights.

### Uninstall

The uninstaller removes the service, agent, registry/plist, and
keychain item. It does **not** call MyPortal — server-side revocation
is a separate explicit action so a wiped device can't silently
re-enrol with the same token. Use the **Devices** admin page to
revoke.

---

## 7. Client (`tray/`)

The Go client lives in the `tray/` folder of this repository (it can
be moved to a sibling repo before GA — see Phase 5 of the rollout
plan). Layout:

```
tray/
├── service/        # Privileged daemon (Windows Service / launchd LaunchDaemon)
├── ui/             # Per-session unprivileged tray UI agent
├── installer/
│   ├── windows/    # WiX/MSI project
│   └── macos/      # pkgbuild/productbuild scripts
├── go.mod
├── Makefile
└── README.md
```

See `tray/README.md` for build instructions.

---

## 8. Troubleshooting

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| `/api/tray/enrol` returns 401 | Install token expired / revoked / typo | Generate a new token in admin UI |
| `/api/tray/enrol` returns 409 "Device is already enrolled" | The device ID belongs to a device that has already checked in | Revoke and delete the device on the Devices admin page, then reinstall |
| Tray icon never appears after install | UI agent could not be launched in the active console session | Check service logs; ensure the user has logged in interactively at least once |
| Tray shows the default icon instead of the branded one | The UI could not download or decode the icon | The tray uses the configuration's **Branding icon URL** (.ico or PNG), then the icon uploaded under **Admin > Tray**. Check the UI log for `Tray icon` lines naming each URL tried and why it failed |
| "Chat with this device" button missing | Company has `tray_chat_enabled = 0`, or Matrix is disabled | Toggle on the company edit page; verify `MATRIX_ENABLED=true` |
| Chat opens in a browser window on Windows or macOS | The chat app has not been downloaded yet | Check that the *Update tray icon installer* task has run since the last release and that the release is signed, then look for `Chat app` lines in the service log |
| `env_var` menu node returns "not allowed" | Variable not in the configuration's allowlist | Add it on the configuration editor |
| The tray or RMM agent keeps being restarted | The overseer sees the service running but MyPortal is not hearing from it (for example a proxy that blocks WebSocket upgrades) | Check the `tray.overseer.recover` audit entries for the reason and the service's own log for why it cannot connect; restarts back off to once every 2 hours |
| Devices show as **Unlinked** | Hostname / serial didn't match an existing asset | Manually associate via the Devices admin page (coming in Phase 2.x) |

---

## 9. Rollout phases

This PR delivers Phase 1 (server foundation) plus the Phase 2
chat-start and websocket plumbing. Subsequent PRs cover:

1. ~~Phase 1 — Server foundation~~ ✅
2. ~~Phase 2 — Realtime / chat-start~~ ✅
3. Phase 3 — Windows client MVP (signed MSI, `kardianos/service`,
   `getlantern/systray`, embedded webview)
4. Phase 4 — macOS client MVP (LaunchDaemon + LaunchAgent + signed
   `.pkg`, Developer ID + notarization)
5. Phase 5 — Auto-update, diagnostics upload, RMM packaging,
   load-test the WS hub at ~10k concurrent devices
6. Phase 6 — Branding/theming, per-tag config overrides,
   notifications, localisation scaffolding

---

## 10. Phase 5/6 additions

### Auto-update (`GET /api/tray/version`)

The service polls this endpoint every 6 hours. Response:

```json
{"version": "0.2.0", "download_url": "https://…/myportal-tray.msi", "required": false, "sha256": "…", "signature": "…"}
```

Publish a new version from the **Tray > Versions** admin page or via:

```
POST /api/tray/admin/versions
{"version": "0.2.0", "platform": "windows", "download_url": "…", "required": false}
```

The tray app updates itself, so no RMM script is needed to keep it current.
When the published version is newer than the one it runs, the service
downloads the installer, checks it against the published SHA-256 and the
release signature (see *Release signing* below), and runs it silently (`msiexec /qn` on Windows, `installer -pkg` on macOS). The
installer replaces and restarts the service. It never reinstalls the version
it runs or moves to an older one. A technician can also send the `update`
command to check straight away.

To have devices download the installer from MyPortal rather than GitHub,
use the **Installers on this server** list on the Versions page. It shows the
MSI and pkg the **Update tray icon installer** scheduled task downloaded and
publishes one in a click, with its digest. When that task downloads a newer
release, publish it too: the file at that address changes, so devices refuse
the old entry's digest until the new version is published.

On Windows the upgrade keeps the device's settings. The updater passes the
portal URL and auto-update setting to the MSI, and MSIs from this release on
read the saved portal URL, enrolment token and auto-update setting before the
old version is removed. If an older installer has blanked the portal URL, the
service falls back to the address saved when the device enrolled.

On macOS the settings in `/Library/Preferences/io.myportal.tray.env` are not
part of the package, so the upgrade leaves them in place.

On both platforms the installer log is written to `update-installer.log` next
to the service log (`/Library/Logs/MyPortal/tray` on macOS) and replaced by
each update. On macOS it holds the `installer` output, including the package
scripts' output.

### Automatic releases

When a change to the tray app is merged into `main`, the **Release** workflow
(`.github/workflows/release.yml`) tests it, publishes the next patch version as
a GitHub release, builds every installer, and then starts **Sign release**. Changes only to documentation, Go tests or the Windows build
server's scripts are not released.

Two steps are left for a maintainer: approve the **Sign release** run, then
publish the version on the **Tray > Versions** page.

Releases that only update MyPortal itself contain no tray installers. MyPortal
keeps offering the newest release that has them, so devices have nothing to
download, company installers are not rebuilt and there is nothing to sign. The
tray app's version can therefore be lower than MyPortal's.

- The RMM agent is built only when it has changed, and keeps its own version. A
  change to only the RMM agent waits for the next release, or start **Release**
  from the Actions tab to ship it without a new tray app. See [RMM agent
  versions](#rmm-agent-versions-get-apirmmagentversion).
- If a build fails, use **Re-run failed jobs** on the run. The release is
  kept, and signing starts once the builds pass.
- If a run was cancelled before it published anything, start **Release** from
  the Actions tab. It does nothing when nothing has changed.
- To release the tray app again without a change to it, for example after
  renewing the code-signing certificate, start **Release** with *Release a new
  tray app even if it has not changed* ticked. The RMM agent has the same
  option.
- For a new minor or major version, publish the release by hand. The builds
  start on their own, for each agent only if it changed, and later releases
  count on from that version.

### RMM agent versions (`GET /api/rmm/agent/version`)

The RMM agent has its own version. Updating the tray app does not change it, and
a new RMM agent does not need a new tray app.

Super admins publish it under **RMM agent** on the **Tray > Versions** page, from
the signed builds on this server, to every device or a share of them first
(*Rollout %*). At startup and every two hours the tray service asks which version
is published for the device:

- An older agent is updated to it. An agent is never moved to an older version.
- Until a version is published, installed agents stay on the version they have.
- New installs and repairs use the published version or, when there is none, the
  newest signed build on this server. A repair keeps an agent that is already
  newer on its own version.

Tray apps released before the RMM agent had its own version keep the agent at
the tray app's version. Update the tray app on those devices first.

### Release signing

Every release asset the tray app installs (the tray MSI, pkg and Linux
tarball, the Windows and macOS chat apps, and the six RMM agent builds) is signed by the **Sign release**
workflow (`.github/workflows/sign-release.yml`). **Release** starts it once
every build of the release has uploaded its files, and it asks a
maintainer to approve the
`release-signing` environment, which holds the Ed25519 private key as the
`RELEASE_SIGNING_KEY` secret. It uploads an `<asset>.sig` file next to each
asset.

The public key is built into the tray app
(`tray/internal/release/release-public-key.pem`). The tray updater and the
RMM agent installer accept a build only when its signature covers that
asset's name, the offered version and the SHA-256 of the downloaded bytes.
MyPortal caches each `.sig` with the installer it belongs to and relays it in
`/api/tray/version`, `/api/tray/chat-app` and `/api/rmm/agent/package`, but it cannot make one. A
compromised portal, or anyone between a device and GitHub, therefore cannot
get a device to install a build the project did not release. Devices also
refuse a version string they cannot compare, so they cannot be moved to an
older release.

What this means in practice:

- Approve the **Sign release** run for each tray or RMM agent release. Devices do not update
  to a release until its signatures are uploaded, and the **Update tray icon
  installer** scheduled task picks them up on its next run (run it from
  **Scheduled tasks** to do it straight away). The **Installers on this
  server** list marks each installer *Signed* or *Not signed yet*.
- A version you publish must point at a signed release installer, such as one
  from the **Installers on this server** list. Devices refuse any other
  installer.
- If a build fails, nothing is signed until every build is uploaded. Re-run
  the failed build, or run **Sign release** for that tag from the Actions
  tab, which signs whatever is uploaded and reports what is missing.
- To replace the key, generate a new one, update
  `release-public-key.pem` and the secret together, and release a tray
  version signed with the *old* key first, so devices move to a build that
  trusts the new key.

Company installers from the local build server are not affected: they are
only used for first installs from deployment links and keep the code-signing
certificate described in *Tray Build Server*.

Publish each platform's installer under its own platform. A version published
for **All** is offered to Windows and macOS devices alike, and neither can
install the other's installer.

### Diagnostics upload (`POST /api/tray/{device_uid}/diagnostics`)

The "Send diagnostics" tray menu item zips the service log directory and
posts the bundle to this endpoint (authenticated, 20 MB cap). Bundles are
stored under `media/tray_diagnostics/` and visible on the **Tray > Diagnostics**
admin page with a download link.

### Push notification (`POST /api/tray/{device_uid}/notify`)

Helpdesk technicians and super-admins can push an OS notification to any
active device:

```json
{"title": "Your ticket is updated", "body": "Ticket #1234 has a new reply."}
```

The notification is delivered immediately if the device's WebSocket is
connected to this app instance; otherwise it is queued in `tray_command_log`
for delivery on the next reconnect (full queued delivery in Phase 5.2).

### Phase 3–4 Go client highlights

- `tray/service/` — Windows Service / macOS LaunchDaemon with
  `github.com/kardianos/service`. Reads config from registry / plist,
  enrolls, keeps WS alive with exponential back-off, forwards commands
  to the UI agent over a local socket.
- `tray/ui/` — systray icon + menu renderer from `payload_json`
  (`label`, `link`, `display_text`, `env_var`, `open_chat`, `separator`,
  `submenu`). Chat window via embedded webview; `nowebview` build tag
  falls back to OS default browser (CGO=0 cross-compile).
- Installers: WiX v7 MSI (Windows) + `pkgbuild`/`productbuild` (macOS).
  RMM deployment scripts: `installer/windows/install.ps1` and
  `installer/macos/install.sh`.
- GitHub Actions workflow: `.github/workflows/tray-build.yml` — build +
  test on every PR; release artifacts on `tray/v*` tags.

---

## 11. AI Troubleshooting Agent

### Multi-stage troubleshooter (ticket assets)

The 🤖 button on an asset in a ticket's asset list runs the troubleshooter
in stages, each posted to the ticket as an internal note:

1. **Articles** - the server asks the troubleshooter LLM for published
   troubleshooting articles matching the ticket and searches the internal
   knowledge base (public articles plus the ticket's company only).
2. **Recommended steps** - the LLM turns those articles into ordered steps
   and says which endpoint logs, if any, would confirm or rule out a cause,
   with a reason for each. Sources are limited to a fixed allowlist of
   Windows Event Log channels and macOS unified-log subsystems
   (`tray/internal/agent/logsources.go`, mirrored in
   `app/services/ai_troubleshooter.py`). Log files the articles tell the
   technician to check (for example `CBS.log`, `setupapi.dev.log`,
   `NetSetup.LOG`, `IntuneManagementExtension.log`, `Report.wer`, or a macOS
   crash report) are requested as `file:<path>`; a `*` may match file or
   folder names, and `%TEMP%`, `%ProgramData%`, `%SystemRoot%`, `%AppData%`
   and `%LocalAppData%` are expanded. A file must be inside one of the
   allowlisted log folders (`tray/internal/agent/logfiles.go`) and end in `.log`, `.txt`,
   `.wer`, `.lo_`, `.ips`, `.crash`, `.panic` or `.diag`. The device reads
   at most 10 files per request (newest first; a wildcard only reads files
   changed in the requested window) and the last 1 MB of each.

   The built-in folders cover Windows and the common Microsoft applications:

   | Area | Folders |
   | --- | --- |
   | Windows | `C:\Windows\Logs`, `C:\Windows\Panther`, `C:\Windows\debug`, `C:\Windows\INF`, `C:\Windows\Temp`, `C:\Windows\Security\Logs`, `C:\Windows\System32\LogFiles`, `C:\Windows\SoftwareDistribution` |
   | Management and security | `C:\Windows\CCM\Logs`, `C:\ProgramData\Microsoft\IntuneManagementExtension\Logs`, `C:\ProgramData\Microsoft\Windows Defender\Support`, the two WER report folders, `C:\inetpub\logs\LogFiles` |
   | Office and Outlook | `%LocalAppData%\Microsoft\Office\Logs`, `%LocalAppData%\Microsoft\Olk` (new Outlook), `%LocalAppData%\Temp` (Click-to-Run setup and Outlook Logging), `C:\Windows\Temp` |
   | Teams | `%AppData%\Microsoft\Teams` (classic), the `MSTeams_8wekyb3d8bbwe` package Logs folder (new Teams), `%LocalAppData%\Microsoft\Teams`, `%LocalAppData%\Microsoft\TeamsMeetingAddin` |
   | OneDrive and Edge | `%LocalAppData%\Microsoft\OneDrive\logs`, `%LocalAppData%\Microsoft\OneDrive\setup\logs`, `C:\ProgramData\Microsoft OneDrive\setup\logs`, `C:\ProgramData\Microsoft\EdgeUpdate\Log` |
   | macOS | `/var/log`, `/Library/Logs`, `~/Library/Logs` (AutoUpdate, OneDrive, Office), `~/Library/Containers/*/Data/Library/Logs` (sandboxed Office apps), the new Teams container Logs folder, `~/Library/Application Support/Microsoft/Teams` |

   Owners can allow more folders with `TROUBLESHOOT_LOG_FOLDERS_WINDOWS` and
   `TROUBLESHOOT_LOG_FOLDERS_MACOS` (separated by `;`, for example
   `C:\ProgramData\Vendor\Logs;C:\Users\*\AppData\Local\Vendor\Logs`).
   They are added to the built-in list, sent to the device with the request
   and re-checked there; a folder must name at least two real folders, so a
   drive or `C:\Users\*` on its own is ignored.

   Extra event log channels can be allowed with
   `TROUBLESHOOT_EVENT_LOGS_WINDOWS` (separated by `;`). When a step needs a
   log that is not allowed, the plan lists it under **Logs not on the
   approved list** and it is recorded on **Admin → Required logs**, where a
   super admin can approve its channel or folder for every later run; logs
   the endpoint could not read are recorded there too (see
   [Health Check](../administration/Health%20Check.md#required-logs)).
3. **Log collection** - when logs are needed, Windows event logs that
   MyPortal already stores for the asset (see
   [RMM Event Logs](../administration/RMM%20Event%20Logs.md)) are read from
   the event log database instead of the endpoint, to save bandwidth. A log
   is read from MyPortal when the asset's RMM agent collects it with at least
   *Information or worse* kept, has checked
   in within the last 10 minutes and `EVENT_LOG_RETENTION_DAYS` keeps the
   whole window; the stored entries are scrubbed with the tray agent's
   redaction rules. Log files, macOS sources and event logs MyPortal does
   not store are still collected from the endpoint; when nothing is left to
   collect, no command is sent and the analysis starts straight away.
   For the rest, the server sends a
   `collect_logs` troubleshoot command to the asset's tray device. The
   device re-checks every source against its own allowlist, collects and
   scrubs the logs, and uploads them to `troubleshoot-complete`. The bundle
   is a `.tar.gz` with one file per log source (for example `System.log`,
   `Microsoft-Windows-WLAN-AutoConfig_Operational.log`), attached to the
   ticket as a staff-only file. On Windows the channels are read with the
   built-in `wevtutil qe` (one line per event: time, level, event ID,
   provider and message); a source that cannot be read keeps its own file
   with the reason. Each collected log file is its own file in the bundle,
   named after its path.
4. **Log analysis** - the server sends the logs to the LLM along with the
   reason each was collected and the recommended steps, and posts the
   findings, likely causes and possible solutions.

**Optional public web search.** Set `TROUBLESHOOT_WEB_SEARCH_ENABLED=true`
to also search the public web in stage 1 (off by default). Choose
`TROUBLESHOOT_WEB_SEARCH_PROVIDER=searxng` with your SearXNG instance in
`TROUBLESHOOT_WEB_SEARCH_URL` (JSON output enabled), or `brave` with a Brave
Search API key in `TROUBLESHOOT_WEB_SEARCH_API_KEY`.
`TROUBLESHOOT_WEB_SEARCH_MAX_PAGES` (1-5, default 3) caps how many result
pages are read. Only the generic search terms the AI writes are sent to the
provider, never ticket text. Pages are fetched with the outbound URL guard
(no private, loopback or cloud-metadata addresses). The steps found on each
page are posted as an extra note with its URL, ready to turn into an internal
knowledge base article.

Steps 1, 2 and 4 run on the server, so the LLM credentials never leave it.
Older tray agents ignore `mode` and upload their default log set (System,
Application and Security), which the server still analyses. Each run is
listed as "AI troubleshooter" on the LLM Usage page.

**Run Troubleshooting Bot automation action.** A ticket automation can start
the same troubleshooter without a technician, so a ticket raised by an
[event log rule](../administration/RMM%20Event%20Logs.md) or RMM check
already carries the research, steps and log analysis when someone opens it.
Add the **Run Troubleshooting Bot** action to a *Ticket created* automation
(filter on the ticket's module or subject to limit it to RMM tickets) with a
payload such as `{"ticket_id": "{{ ticket.id }}"}`. Optional fields:
`asset_id` (otherwise the first linked asset with an active tray agent, or
else the first linked asset), `context` (notes passed to the bot) and
`model` (LLM model override). Without an active tray agent the bot still
researches and plans, and reads the event logs MyPortal stores for the
asset; it cannot collect anything from the endpoint itself. The action is
skipped when no asset is linked or the requester has opted out of AI
processing, and fails when no troubleshooter LLM model is configured.
Event log rule and RMM check tickets link the device's asset before the
*Ticket created* event fires.

### Single-stage agent (API)

When an endpoint is being troubleshot, a technician can ask the device to
collect its own logs and produce an **AI-assisted diagnosis**. This is a
fully client-side pipeline: the device gathers recent logs, sanitises them,
asks a **local LLM** for guidance, and posts the result back to the server —
raw log data is never uploaded unsanitised.

### How it works

1. A technician (or super-admin) calls `POST /api/tray/{device_uid}/troubleshoot`
   with the `ticket_id` and a natural-language `prompt`. The server resolves
   the configured LLM, queues the job in `tray_command_log`, and pushes a
   `troubleshoot` command over the device WebSocket (see §3). The command
   carries the `ticket_id` / `command_id` identifiers, the `prompt`, and the
   local LLM endpoint (`llm_base_url` / `llm_model`; no API key is sent).
2. The service runs the Go agent (`tray/internal/agent/`) in a background
   goroutine: it collects up to 24 h of platform logs (Windows Event Log
   + common app logs on Windows; `log` / `Console` subsystem logs and
   common app logs on macOS), scrubs secrets, and truncates to a safe
   sample.
3. It prompts the LLM for **actionable guidance** (the LLM never executes
   anything; the response is advisory text).
4. The result — `guidance`, the `endpoint` hostname, and the sanitized
   `log_bundle` (a redacted `.tar.gz` with one file per log source, sent
   as a multipart form file) — is posted to
   `POST /api/tickets/{ticket_id}/troubleshoot-complete`.
5. The server verifies the command, attaches the bundle as a read-only
   (staff-only) ticket attachment, and stores the guidance as an internal
   ticket note.

If the LLM is unavailable the bundle is still uploaded (degraded result).
If no logs can be collected, a bundle is not sent.

### CLI

A standalone CLI wraps the same agent for one-off / development use:

```sh
# from tray/
make run-agent ARGS="-prompt 'WiFi keeps dropping' -llm-base-url http://127.0.0.1:11434 -llm-model llama3"
```

Flags: `-prompt`, `-endpoint`, `-llm-base-url`, `-llm-model`, `-llm-api-key`,
`-window` (default `24h`), `-out` (write the `.tar.gz` bundle to a file), and
`-no-llm` (skip the LLM, bundle-only). Guidance is printed to stdout; the
log bundle is written to `-out` when provided (otherwise the CLI only
reports its size). Ctrl-C cancels an in-flight LLM call.

### Makefile targets

| Target | Purpose |
| --- | --- |
| `make build-agent` | Build `dist/agent/tray-troubleshoot` (CGO=0, cross-compiles) |
| `make test-agent` | Run the `internal/agent/` unit tests |
| `make run-agent ARGS="…"` | Build + run the CLI with the given flags |
