# Proxmox Backup Server: design

Extends [Proxmox VE backups](2027-01-01-proxmox-backups-design.md) to Proxmox Backup Server (PBS).

**Why:** backups must also reach the offsite copy, stay readable and not fill the datastore, without listing a VM twice.

## Agreed with the user

- Report sync, garbage collection and verify jobs.
- Link each PBS backup to the VM's own entry instead of adding a second one.

## Approaches to linking

| | Trade-off |
| --- | --- |
| **Match the snapshot (chosen)** | The PVE log names the snapshot, such as `vm/100/2026-12-31T21:00:03Z`, and PBS has the same one. Exact, and it needs one backup after both hosts are checked. |
| Match by VMID | VMIDs repeat between customers that share a PBS. |
| Match by VM name | PBS only has names in editable notes. |

## Behaviour

- **Devices:** active Linux agents with the `proxmox-backup-server` package. A device can be both PVE and PBS.
- **Jobs:** each sync job (pull and push), verify job and datastore's garbage collection, with its last result. One without a schedule is off and named as a warning. `OK` is Pass, `WARNINGS: n` is Warn, anything else is Fail.
- **Tickets:** the number of days comes from the schedule: its longest gap plus the default, less one. Daily gives 3, weekly 9. It's set once, when the job is found.
- **Received backups** are PBS `backup` tasks from the last 8 days, so weekly ones are seen and synced copies aren't.
- **Linked:** the datastore, namespace, group and time are all equal. The VM's entry stays the only one, shows where it's stored, and keeps the result its PVE host reports. A link lasts until that entry is deleted.
- **Not linked:** a backup gets its own entry once it's 2 hours old, which gives the PVE host time to report it.
- **Unclear:** when several entries match, the one in the same company wins. Otherwise nothing is linked or added.
- **Linked later:** the older of the two entries stays, with both histories.
- **Shared PBS:** links work across companies. The VM's company sees "Proxmox Backup Server" without the server's name. An entry in the server's company is turned off instead of merged.

## Not included

Prune jobs, tape backups, and whether datastores are nearly full.

## Source

Proxmox's `proxmox-backup` repository at version 3.2, and the 4.2 documentation for `--sync-direction`. It hasn't been tried on a real server. Garbage collection status needs version 3.2 or later.
