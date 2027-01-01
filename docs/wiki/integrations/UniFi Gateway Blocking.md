# UniFi gateway blocking

Fail2ban protects only the MyPortal server. This integration copies every
address Fail2ban blocks, from every jail and including Manual blocks, to lists
on your UniFi Cloud Gateway, so the address is blocked from your whole network.

MyPortal only changes the contents of two lists. You create the lists and the
firewall rules that use them; MyPortal never creates or changes a rule.

## What you need

- A UniFi gateway running **UniFi Network 10 or newer** with zone-based
  firewall rules, in front of the MyPortal server.
- MyPortal able to reach the gateway's HTTPS address on the local network.
- Fail2ban working, with **Administration > Fail2ban > Health** showing no
  problems. See [Fail2ban Integration](../getting-started/Fail2ban%20Setup.md).

Menu names below can differ slightly between UniFi versions.

## 1. Prepare the gateway

1. Create a separate local UniFi admin for MyPortal that can manage **Network**
   only, not your own account. Sign in as that admin and create an API key
   under **Integrations**. The key can do anything its account can, so keep the
   account as limited as your UniFi version allows.
2. Under **Settings > Networks > Network Lists**, create two lists. UniFi won't
   save an empty list, so give each one the example address shown; nobody can
   connect from it.

   | Name | Type | First entry |
   | --- | --- | --- |
   | `MyPortal blocked IPv4` | IPv4 | `192.0.2.1` |
   | `MyPortal blocked IPv6` | IPv6 | `2001:db8::1` |

   Use these lists for nothing else: MyPortal replaces their contents.
3. Under **Settings > Policy Engine > Zones**, create a rule that blocks source
   zone **External** with the source IP list `MyPortal blocked IPv4`, any port.
   Make one for each destination zone you want to protect: **Gateway**, and the
   zone your servers are in, such as **Internal** or **DMZ**. Repeat for the
   IPv6 list if you use IPv6.
4. In each rule set the connection state to **New** and **Invalid** only. With
   all states, a blocked range also stops replies to connections *you* open, so
   blocking a large provider could break its services for your whole network.
5. Move these rules **above** the rules that allow your port forwards.
   Otherwise the gateway lets the traffic in before it reaches the block.

## 2. Connect MyPortal

Add to MyPortal's `.env` file:

```bash
UNIFI_FIREWALL_URL=https://192.168.1.1
UNIFI_FIREWALL_API_KEY=your-key
```

Everything that can unblock an address is in this file, not in the web UI.
Changes apply within about a minute, without a restart.

| Setting | Default | What it does |
| --- | --- | --- |
| `UNIFI_FIREWALL_ENABLED` | `false` | Turns blocking on. `false` empties both lists |
| `UNIFI_FIREWALL_SITE` | | Site name, only needed when there are several |
| `UNIFI_FIREWALL_VERIFY_SSL` | `false` | Check the gateway's certificate. Gateways ship a self-signed one |
| `UNIFI_FIREWALL_IPV4_LIST` | `MyPortal blocked IPv4` | Name of the IPv4 list |
| `UNIFI_FIREWALL_IPV6_LIST` | `MyPortal blocked IPv6` | Name of the IPv6 list |
| `UNIFI_FIREWALL_MAX_ENTRIES` | `10000` | Most addresses in each list |
| `UNIFI_FIREWALL_KEEP_BLOCKED` | `off` | Keep addresses blocked after Fail2ban releases them (below) |
| `UNIFI_FIREWALL_AUTO_UNBLOCK` | | Addresses and ranges that are unblocked when Fail2ban releases them anyway |
| `FAIL2BAN_NEVER_BLOCK` | | Addresses and ranges never sent to the gateway |

Ubiquiti doesn't publish a size limit for these lists. If the gateway refuses a
long list, lower `UNIFI_FIREWALL_MAX_ENTRIES`. Manual blocks and the newest
blocks are kept first.

## 3. Turn it on

1. Put your own public addresses in `FAIL2BAN_NEVER_BLOCK`, separated by
   commas. Addresses in `TRUSTED_IPS` and `TRUSTED_PROXIES` and private
   addresses are never sent, so you don't need to add those.
2. Open **Administration > Fail2ban > UniFi gateway** and choose **Test
   connection**.
3. Set `UNIFI_FIREWALL_ENABLED=true` in `.env`.
4. Check a block works: from a connection you can spare, such as a phone off
   Wi-Fi, choose **Block…** for its address on the Fail2ban page and try to open any
   service behind the gateway. Then unblock it on the server.

An address is blocked on the gateway within about two minutes of Fail2ban
blocking it.

## Customers can lose access to everything

A few mistyped passwords at a customer's office now block that office from
everything behind your gateway, not just MyPortal. MyPortal unblocks addresses
your tray agents reported in the last 7 days every hour, and marks them
**Customer** on the Fail2ban page. Add a customer that can't wait to
`FAIL2BAN_NEVER_BLOCK`.

## Keep addresses blocked on the gateway

By default an address comes off the gateway when Fail2ban releases it. Set
`UNIFI_FIREWALL_KEEP_BLOCKED` to keep it there:

- `myportal-honeypot,myportal-probe` keeps addresses from those jails, for
  example bots that hit a scanner trap, while mistyped passwords still expire.
- `all` keeps addresses from every jail except Manual blocks, because removing
  a manual block is a deliberate choice. Name `myportal-manual` to keep those.

Kept addresses are still unblocked when Fail2ban releases them if:

- a tray agent reported the address in the last 7 days, or
- it matches `UNIFI_FIREWALL_AUTO_UNBLOCK`.

Removing a jail from the setting unblocks the addresses it kept.

## When an agent can't connect

Open **Block locations** and search for the site's public IP address:

- **Server and gateway**: Fail2ban is blocking it and the gateway follows.
  Unblock it on the server with `sudo fail2ban-client unban <address>`.
- **Server only**: not on the gateway. The **Why** column says why.
- **Gateway only**: Fail2ban has released it but the gateway kept it. Add it to
  `UNIFI_FIREWALL_AUTO_UNBLOCK`, and it comes off within about a minute.

An agent at a blocked address can't tell MyPortal its address. If a customer's
internet address changes to one the gateway already keeps blocked, MyPortal
can't recognise it, so unblock it this way.

## If something goes wrong

- If Fail2ban stops, or its ban list is out of date, the gateway keeps its last
  list. Nobody is unblocked by accident.
- If the gateway can't be reached, MyPortal tries again every minute and
  **Health** shows the problem.
- `UNIFI_FIREWALL_ENABLED=false` empties both lists, so nobody stays blocked. Fail2ban keeps
  blocking on the server. If MyPortal itself is switched off, the lists stay as
  they were; remove or pause the rules on the gateway.
