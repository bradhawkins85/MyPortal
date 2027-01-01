# Fail2ban Integration

MyPortal can feed login activity into Fail2ban so repeated authentication
failures are automatically blocked. The integration relies on structured log
messages emitted by the application whenever a login succeeds or fails.

## 1. Enable authentication logging

1. Open your `.env` file and set a path for the dedicated authentication log:
   ```bash
   FAIL2BAN_LOG_PATH=/var/log/myportal/auth.log
   ```
2. Restart the application. On startup, MyPortal will create the parent
   directory if it is writable and begin mirroring login events to the file
   alongside standard output.

Each failed login writes a line similar to:
```
2025-10-15T12:18:28.123+00:00 | ERROR | 6f1c0e2a-... | - | - | AUTH LOGIN FAIL | client_ip=203.0.113.10 email_hash=b4c9a289323b ip=203.0.113.10 reason=invalid_credentials request_id=6f1c0e2a-... route=/auth/login user_agent=Mozilla/5.0 ...
```
The email address is never written; `email_hash` is a short hash so repeated
attempts on one account can still be correlated. Successful logins are also recorded with `AUTH LOGIN SUCCESS` entries to assist
with forensic reviews without affecting Fail2ban rules.

## 2. Install the Fail2ban filter and jail

Copy the bundled configuration files into the Fail2ban directories on your
host (usually `/etc/fail2ban`). Adjust the `logpath` to match the value set in
`FAIL2BAN_LOG_PATH` if you choose a different location.

```bash
sudo cp deploy/fail2ban/myportal-auth.conf /etc/fail2ban/filter.d/
sudo cp deploy/fail2ban/myportal-auth.local /etc/fail2ban/jail.d/
sudo cp deploy/fail2ban/myportal-manual.conf /etc/fail2ban/filter.d/
sudo cp deploy/fail2ban/myportal-manual.local /etc/fail2ban/jail.d/
```

The `myportal-auth` filter matches the `AUTH LOGIN FAIL` lines written by the
application, while the jail applies a five-attempt limit over five minutes and
bans the offending IP for one hour by default. Tweak `maxretry`, `findtime`,
and `bantime` to suit your policy.

The `myportal-manual` jail is the **Manual blocks** list. Its filter never
matches anything, so it only ever holds what an admin blocks from the Fail2ban
page or on the server (see [Block from the page](#block-from-the-page)), and every block in it is permanent
(`bantime = -1`) until someone removes it. Keeping manual blocks in their own
jail means you always know which jail to unblock from. Fail2ban 0.11 or later
keeps permanent bans in its database, so they come back after Fail2ban or the
server restarts. Like the other MyPortal jails it blocks the web ports
(`port = http,https`); change `banaction` to `iptables-allports` in
`myportal-manual.local` if you want manual blocks to cover every port. That
also stops the server connecting to services in a blocked range, so don't use
it if you block large providers.

## 3. Restart Fail2ban and verify

Reload Fail2ban so it picks up the new configuration:

```bash
sudo systemctl restart fail2ban
sudo fail2ban-client status myportal-auth
sudo fail2ban-client status myportal-manual
```

Trigger a test failure (for example by attempting a login with an invalid
password) and confirm that the attempt appears in the jail log. Once the retry
threshold is exceeded, Fail2ban will block the IP address until the ban expires
or is manually removed.

## 4. Check it from MyPortal

Super administrators can open **Administration → Fail2ban** (`/admin/fail2ban`)
to see, without signing in to the server:

- **Health**: whether MyPortal is writing the log, whether the ban list is up
  to date, whether events show real visitor addresses (`TRUSTED_PROXIES`), and
  whether each MyPortal jail is loaded and reading the right file. Each problem
  says how to fix it.
- **Jails**: each MyPortal jail's rule in plain English, and how many addresses
  it is blocking now and has blocked since Fail2ban started.
  Other jails on the server, such as `sshd`, are listed too.
- **Blocked now**: every blocked address, when it was blocked, when it is
  unblocked and the last event MyPortal logged for it. **Customer** marks
  addresses your tray agents report, with the device names.
- **Block locations**: whether each address is blocked on the server, on your
  UniFi gateway or on both. Shown once
  [UniFi gateway blocking](../integrations/UniFi%20Gateway%20Blocking.md) is on.
- **Recent activity**: failed sign-ins, scanner traps and unknown pages from
  the last 24 hours, and the busiest addresses, each with its **Country** and
  **ISP** (see *WHOIS details* below) so you can filter by them. **Addresses** counts every
  address seen in that time. The page reads the whole 24 hours from the log
  and its rotated files; if that is more than 512 MB it says how far back it
  could read.
- **Recent connections**: every address in the last 24 hours of the log,
  listed once, with a sortable, filterable table. It includes ordinary page
  and agent requests (the `Request completed` lines and their `client_ip`),
  not just sign-ins and bot scans. The **Known** column says
  whether the address is one your tray agents report as their public (WAN)
  IP now (**Known**), one they reported before (**Historical**), or neither
  (**Unknown**). **Reported by** names the devices. MyPortal keeps every WAN
  IP a tray agent reports, so historical matches survive an address change.
  IPv6 addresses must match exactly. **Country**, **ISP** and **Network**
  (the upstream carrier and AS number) come from WHOIS and can be filtered
  and searched. Each row's **Actions** menu offers:
  - **View log lines**: everything that address did in the last 24 hours
    (up to the newest 200 entries): sign-ins, failures, bot scans and each
    request with its method, path and status.
  - **View WHOIS** / **Refresh WHOIS**: the saved WHOIS summary (ISP,
    network, AS number, country, address range, abuse contact) and the full
    WHOIS record; refresh asks the registry again.
  - **Block…**: blocks the address or the range it belongs to (see
    [Block from the page](#block-from-the-page)). **Busiest addresses**,
    which lists the 10 busiest blocked and 10 busiest unblocked addresses, and
    **Latest events** have the same button.

MyPortal runs without root access, so it can't talk to Fail2ban directly.
Instead, a small root job, `myportal-fail2ban-snapshot.timer`, asks Fail2ban
about every jail each minute and saves the answer to
`/var/lib/myportal-fail2ban/status.json` (owner root, group `myportal`,
mode 640), which the page reads. The installer and `scripts/upgrade.sh` set
the timer up. To set it up by hand on an existing server:

```bash
sudo install -m 0644 deploy/systemd/myportal-fail2ban-snapshot.service deploy/systemd/myportal-fail2ban-snapshot.timer /etc/systemd/system/
```

```bash
sudo systemctl daemon-reload
```

```bash
sudo systemctl enable --now myportal-fail2ban-snapshot.timer
```

Set `FAIL2BAN_STATUS_PATH` in `.env` if you move the snapshot, or leave it
empty to hide the ban list. Docker deployments have no systemd timer: set
`FAIL2BAN_STATUS_PATH=` (empty) there and the page shows MyPortal's own events.

### Block from the page

Super admins can block from the page, and the server does the blocking within
about a minute. Every block goes into the **Manual blocks** jail for good, and
to the UniFi gateway if that is set up.

- **An address or its range**: choose **Block…** for an address. MyPortal looks
  it up in WHOIS and offers **Just this address** or **The whole range it
  belongs to**, with the size, the owner and how many of your customers' addresses are
  in it.
- **An ISP**: open **Auto Block ISP** in the page's left menu for every ISP
  seen connecting to MyPortal, busiest first, and choose **Block ISP**. This
  blocks the WHOIS range of each address seen from it, and new ranges as new
  addresses appear. MyPortal doesn't know ranges that have never connected.

These can't be blocked from the page: private addresses, `TRUSTED_IPS`,
`TRUSTED_PROXIES`, `FAIL2BAN_NEVER_BLOCK`, the address you are connected from,
and ranges wider than /8 (IPv4) or /16 (IPv6). An ISP block also leaves out any
range with an address your tray agents reported in the last 90 days.

Before you block a large provider, check what depends on it. Webhooks from its
services, mail scanners that open links, and staff or customers using its
network or VPNs all lose access to MyPortal.

**Nothing in the web UI or API can unblock.** Unblock on the server:

```bash
sudo fail2ban-client set myportal-manual unbanip 203.0.113.0/24
```

MyPortal doesn't repeat a block you removed this way. For an ISP, choose **Stop
adding new ranges** first, then run the command shown under **Blocked ISPs**,
which lists every range.

How it works: each block is a row in the database. MyPortal writes the waiting
rows to `var/state/fail2ban_block.json`, and the root job above reads that
file, checks every range again, blocks it and reports back.

### Client addresses are unblocked every hour

A device with the tray agent is one of yours, so once an hour MyPortal asks for
any address those devices reported in the last 7 days to be unblocked, in every
jail except **Manual blocks**. The root job above does the unblocking: MyPortal
writes the addresses to `var/state/fail2ban_release.json`, and the job accepts
only IP addresses from it, handles each request once and ignores one older than
15 minutes. **Health** shows what was last unblocked.

- To keep a client's address blocked, choose **Block…**. Manual blocks
  are never unblocked automatically.
- The jails still watch the address and block it again if it breaks a rule.
- MyPortal trusts the public address an agent reports, so anyone who can enrol
  a device with your tray installer could have an address unblocked. Set
  `FAIL2BAN_RELEASE_KNOWN=false` to turn this off.

### WHOIS details

MyPortal asks `whois.iana.org` which regional registry (APNIC, ARIN, RIPE NCC,
LACNIC or AFRINIC) manages an address, then asks that registry, just like
`whois -h whois.apnic.net 115.186.230.40`. For example, an APNIC answer can
show the ISP *Origin Internet* on a range routed by *SUPERLOOP (AUSTRALIA) PTY
LTD (AS38195)* in Australia. The server needs outbound TCP port 43.

Registries block clients that query too often, so MyPortal:

- saves every answer for `FAIL2BAN_WHOIS_CACHE_DAYS` (default 30) and reuses
  it for any other address in the same network range without a new query;
- asks APNIC, RIPE NCC and AFRINIC with `-r`, which leaves out personal
  contact objects (what their daily limits count);
- sends each registry at most `FAIL2BAN_WHOIS_DAILY_LIMIT` queries (default
  500) in 24 hours, at least 3 seconds apart;
- pauses a registry for 24 hours if it answers with a refusal such as
  *access denied* or *query limit exceeded*.

A background job fills in addresses that have no WHOIS details yet: those in
the last 24 hours of the log and on the ban list, newest first, up to 30
queries every 15 minutes with a pause between each, using at most 80% of the
daily limit so **Refresh WHOIS** keeps working. Set `FAIL2BAN_WHOIS_ENABLED=false`
to turn WHOIS off.

## Blocking scanning bots

The same log file also feeds the honeypot jails, which block bots that probe
for pages and API endpoints MyPortal does not have. See
[Honeypot and Bot Blocking](Honeypot-and-Bot-Blocking) for setup, how to
unblock an address and how to allowlist one.

## Troubleshooting

- Ensure the service account running MyPortal can create and write to the log
  file path configured in `FAIL2BAN_LOG_PATH`. When the directory cannot be
  created the application logs a warning and continues writing to stdout.
- If the log file stays empty, check the service journal
  (`journalctl -u myportal`) for `LOG FILE DISABLED` or `IGNORED` warnings.
  `LOG_ROTATION`, `LOG_RETENTION` and `LOG_COMPRESSION` must hold valid
  values: compression takes a format such as `gz` or `zip`, not a time like
  `00:00`. MyPortal ignores an invalid value and keeps writing the log.
- `FAIL2BAN_LOG_PATH` may be the same file as `APP_LOG_PATH`; each event is
  written once. A separate file keeps the auth log small and quick to scan.
- Behind nginx, set `TRUSTED_PROXIES=127.0.0.1,::1`. Without it every line
  records the proxy's address, which the jails' `ignoreip` never bans.
- If Fail2ban is using the `systemd` backend, set `journalmatch` in the jail to
  match your service unit instead of relying on a file log.
- Keep the authentication log on a persistent volume so Fail2ban can parse
  entries across restarts or container redeployments.
