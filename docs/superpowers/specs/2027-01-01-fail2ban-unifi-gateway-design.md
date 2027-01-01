# Fail2ban blocks on a UniFi Cloud Gateway

## Intent

An address any Fail2ban jail blocks on the MyPortal server, including Manual
blocks, should also lose access to everything else behind the UniFi Cloud
Gateway. Today Fail2ban only closes the server's own ports.

## Decided with the requester

- MyPortal pushes a list of addresses to the gateway; firewall rules the admin
  creates once block that list. MyPortal never creates or edits a firewall rule.
- Every address from every jail is sent, including customer addresses, which
  are flagged on the Fail2ban page rather than left out.
- Private addresses, trusted office addresses and an admin-controlled
  "never block" list are never sent.
- `.env` can keep addresses blocked on the gateway after Fail2ban releases
  them. Known client addresses, and any the admin lists, are still unblocked
  automatically.
- If Fail2ban's data is missing or out of date the gateway list stays as it is.
- Fail2ban keeps blocking on the server as it does now.
- The MyPortal server is behind the gateway, which runs UniFi Network 10+.

## Approaches

1. **MyPortal updates a UniFi network list through the gateway's API (chosen).**
   Changes arrive in about two minutes and one-hour bans end on time. Needs an
   API key that can change gateway settings.
2. **The gateway downloads a list from MyPortal** (UniFi Network 11 dynamic
   lists). No API key, but the shortest refresh is 24 hours.
3. **A Fail2ban action calls the gateway for each ban.** Immediate, but puts the
   key in root-owned Fail2ban files, must be added to every jail, and drifts
   whenever one call fails.

## Behaviour

- The root snapshot job reports every jail, not only `myportal-*`. Other jails
  therefore also appear on the Fail2ban page.
- Every minute a single-instance job compares the wanted addresses with the
  gateway lists and writes only when they differ.
- Official UniFi API: `X-API-Key`, lists `IPV4_ADDRESSES` / `IPV6_ADDRESSES`,
  items `IP_ADDRESS` or `SUBNET`, at least one item. An empty list is written as
  the documentation address `192.0.2.1` / `2001:db8::1`.
- Every setting lives in `.env` (`UNIFI_FIREWALL_*`, `FAIL2BAN_NEVER_BLOCK`),
  including the on/off switch and the auto-unblock list, because each of them
  can unblock an address and the web UI must not.
- `UNIFI_FIREWALL_KEEP_BLOCKED`: empty/`off` (default) removes an address when
  Fail2ban does; `all` keeps every address; or a comma-separated list of jails,
  so scanner-trap addresses can stay blocked while mistyped passwords do not.
  - `all` leaves out `myportal-manual`: an admin removing a manual block means
    it. Naming that jail explicitly does keep its addresses.
  - Released anyway: addresses a current device's tray agent reported in the last
    7 days, and addresses in `UNIFI_FIREWALL_AUTO_UNBLOCK`.
  - Kept addresses are stored in MyPortal. Dropping a jail from the setting
    releases its kept addresses at the next update.
- Once an hour MyPortal releases addresses its tray agents reported in the last
  7 days from every jail except `myportal-manual` (`FAIL2BAN_RELEASE_KNOWN`,
  default on, also without a gateway). The gateway follows at the next update.
  - MyPortal has no root access, so it writes a request to
    `var/state/fail2ban_release.json`; the root snapshot job carries it out. That
    job refuses links and large files, accepts only IP addresses, ignores a request older
    than 15 minutes, handles each request once and never touches
    `myportal-manual`. The worst a compromised portal could do is unban.
  - The reported address is the agent's own claim, so anyone able to enrol a
    device can have an address released. Jails still block it again.
- **Block locations**, a list in the page's left menu, shows each address as
  *Server and gateway*, *Server only* or *Gateway only*, with the reason, jail
  and the client devices that reported it, so an admin can see why an agent
  can't connect. It uses the gateway's real contents, saved at every update.
- A jail Fail2ban could not report: new addresses are added, none are removed.
- Ranges wider than /8 (IPv4) or /16 (IPv6), or overlapping a private,
  trusted or never-block range, are not sent, and the page says why.
- `UNIFI_FIREWALL_MAX_ENTRIES` (default 10000, UniFi documents no limit): manual
  and permanent blocks are kept first, then the newest current blocks, then
  kept addresses.
- Turning the feature off empties the gateway lists, retrying until it works, so
  nobody stays blocked by a list nothing maintains.
- *Test connection* only reads. *Update now* runs a sync at once. Every admin
  action is audited.

## Blocking from the page

Added at the requester's direction; it replaces the earlier rule that the page
only shows commands.

- Super admins can block an address, the WHOIS range it belongs to, or an ISP.
  **Nothing in the web UI or API can unblock**, so a stolen admin session can't
  let an attacker back in.
- A block is a row in `fail2ban_block_requests`. A job hands waiting rows to the
  root snapshot job in `var/state/fail2ban_block.json`. Root reading the
  database directly was rejected: it would need database credentials and a
  driver, and would not work with the SQLite fallback.
- The root job checks each range again, adds it to `myportal-manual` (ranges
  work there and bans survive a restart) and handles each request id once, so
  unblocking on the server sticks.
- The browser sends an address and a choice, never a range; the server takes
  the range from its own WHOIS record.
- **Auto Block ISP** groups saved WHOIS results by registered company. Blocking
  one queues every range seen from it and each new one as it appears. Ranges
  with an address a tray agent reported in the last 90 days are left out, so an
  office that closes for a few weeks isn't blocked.
- *Stop adding new ranges* leaves existing blocks in place.
- Refused: private, trusted, `FAIL2BAN_NEVER_BLOCK`, the admin's own address
  and ranges wider than /8 or /16.

## Non-goals

Blocking ranges of an ISP that have never connected (that needs routing data),
creating firewall rules or lists, several gateways, and alerts by ticket or
email.
