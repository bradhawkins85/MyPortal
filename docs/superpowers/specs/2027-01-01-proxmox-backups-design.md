# Proxmox VE backups: design

Extends [backup discovery](2026-12-31-backup-discovery-design.md) to Proxmox VE hosts.

**Why:** show in one place whether every customer's virtual machines are backed up, including when backups quietly stop.

## Decided with the user

One entry in Backup history for each virtual machine or container, not one per Proxmox backup job.

## Approaches

| | Trade-off |
| --- | --- |
| **Read the host's task logs (chosen)** | One log holds each VM's own result, and failures from before a VM's backup started. |
| Read `/var/log/vzdump/<type>-<vmid>.log` | Simplest, but it keeps an old success when a backup fails early, such as at the backup limit or with the storage offline. |
| Extend the agent's `proxmox` inventory | Needs a new agent release on every host. |

## Behaviour

- **Devices:** active Linux agents whose inventory has a `proxmox` section. In a cluster, every node needs the agent.
- **Entries:** every guest on the node that a scheduled job covers, as `PVE01: SQL01`. The VMID is added when two guests share a name. A guest only in disabled jobs is off.
- **Uncovered guests:** named as a warning in the asset's Backups section. Templates are left out. So are jobs that list a guest that no longer exists.
- **Result:** the guest's newest finished backup in the last 35 days, on the day it finished. `WARN` lines make it a warning.
- **A job that stops early** fails every guest it didn't reach. When the task can't be tied to one job, the host shows the reason instead.
- **Started by hand:** counts only when it goes to the storage of a job that covers the guest. That makes *Run now* clear a failure, while a one-off copy elsewhere doesn't hide one. Scheduled runs are recognised by `--quiet 1`.
- **Migration:** the entry follows the guest to its new node with its history, name and disabled state. The guest's identity is the cluster's root CA fingerprint and the VMID, which stays the same when a host creates a cluster. The old node still reports a backup it made before the guest moved. An older run never replaces a newer one.
- Checks, tickets, **Disable** and **Check now** work as for Windows.

## Not included

Proxmox Backup Server's own verify, prune and sync jobs.

## Source

Log formats come from Proxmox's `pve-manager`, `pve-guest-common` and `pve-common` repositories. They haven't been tried on a real host.
