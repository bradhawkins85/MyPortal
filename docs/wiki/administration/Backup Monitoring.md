# Backup Monitoring

**Logs & History → Backup History** (`/admin/backup-jobs`) shows super admins how every company's backups ran. The RMM agent
finds the backup jobs on each server and checks them every hour, so servers need no script.

## What is checked

Every connected Windows server and Proxmox VE host, and Windows PCs that have Veeam or ShadowProtect installed.

| Product | Jobs found | How a run is read |
| --- | --- | --- |
| Veeam Backup & Replication | Every job on the Veeam server | Veeam's own PowerShell module |
| Veeam Agent | Jobs that ran in the last 31 days | The **Veeam Agent** event log, event 190 |
| ShadowProtect and SPX | Jobs that ran in the last 31 days | The **Application** event log: 3, 4 and 5, or 1120 and 1121 |
| Windows Server Backup | The scheduled backup | Windows' own backup commands |
| Proxmox VE | Each virtual machine and container in a backup job | The host's backup task logs |

Veeam 13 needs PowerShell 7 on the Veeam server. An agent managed by a Veeam server is reported by that server.

The **Backups** section on the asset page shows the device's jobs, how each last ran, and any reason a
check didn't work. **Check now** checks one device without waiting for the hour.

## Proxmox VE

Each virtual machine and container has its own entry, such as `PVE01: SQL01`. In a cluster, install the
RMM agent on every node, because each node backs up its own guests. A guest that moves to another node keeps its
entry and history.

* A guest in more than one backup job shows whichever backup finished last.
* A backup that finishes with a warning in its log shows **Warn**.
* If a job stops early, for example because its storage is offline, every guest it didn't reach shows **Fail**.
* A backup started by hand counts when it goes to the same storage as one of the guest's backup jobs, so **Run
  now** clears a failure. A one-off copy to another storage doesn't count.
* Guests that aren't in any backup job are named in the **Backups** section of the host's asset page. They
  don't raise tickets.
* A deleted guest, or one taken out of its backup jobs, shows **No longer on this server**. Disable or delete
  its entry, or it raises a ticket.

If Veeam backs up your Proxmox guests, the Veeam server reports those jobs. Verify, prune and sync jobs on
Proxmox Backup Server aren't checked.

## How results are stored

* A result counts for the day the backup finished (UTC). Other days stay **Unknown**, so a weekly job is
  Unknown between runs.
* A check that fails never marks a backup as failed. The reason is on the asset page.
* While a job is running, its last finished result stays.

## New jobs

A job is added as `SERVER01: Job name`. You can rename it.

If one existing job in the company clearly means the same backup, the found job takes it over and keeps
its name, history and alerts. That's a job named after both the server and the backup job, or after the
backup job alone when no other device could mean it. If it wasn't recognised, choose **Replace an existing
job…** in the new job's **Actions** menu.

Once a job is checked by the agent, reports from its old script are accepted but ignored, so you can
remove the scheduled task. If the agent can't read the job for a day, the script's reports count again.

## Stop monitoring a job

Choose **Disable** in the job's **Actions** menu. It stays disabled, keeps its history and raises no
tickets. A job that is still on the server can't be deleted, because the next check would add it again.

A job that's off in the backup software when it's found is added disabled. It becomes active when it's
turned on there. If an active job is turned off there later, it stays active and shows **Turned off on the
server**, so you still get a ticket.

A Veeam, Windows Server Backup or Proxmox VE job that's removed shows **No longer on this server** until you disable
or delete it.

## Tickets

New jobs raise a ticket after 3 days without a successful backup. A warning isn't a success. The days
count from the last success, or from when the job was found or last enabled. Tickets are created just after midnight.

**Automatic checks** in the page's **Actions** menu changes the number of days for new jobs, or turns
hourly checks off. Edit a job to change its own alerts. A job that took over an existing one keeps the
alerts that one had, so check that they're set.

## Backups MyPortal can't find

Add a job by hand and have its script post to `/api/backup-status`, as shown when you edit the job.
