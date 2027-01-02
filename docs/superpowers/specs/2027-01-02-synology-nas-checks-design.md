# Synology NAS checks: design

An RMM check type, added to a device like a ping check, where that device reads a Synology NAS on its network over SNMP.

**Why:** hear about a full or failing NAS before the customer does, through the same tickets as other checks. Low disk space matters most.

## Approaches

| | Trade-off |
| --- | --- |
| **A check type with one condition per check (chosen)** | Two checks per NAS for space and health, but each raises its own ticket. |
| One check for everything | Quicker to set up, but a check raises one ticket, so a failed drive could go unnoticed behind an open low-space ticket. |
| More presets on the SNMP check | No agent change, but one OID can't give a percentage or find the volumes. |

## Behaviour

- **Low disk space:** every volume, or one by name, below a percentage (15% by default) or GB. Each volume has its own row on the asset page.
- **Hardware health:** fails on a degraded or crashed RAID, a drive whose health is warning or worse or that has crashed, or a system, power or fan fault. Repairs, scrubbing and expansion don't fail it.
- **Temperature:** the NAS or any drive is above a limit (60 °C by default).
- **DSM update available.** Not being able to look for updates doesn't fail it.
- Every check also fails when the NAS doesn't answer, or answers without Synology's details.
- A new check can copy the SNMP details saved in another check that the technician can edit. The address is copied with them, so a saved password only ever goes to the device it was saved for.
- Like SNMP checks, it needs a device or advanced rules, so a whole company's agents don't poll one NAS.

## My calls

- **SNMP v2c and v3 only.** Synology gives volume sizes as 64-bit counters, which v1 can't carry.
- **Only volumes count for space.** Synology lists storage pools beside volumes, and a fully allocated pool has no free space.
- **The agent walks, the portal decides.** The config lists subtrees under a new `snmp_walks` key, and the agent returns their values. Older agents ignore it, so these checks wait for an updated agent. Results carry the check's ID, so one check's wrong password can't be hidden by another's right one.
- No migration: settings are stored as JSON.

## Not included

Charts and days-until-full forecasts for NAS volumes.

## Source

Synology's SYSTEM, DISK and RAID MIBs, and LibreNMS's recording of an RS2212RP+. It hasn't been tried on a real NAS.

## Addition: NAS devices the network scanner found

Asked for during the build. Each Synology on **Network devices** gets an **Add Synology NAS check**
action, and the check form lists the NAS devices scanners have found. Either fills in the NAS's
address and, when it has the RMM agent, the device that found it, since that device can reach it.

- A Synology is recognised from its network card's vendor, host name, scanned operating system or
  device type. This uses what scans already record, so the tray app does not change.
- The list needs permission to see Network devices; the action needs permission to change checks.
- The check keeps the address, not a link to the discovered device, so a NAS needs a fixed or
  reserved address. Following a changed address is left out.
