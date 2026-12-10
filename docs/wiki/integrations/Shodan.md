# Shodan

The Shodan module shows what the internet can see on each company's public
addresses (open ports, services, known CVEs, Shodan's tags) and helps decide
whether to block addresses that show up on the **Fail2ban** page.

Only public IP addresses are sent to Shodan. Private and reserved addresses
are never looked up.

## Setup

1. Copy your API key from [account.shodan.io](https://account.shodan.io) into
   `.env`, with your plan's monthly limits:

   ```ini
   SHODAN_API_KEY=your-key
   SHODAN_MONTHLY_QUERY_CREDITS=100   # lookups MyPortal may make each month
   SHODAN_MONTHLY_SCAN_CREDITS=0      # on-demand rescans; 0 turns them off
   SHODAN_MONITORED_IP_LIMIT=16       # most company addresses on the schedule
   SHODAN_RESERVE_PERCENT=10          # kept free for manual checks and new addresses
   SHODAN_FAIL2BAN_MONTHLY_LIMIT=0    # Fail2ban's share; 0 = share what's left
   SHODAN_CACHE_DAYS=7                # reuse a Fail2ban result for this long
   ```

2. Restart MyPortal, then turn on **Shodan** in **Admin → Modules**.
3. Review **Admin → Shodan**: choose which features may use credits and which
   addresses to scan.

## How credits are spent

MyPortal counts one credit for every host lookup it makes (Shodan's own plans
may not charge host lookups, but counting them keeps usage predictable) and
never goes past `SHODAN_MONTHLY_QUERY_CREDITS` in a calendar month (UTC).
Only lookups that return a result (including Shodan's *no record* answer) and
rescans Shodan accepts are counted; a request that fails with an error is not.
Credits are shared:

| Use | Allowance |
| --- | --- |
| Monthly schedule | What is left after the reserve and Fail2ban's share |
| New company addresses | Anything left, including the reserve |
| *Check now* on a company's page | Anything left, including the reserve |
| Fail2ban *Check reputation* | `SHODAN_FAIL2BAN_MONTHLY_LIMIT`, or anything left when it is 0 |
| *Ask Shodan to rescan* | `SHODAN_MONTHLY_SCAN_CREDITS` (Shodan scan credits) |

**Admin → Shodan** shows what each use has spent this month, what is left, and
the figures Shodan reports for your account.

### The monthly schedule

Every company address in scope is looked up at least once each calendar
month. The work is spread evenly and finishes three days before the month
ends, so the reserve is still there at the end of the month for manual checks
and newly detected addresses. Addresses never looked up before are checked
first. If the plan can't cover every address, the admin page says so and the
addresses checked longest ago go first next month.

At most `SHODAN_MONITORED_IP_LIMIT` addresses are kept on the schedule.
Addresses an admin includes get priority; the rest are marked *Over limit*.

### Company addresses table

**Admin → Shodan → Company addresses** lists every address with its company,
when a device at that company last reported it (*Last seen*), its place on the
schedule, when Shodan last checked it and the result. *Not reported* means no
device has reported the address, for example one an admin included by hand.

Sort by any column, search the table, or use the filter on each column
heading. The *Last seen* menu narrows the list to addresses reported in the
last 24 hours, 7, 30 or 90 days, not reported in the last 30 or 90 days
(including addresses never reported), never reported, or reported on a
specific date. The choice is remembered in your browser.

## Choosing what to scan

**Admin → Shodan → What uses credits** has a switch for each feature:

- **Company scanning**: the monthly schedule and *Check now*.
- **Fail2ban reputation checks**: *Check reputation* on the Fail2ban page.

Turn either off to save credits for the other. Saved results stay visible.

**Which company addresses to scan**:

- **Every detected address**: all public addresses that devices report through
  the tray agent, except excluded ones.
- **Only included addresses**: just the addresses and ranges you include, for
  example your customers' known office connections.

**Include and exclude** rules take an address or a range (up to /16 for IPv4,
/32 for IPv6), for every company or one company. Exclusions always win. An
exclusion for every company also stops Fail2ban reputation checks for that
range. Including a single address for a company adds it to that company even
if no device reports it.

## Internet exposure (company page)

**Security & Compliance → Internet exposure** (`/shodan`) lists the selected
company's public addresses, worst first, for anyone with Assets access:

- a risk label (*At risk*, *Review*, *Open ports*, *Nothing exposed*) and the
  reasons: high-severity CVEs, services that rarely belong on the internet
  (RDP, SMB, databases, Telnet, VNC…), malicious tags, expired certificates;
- each service with its port, product and version, and when it first appeared;
- the known CVEs with their CVSS score, linked to NVD.

Technicians with Assets write access can **Check now** (one credit) or **Ask
Shodan to rescan** (one scan credit, when enabled).

### Tickets for new services

When a lookup finds a service that wasn't there at the previous check, it is
marked *New* for 30 days. With **Raise tickets for new services** on, MyPortal
also raises a ticket for the company listing the new services (high priority
when one is a risky service). Set the default on **Admin → Shodan**; each
company's page can override it with *Always* or *Never*. The first lookup of
an address only records a baseline and never raises a ticket.

## Fail2ban reputation

On **Admin → Fail2ban**, the *Recent connections* table has a **Shodan** column
with saved results, and each row's actions include **Check reputation**. The
verdict is:

- **Block**: Shodan tags the address as malware, compromised, a botnet or C2
  server, or a known internet scanner.
- **Review**: a Tor exit, VPN or proxy, a cloud server, or a host running
  vulnerable or risky services.
- **No flags**: nothing suggests it is malicious.
- **No record**: Shodan has never seen services on it, which is common for home
  and mobile connections.

Results younger than `SHODAN_CACHE_DAYS` are reused for free; *Check again*
spends a credit on a fresh lookup.

## API

- `GET /api/shodan/exposure`: the selected company's addresses and results
  (cached data only; never spends credits).
- `GET /api/shodan/budget`: super admins; this month's credits and warnings.
- `POST /admin/fail2ban/reputation`: super admins; `{"ip": "…", "refresh": false}`.
