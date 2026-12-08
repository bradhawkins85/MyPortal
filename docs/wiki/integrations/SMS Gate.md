# SMS Gate

## What it is

SMS Gate turns an Android phone into your portal's SMS and MMS line. MyPortal
installs a private SMS Gate server on the same host as the portal. The phone
connects **directly** to your portal's address; there is no cloud relay and
nothing is sent through the SMS Gate cloud service.

## What the installer sets up

Bare-metal installs (and every upgrade) set up:

- three services: `sms-gate` (the API), `sms-gate-worker` (background tasks)
  and `sms-gate-dashboard` (the optional web dashboard), listening on
  `127.0.0.1` ports 3100, 3101 and 3102
- an nginx route that publishes only the phone's own API at
  `/sms-gate/api/mobile/v1/`; everything else under `/sms-gate/` returns 404
- a separate `sms_gate` database, encrypted at rest with MariaDB file-key
  encryption
- end-to-end encrypted message text and a 24-hour retention limit: the server
  deletes messages after one day, since MyPortal keeps its own encrypted copy

Docker installs run the same three parts as three containers beside MyPortal.

To opt out, set `SMS_GATE_PROVISION=false` in the MyPortal environment file
(`/etc/myportal.env`, or `myportal.env` for Docker). Development installs
default to no SMS Gate. If your MyPortal database is on another server, set the
variables the installer names in its warning so it can create the `sms_gate`
account; otherwise it skips SMS Gate and tells you what to set.

## Before you start

The phone refuses webhook addresses that are not `https://`. Set `PORTAL_URL`
(and `PUBLIC_BASE_URL` where used) to the portal's public `https://` address
before you connect the phone. Until then the health check reports a problem.

## Connect the phone

1. Install the SMS Gate app for Android on the phone.
2. Read the settings to type in. They are in a root-only file:
   `sudo cat /etc/sms-gate/phone-setup` (Docker:
   `sudo cat /opt/myportal-docker/sms-gate-phone.txt`). The installer never
   prints them to its log.
3. In the app, choose the private server and enter the server address and the
   private token from that file.
4. Set the notification channel to **SSE only**.
5. Enter the encryption passphrase in the app's encryption settings. Never
   enter it in the web dashboard.
6. Exempt the app from battery optimisation so Android keeps it running.
7. The app shows a username and password for the phone. Keep them for the next
   section.

## Connect MyPortal

1. Run the setup wizard (`sudo myportal-docker setup` for Docker) and enter the
   username and password the app shows (`SMS_GATE_USERNAME` and
   `SMS_GATE_PASSWORD`).
2. Enable the **SMS Gate** and **Receive SMS** modules.
3. Check the connection with `GET /api/integration-modules/sms-gate/health`
   (super administrators; it is in the API docs). It reports whether the server
   is reachable, the phone has been seen recently and the webhooks are
   registered, and lists any problems in plain language.

## Web dashboard

The dashboard is reachable only from the host itself. From your own computer:

```bash
ssh -L 3102:127.0.0.1:3102 <host>
```

then open `http://127.0.0.1:3102/`. Message text shows as encrypted. Live
updates are not available because the dashboard is deliberately not published.

## Moving off Tasker

The Tasker endpoint keeps working. Switch the phone to SMS Gate, confirm
messages flow, then retire the Tasker profile.

## Switch off "send SMS on technician reply" automations

Turn off any automation that sends an SMS when a technician replies. Once
two-way messaging ships, MyPortal sends those replies itself, so the automation
would send every message twice.

## Backups

Back up the MariaDB encryption key file: `/etc/mysql/encryption/keyfile` on bare
metal, or `/opt/myportal-docker/mariadb-encryption/keyfile` for Docker. Without
it the encrypted `sms_gate` tables cannot be read. Keep it somewhere separate
from database backups.

The `sms_gate` database itself is deliberately not backed up. It holds only
short-lived, encrypted data; if it is lost, register the phone again.

## Upgrades

Each MyPortal upgrade moves SMS Gate to the pinned version (server 1.54.0,
dashboard 0.7.1) and keeps its data and settings. If a download fails, the
running version is left untouched and the next upgrade retries.

## Troubleshooting

- Bare metal logs: `journalctl -u sms-gate -u sms-gate-worker -u sms-gate-dashboard`
- Docker logs: `myportal-docker logs sms-gate`
- Run the health endpoint above and read its list of problems: unreachable
  server, no phone connected, phone not seen recently, missing webhooks, or a
  portal address that is not `https://`.
