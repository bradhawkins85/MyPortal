# SMS Gate: self-hosted two-way SMS and MMS — design

Date: 2026-12-08
Status: draft for approval (owner answers recorded)

## Intent and why

MyPortal receives SMS today through a Tasker profile on an Android phone that
posts to `POST /api/integration-modules/receive-sms/inbound`. That path is
unreliable and SMS-only. Sending already goes through SMS Gate
(`sms-gateway` module, `app/services/modules.py::_invoke_sms_gateway`), but
only from automations.

We want MyPortal to run SMS Gate's own server (the "private server" from
https://github.com/android-sms-gateway/server, with its web dashboard) on the
MyPortal host, with an Android phone running the SMS Gate app connected to it.
MyPortal then sends and **reliably receives** SMS and MMS: incoming messages
land in tickets, technicians reply by SMS/MMS from the ticket, and an SMS
inbox page shows everything that went through the phone.

## Goals

1. MyPortal's install and upgrade scripts install, configure, run and upgrade
   the SMS Gate server (backend + worker) and its web dashboard, on both
   bare-metal and Docker hosts.
2. Incoming SMS and MMS arrive through SMS Gate webhooks, are verified, are
   de-duplicated, and are filed by the existing ticket pipeline (contact
   lookup, threading, AI matching, reopening). MMS pictures become ticket
   attachments.
3. The ticket reply box can send the reply as SMS, with pictures as MMS.
4. An SMS inbox page lists every message sent and received through SMS Gate
   with delivery status and ticket links, and can start a new SMS/MMS to any
   number.
5. The "Enable SMS for this ticket" checkbox is removed from Ticket details.

## Non-goals

- Removing the Tasker endpoint. It stays, unchanged in behaviour, so existing
  phones keep working until they are moved to SMS Gate.
- Multiple phones / SIM selection. One connected device is assumed; the
  design must not prevent adding more later.
- Group MMS conversations, RCS, voice calls.
- Automatically disabling existing "send SMS on technician reply"
  automations. The owner will switch those off themselves when this ships
  (otherwise replies would be sent twice). Release notes must say so.
- Building our own Android app or modifying SMS Gate.

## Anti-goals (would be a failure even if it works)

- Losing an incoming message silently. Every webhook delivery is either
  filed, recorded as a failure visible on the SMS inbox / webhook monitor, or
  rejected with a non-2xx so the phone retries.
- Filing the same message twice when SMS Gate retries a webhook.
- Accepting unsigned or forged webhook calls.
- SMS text, phone numbers or MMS pictures readable in the SMS Gate database,
  MyPortal's SMS log, the webhook monitor or the logs.
- Installing Docker on bare-metal hosts just for SMS Gate.
- A second design system: the new page and controls follow the Design
  Guidelines and gold-standard pages.
- Breaking existing automations that read `ticket.sms_enabled`,
  `ticket.sms.recipient` or `ticket.sms_numbers`.

## Constraints

- Project rules in `.github/agents.md` apply: async FastAPI, file-driven SQL
  migrations created with `/new-migration` (idempotent, phase header), change
  log entry with `/changelog-entry`, CSRF on state-changing form posts,
  parameterised SQL only, `.env.example` updated for every new variable,
  Swagger-documented API endpoints, UTC in the database and `data-utc`
  rendering, regression tests.
- Feature-pack conventions: SMS Gate code lives in the existing
  `app/features/sms_gateway` and `app/features/receive_sms` packs where it
  fits; bump their `PACK.version`.
- SMS Gate server facts (from the server repo's `configs/config.example.yml`
  and compose file, 2026-12-08):
  - One Go program, `sms-gateway`; run it twice: the API server and
    `sms-gateway worker` (cleanup/hashing tasks).
  - Needs MySQL 8.0.13+ or MariaDB 10.2.7+; applies its own migrations.
  - Configured by YAML (`CONFIG_PATH`) and/or `SECTION__KEY` environment
    variables. Relevant: `GATEWAY__MODE=private`, `GATEWAY__PRIVATE_TOKEN`,
    `HTTP__LISTEN`, `HTTP__PROXIES`, `HTTP__API__HOST`, `HTTP__API__PATH`,
    `JWT__SECRET`, `DATABASE__*`, `CACHE__URL`/`PUBSUB__URL` (memory or redis).
  - Private mode reaches the phone through SSE, or push relayed via
    `GATEWAY__UPSTREAM_URL` (default `https://api.sms-gate.app/upstream/v1`).
    We use SSE only (section 1).
  - API: `/api/3rdparty/v1/…` (messages, webhooks, inbox, settings, devices),
    Basic auth or JWT with scopes (`messages:send`, `inbox:read`,
    `webhooks:write`, …).
  - Official image: `ghcr.io/android-sms-gateway/server` (also
    `capcom6/sms-gateway`).
- Webhooks are sent **by the phone**, so the phone must reach MyPortal's
  public address (true today for Tasker). The phone also needs to reach
  `<portal>/sms-gate`.
- docs.sms-gate.app was not reachable while writing this; webhook signing,
  the `mms:downloaded` payload, the inbox attachment API and how the web
  dashboard is served must be confirmed against the docs or source before
  building (see "Left to the builder").

## Approaches considered

**A. Follow the Gitea provisioning pattern — chosen.** A new
`scripts/provision_sms_gate.sh` installs the pinned server release as
systemd services on localhost with its own database in the existing MariaDB,
and nginx serves it at `/sms-gate`; `myportal-docker.sh` adds `sms-gate` and
`sms-gate-worker` compose services; `upgrade.sh` moves both to the pinned
version. Two install paths, but the same two MyPortal already maintains for
Gitea, so operators get one familiar model.

**B. Docker everywhere.** One install path, image-tag upgrades, but installs
Docker on bare-metal hosts that deliberately avoid it. Rejected.

**C. Phone-only local-server mode.** MyPortal talks straight to the phone on
the LAN. No dashboard, breaks when the phone moves networks or changes IP.
Rejected.

The owner picked **A**.

## Design

### 1. Provisioning (bare metal)

`scripts/provision_sms_gate.sh ENV_FILE`, modelled on `provision_gitea.sh`
(idempotent, env file parsed as data, root-only secrets):

- Skip when `SMS_GATE_PROVISION=false` or `SMS_GATE_URL` names another
  server.
- Install the pinned version (`MYPORTAL_SMS_GATE_VERSION`) of the server
  binary to `/usr/local/bin/sms-gateway`, verified against a pinned
  checksum. Service account `smsgate`, config in `/etc/sms-gate/config.yml`
  (mode 0640), data/state under `/var/lib/sms-gate`.
- Database *(designer's call)*: when MyPortal's MySQL/MariaDB is local,
  create database `sms_gate` and user `sms_gate` with a generated password
  there. When it is remote, use the same server if MyPortal's database
  account can create the database and user; otherwise require
  `SMS_GATE_DATABASE_HOST/PORT/NAME/USER/PASSWORD` to be supplied and skip
  with a clear message until they are. When MyPortal runs on SQLite, skip
  SMS Gate with a message explaining it needs MySQL/MariaDB; do not install
  MariaDB just for it.
- Development installs *(designer's call)*: `install_development.sh` sets
  `SMS_GATE_PROVISION=false` by default, so production keeps the single
  phone; a developer can opt in.
- Two units: `sms-gate.service` (API, listens `127.0.0.1:3100`) and
  `sms-gate-worker.service`. `HTTP__PROXIES=127.0.0.1`, private mode, a
  generated `GATEWAY__PRIVATE_TOKEN` and `JWT__SECRET`, Redis cache/pubsub
  when MyPortal's Redis is local, otherwise `memory://`.
- **Direct connection only** (owner's decision): the SMS Gate cloud relay
  (`api.sms-gate.app`) must not be used. Disable the upstream push relay in
  the server config and have the phone hold its own SSE connection to
  `<portal>/sms-gate`. The setup docs tell the owner to configure the app
  for this (no cloud push) and to exempt the SMS Gate app from Android
  battery optimisation so the connection survives. The builder confirms the
  exact server setting and app option that turn the relay off, and checks
  that nothing else in the server or app calls `api.sms-gate.app`.
- nginx: `location /sms-gate/` proxies to the API with SSE-friendly settings
  (`proxy_buffering off`, long read timeout) and serves the web dashboard.
- Write MyPortal settings: `SMS_GATE_URL=http://127.0.0.1:3100` (internal),
  `SMS_GATE_PUBLIC_URL=<portal>/sms-gate` (what the phone is given),
  `SMS_GATE_PRIVATE_TOKEN`. The installer prints the public URL and private
  token once so the owner can enter them in the phone app.
- Called from `install_environment.sh` and `upgrade.sh` the same way Gitea
  is; upgrade replaces the binary when the pinned version changes and
  restarts both units, keeping data and settings.

### 2. Provisioning (Docker)

`myportal-docker.sh` adds `sms-gate` and `sms-gate-worker` services using the
pinned `MYPORTAL_SMS_GATE_IMAGE`, a `sms-gate.env` secrets file, a database
in the existing `mariadb` service, and the reverse-proxy route `/sms-gate`.
`SMS_GATE_URL=http://sms-gate:3000`. Same opt-out and settings as bare metal.

### 3. Connecting the phone and MyPortal

- In private mode the phone app is given the server address and private
  token; registering the device creates an SMS Gate account whose
  username/password the app shows. The owner enters that username/password
  once in MyPortal (module settings, section 4). If the server offers an
  API for MyPortal to create the account itself, the builder may use it
  instead and skip this step.
- The SMS Gate module settings page shows connection health: server
  reachable, device registered, last seen, webhooks registered.

### 4. Module settings

Extend the existing `sms-gateway` module (rename its display name to
**SMS Gate**; slug unchanged):

- New settings: server URL (pre-filled from `SMS_GATE_URL`), username,
  password (secret, masked like other module secrets), webhook signing key
  (generated, secret).
- Keep the existing `gateway_url` + `authorization` settings working for
  installs that point Send SMS at another gateway ("Custom gateway" mode).
  When SMS Gate credentials are set, sending uses the SMS Gate API
  (`POST /api/3rdparty/v1/messages` with `textMessage` or `mmsMessage`).
- On save (and on startup when configured), MyPortal registers/updates its
  webhooks with SMS Gate idempotently, using fixed webhook ids, for:
  `sms:received`, `mms:downloaded`, `sms:sent`, `sms:delivered`,
  `sms:failed`. Target:
  `<PORTAL_URL>/api/integration-modules/sms-gate/webhook`.
  It also sets SMS Gate's webhook signing key to MyPortal's.
- `receive-sms` module stays as the switch for filing inbound messages into
  tickets. *(Designer's call)* The SMS Gate webhook route itself is gated on
  the SMS Gate module, not `receive-sms`: delivery-status events are always
  accepted, and inbound messages arriving while `receive-sms` is off are
  logged on the SMS page, acknowledged with 200 (so the phone does not retry
  forever) and not filed into tickets.

### 5. Inbound webhook

`POST /api/integration-modules/sms-gate/webhook` (feature pack
`receive_sms` or `sms_gateway`, builder's call):

- Authenticate by HMAC signature with the signing key (no API key, since the
  phone sends it); reject a bad signature or a timestamp more than 5 minutes
  off with 401. Exact header names and signed content per SMS Gate's docs.
- De-duplicate on the event id (and message id) through the message log
  (section 7); a repeat returns 200 without filing again.
- `sms:received` / `mms:downloaded` → build a normalised inbound message
  (sender number, sender name if any, text, received-at UTC, attachments) and
  hand it to the **same filing code** the Tasker endpoint uses. Refactor
  `app/features/receive_sms/routes.py` so `_file_inbound_sms` takes that
  normalised message instead of `ReceiveSMSPayload`; the Tasker route builds
  one from its payload. Behaviour for Tasker must not change (existing tests
  pass).
- MMS attachments: take inline data when present, otherwise fetch from the
  SMS Gate inbox API. Save through the existing ticket attachment storage
  and blocklist (`ticket_attachments`, `attachment_blocklist`), linked to the
  ticket and the reply the message created. An MMS with only pictures and
  no text still creates/updates the ticket (body: "Picture message").
- `sms:sent` / `sms:delivered` / `sms:failed` → update the outbound message's
  status in the log.
- Errors: a filing failure returns 5xx so the phone retries, and is logged
  with the event id; the message log row records the failure.

### 6. Replying from a ticket

- The technician reply box on `app/templates/admin/ticket_detail.html` gains a
  **Send as SMS** toggle, shown when the SMS Gate module is configured and the
  ticket has SMS contact numbers. On by default for public replies; hidden
  and forced off for internal notes.
- Default state follows section 8.
- When on, after the reply is saved MyPortal sends its plain text
  (`_sms_plain_text`) to every number in the ticket's SMS contact list.
  Image attachments on that reply go as MMS; non-image attachments are not
  sent by SMS and the technician is told so inline before sending.
- MMS size: SMS Gate/carrier limit (builder confirms; assume about 1 MiB
  total). Larger images are scaled down server-side; if still too big, the
  reply saves and the SMS part fails with a clear inline error.
- Send runs in the background; the reply shows a status pill
  (Sending / Sent / Delivered / Failed) fed by the message log, with the
  error text on Failed and a **Retry** action.
- Existing automations are untouched; owner disables any "SMS on reply"
  automation themselves.

### 7. Message log and SMS inbox page

New table `sms_messages` (migration via `/new-migration`):
id, direction (`inbound`/`outbound`), phone_number, phone_fingerprint,
contact display name, body (these encrypted — see section 9), has_media, status (`received`, `queued`,
`sent`, `delivered`, `failed`), error, gateway_message_id (unique when
set), gateway_event_id (unique when set, for de-duplication), ticket_id,
ticket_reply_id, sent_by_user_id, source (`sms_gate`, `tasker`,
`automation`, `ticket_reply`, `inbox`), created_at/updated_at UTC. Media for
messages not tied to a ticket goes in a small `sms_message_attachments`
table using the existing upload storage.

Every message is logged: SMS Gate inbound, Tasker inbound, ticket-reply
sends, inbox sends and automation **Send SMS** actions.

Page **SMS** (`/admin/sms`), linked in the sidebar near Tickets, for users
with ticket admin access:

- Table built with `data_table`/`table_toolbar`: search, filters for
  direction, status and date, columns for time (`data-utc`), direction, number
  and contact, message preview with picture icon, status pill, ticket link.
  Pagination, column picker.
- **+ New message** in the header actions opens a modal: number(s) (tag
  input), message, pictures, live character/segment count, preview. Footer
  Cancel / Send. An optional "Create ticket" checkbox is left out.
- Empty state explains what the page is for and how to connect a phone.
- Connection banner when SMS Gate is not configured or the device has not
  been seen recently.
- Company scoping: messages tied to a ticket are visible to whoever can see
  that ticket; unlinked messages require the same permission as the page.

### 8. Removing "Enable SMS for this ticket"

Owner's decision (option 1a): tickets where a technician switched SMS off
keep their opt-out.

- Remove the checkbox (and `smsEnabledPresent` handling) from Ticket
  details. Keep the SMS contact numbers field.
- Keep the `sms_enabled` column and its current values; **no migration flips
  existing tickets on**. `ticket.sms_enabled`, `ticket.sms` and
  `ticket.sms_numbers` keep their current meaning for templates and
  automations.
- `sms_enabled` becomes on when a technician sends an SMS reply from the
  ticket, saves a change to the SMS contact numbers in Ticket details, or an
  inbound SMS adds the first number (already the case today).
- The reply box's **Send as SMS** toggle defaults to on only when the ticket
  has numbers *and* `sms_enabled` is on; when the ticket has numbers but SMS
  is off, the toggle is shown and defaults to off.

### 9. Encryption at rest for SMS data

Owner's requirement: customers may text sensitive information, so SMS data
in the new SMS Gate database and in MyPortal's SMS log must not be readable
from the database. Owner's decision (option a): encrypt SMS Gate's storage
and MyPortal's SMS log; ticket replies and ticket attachments created from
SMS stay as they are today (stored like customer email).

**SMS Gate database**

- Use SMS Gate's end-to-end encryption for everything MyPortal sends: the
  message text and recipient numbers are encrypted by MyPortal with a
  passphrase before they reach the server, and only the phone decrypts them.
  The installer generates `SMS_GATE_E2E_PASSPHRASE` (secret) and prints it
  once with the server address and token for entry in the phone app.
- Inbound content must not be stored by the server: incoming messages reach
  MyPortal only through the phone's webhooks. Disable the phone's inbox
  upload to the server if the app allows it; otherwise ensure uploaded
  content is end-to-end encrypted too. Set the server's message retention
  and hashing tasks to the shortest practical interval (builder proposes,
  e.g. 24h) so even ciphertext and metadata do not accumulate.
- Disk encryption for the `sms_gate` database (*designer's call*, when
  MyPortal's MariaDB is local): enable MariaDB's `file_key_management`
  plugin with a root-only key file under `/etc/mysql/encryption/`, and after
  SMS Gate applies its migrations the provision script sets every table in
  `sms_gate` to `ENCRYPTED=YES` (re-applied on each upgrade for new tables),
  plus encrypted redo/temp files where supported. MyPortal's own tables are
  not switched to encrypted by this (that was option b, not chosen). If the
  database is remote or a MySQL server without a keyring, the installer
  warns and relies on end-to-end encryption and short retention.
- Consequence the owner accepted: the SMS Gate web dashboard shows encrypted
  text; messages are read on MyPortal's SMS page.

**MyPortal SMS log (`sms_messages`, `sms_message_attachments`)**

- Body, phone number, contact display name, error text and stored MMS files
  are encrypted with AES-256-GCM using a dedicated key ring
  (`SMS_ENCRYPTION_KEYS` as `key-id:base64` entries plus
  `SMS_ENCRYPTION_ACTIVE_KEY_ID`, modelled on `app/security/vault.py`, not the
  TOTP key domain), with the row id/purpose as associated data and the key id
  stored per row for rotation. The installer generates the key; `.env.example`
  documents it; startup refuses to enable SMS Gate without it.
- Phone lookups and threading use a keyed fingerprint (HMAC-SHA256 of the
  normalised number with a key derived from the SMS key ring) stored in
  `phone_fingerprint`; no plaintext number column.
- SMS page search runs on decrypted rows for the current page window and on
  number fingerprints, not SQL `LIKE` over ciphertext. Builder picks how to
  keep this fast enough (e.g. filters by date/direction/status first).
- Media belonging to a ticket is not duplicated in the log: the log row points
  at the ticket attachment.

**No plaintext side copies**

- The webhook monitor currently stores the full Send SMS request payload
  (message and numbers) in plain text (`_invoke_sms_gateway` →
  `create_manual_event`). For SMS Gate sends and the inbound webhook, store a
  redacted payload (message length, number count, gateway ids) instead.
- Logs (`log_info`/`log_error`) for SMS paths must not include message text
  or full phone numbers; use the fingerprint or last three digits.
- The legacy Tasker path keeps working but its log row is written encrypted
  like any other.

### 10. Documentation and configuration

- Wiki page: setting up SMS Gate (installer output, installing the app,
  entering the server address and token, entering the account in MyPortal,
  moving off Tasker, switching off "SMS on reply" automations).
- `.env.example`: `SMS_GATE_PROVISION`, `SMS_GATE_URL`,
  `SMS_GATE_PUBLIC_URL`, `SMS_GATE_PRIVATE_TOKEN`, `SMS_GATE_E2E_PASSPHRASE`,
  `SMS_ENCRYPTION_KEYS`, `SMS_ENCRYPTION_ACTIVE_KEY_ID`, `MYPORTAL_SMS_GATE_VERSION`,
  `MYPORTAL_SMS_GATE_IMAGE`.
- Onboarding wizard: SMS Gate feature entry alongside the others.
- Change log entry.


## Verified against SMS Gate source (2026-12-08)

Read from `android-sms-gateway/server` (v1.54.0), `capcom6/android-sms-gateway`
(app), `android-sms-gateway/client-py` and `android-sms-gateway/web-dashboard`
(v0.7.1):

- **Webhook signing:** headers `X-Signature` and `X-Timestamp` (Unix
  seconds). Signature = lowercase hex HMAC-SHA256, key = signing key as UTF-8,
  message = raw request body text + timestamp string. Signing key is set with
  the server settings API (`webhooks.signing_key`).
- **Envelope:** `{"id", "webhookId", "event", "deviceId", "payload"}`.
  `sms:received` payload: `messageId, sender, recipient, simNumber, message,
  receivedAt`. `mms:downloaded`: `messageId, sender, recipient, simNumber,
  subject, body, attachments[{partId, contentType, name, size, data(base64
  or null)}], receivedAt`. `sms:sent|delivered|failed`: `messageId,
  recipient, sentAt|deliveredAt|failedAt`, `reason` on failure.
- **Attachments over the inline limit:** server
  `GET /api/3rdparty/v1/inbox/{messageId}/attachments/{partId}` (scope
  `inbox:read`). The phone's inbox upload to the server is encrypted with the
  E2E passphrase when one is set.
- **E2E encryption:** passphrase scheme
  `$aes-256-cbc/pbkdf2-sha1$i=<iterations>$<b64 salt>$<b64 ciphertext>`;
  key = PBKDF2-HMAC-SHA1(passphrase, salt, iterations, 32 bytes), IV = salt
  (16 bytes), PKCS7 padding. Test vector: passphrase `passphrase`,
  `$aes-256-cbc/pbkdf2-sha1$i=75000$obSTW6ittQvTtdAxonQKIw==$g3QFAC9CtBcPxoKlouqsyQ==`
  → `hello`. Send with `isEncrypted: true`; the phone decrypts text, numbers,
  MMS subject, text, attachment names and data.
- **Do not** set `encryption.passphrase` through the server settings API: it
  would store the passphrase in the server database. The passphrase is typed
  into the phone only.
- **Relay:** the server pushes through the upstream relay only for devices
  that registered a push token. The phone's notification channel `SSE_ONLY`
  registers none. Belt and braces: `GATEWAY__UPSTREAM_URL` points at an
  unroutable local address, and MyPortal's health check warns if the device
  reports a push token.
- **Releases:** server and dashboard publish goreleaser archives
  (`server_Linux_x86_64.tar.gz`, `server_Linux_arm64.tar.gz`, plus checksums).
  No Docker needed on bare metal.
- **Web dashboard** is a separate Go binary (own port, `GATEWAY__URL`,
  `WEBHOOKS__URL`, `HTTP__ADDRESS`), with no sub-path setting; it registers its
  own `web-dashboard-*` webhooks while a browser stream is open. It shows
  encrypted text for E2E messages (accepted). Exposure (sub-path vs own port)
  is settled in the provisioning plan.
- **Accounts:** in private mode, the phone registers with the private token
  and the app shows the generated username/password; there is no third-party
  API to create users, so the owner enters them in MyPortal once.

## Left to the builder

- Confirm against SMS Gate docs/source: webhook signature headers and what is
  signed, `mms:downloaded` payload and attachment encoding, inbox attachment
  endpoint, MMS send payload and size limits, how the web dashboard is
  served (same binary at a path or a separate static app), and whether Linux
  release binaries are published. If no binaries are published, choose
  between building from the tagged source with a pinned Go toolchain or
  extracting the binary from the pinned image without Docker; document the
  choice.
- The server setting and app option that disable the cloud relay (SSE only).
- Confirm SMS Gate's end-to-end encryption scheme and passphrase format (so
  MyPortal can encrypt compatibly), whether it covers MMS attachments, and
  how to stop the phone uploading inbound messages to the server. Report
  back before building if outbound MMS pictures or inbound content would be
  stored unencrypted on the server.
- Internal port numbers, unit names, nginx snippet details.
- Which feature pack owns the webhook route.
- Image scaling library/approach for outbound MMS.
- Split into deliverable PRs (suggested order: message log + inbound
  webhook + send via API; provisioning; ticket reply box + removing the
  checkbox; SMS inbox page).
