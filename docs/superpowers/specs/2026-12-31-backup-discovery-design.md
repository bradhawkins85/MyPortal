# Backup job discovery and hourly checks: design

**Why:** Each backup job needs its own scheduled PowerShell script and job token on the server. Jobs nobody set up
aren't watched, and the Veeam script reports the last result without its date, so a job that stopped days ago still
shows Pass.

## Goals

* MyPortal checks every server's backups each hour through the RMM agent, with no script on the server.
* Backup jobs are found and added to Backup history automatically. Admins can disable any of them.
* The latest report for each server is on its asset page.
* Jobs that stop succeeding raise a ticket without anyone setting that up.

## Decisions

* **Devices:** every Windows server, and Windows PCs whose software inventory lists Veeam or ShadowProtect. Hourly, plus
  **Check now**.
* **Products:** Veeam Backup & Replication (PowerShell module, run in PowerShell 7 when version 13 needs it), Veeam
  Agent (its event log, event 190), ShadowProtect/SPX (Application log: 3 finished, 4 cancelled, 5 failed; older
  versions 1120 and 1121) and Windows Server Backup.
* **ShadowProtect jobs come from events**, so one appears after its first run. Its absence from the log isn't treated as
  the job being deleted.
* **A result counts for the day the backup finished** (UTC, as Backup history already does). Other days stay Unknown.
* **A failed check is not a failed backup.** The reason is shown on the server; the day's status is left alone.
* **Names** start with the server: `SERVER01: System Image`. An admin can rename a job; MyPortal keeps the new name.
* **Existing jobs:** taken over when exactly one unlinked job in the company clearly matches. That means it names both
  the server and the job, or has the job's exact name and only one device could mean it (a Veeam Backup & Replication
  job, or a company with one device to check). Otherwise a new job is created, and **Replace an existing job** merges it
  into the old one, keeping the old one's name, history and alerts.
* **Old scripts:** posts for a job the agent has reported on in the last day are accepted and ignored.
* **Disabled stays disabled.** A job that is off in the backup software is added disabled, and becomes active if it's
  turned on there before an admin changes it.
* **Deleted from the server:** stays listed as no longer there, and keeps its alerts, until an admin disables or deletes
  it. A job that is still on the server can't be deleted from MyPortal, because the next check would add it again.
* **Tickets:** new jobs get "no successful backup in 3 days". The days are counted from the last success, or from when
  the job was found. Super admins can change or clear the default, and turn discovery off, on Backup history.

## Approaches considered

1. **A built-in script sent hourly by MyPortal** (chosen), like printers and recovery keys. No agent release, and
   product quirks can be fixed by updating the portal.
2. Collect in the agent itself: every fix needs a signed agent release rolled out to every server.
3. Keep server-side scripts but install them automatically: still leaves a script and token on every server.

Hourly runs would fill the script history, so only the newest successful check and a day of failed ones are kept.

## Not included

Proxmox VE backups (already reported by the Proxmox VE check), Linux and macOS products, and cloud backup services.

## Unverified

The vendors' products aren't available to the build. The ShadowProtect event text in particular is not documented, so
when a job name can't be read from it the check reports one `ShadowProtect backup` job for the server and shows the
text it received.
