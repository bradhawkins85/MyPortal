# Proxmox Backup Server: implementation plan

**Goal:** list PBS jobs and received backups hourly, linked to the PVE entries.

**Spec:** [`docs/superpowers/specs/2027-01-01-proxmox-backup-server-design.md`](../specs/2027-01-01-proxmox-backup-server-design.md)

**Constraints:** no agent release, read-only on the host, same script and payload as Proxmox VE.

## Review focus

- Two customers' VMs with the same VMID, backed up in the same second to one PBS.
- PBS is checked before the PVE host has reported a new backup.
- An older PBS that doesn't know `--sync-direction`.
- A datastore that's offline must not show its job as gone.
- A device that is both PVE and PBS, where one half can't be read.

## Tasks

- [x] **1. Check script:** PBS jobs and received backups, and the snapshot of each PVE run, in `app/services/rmm_builtin/backups_proxmox.sh`. Tests in `tests/test_rmm_backups_proxmox.py`.
- [x] **2. Storing:** migration 698 (`stored_on`, `backup_job_snapshots` and `backup_server_links`), `app/services/rmm_backup_servers.py` for linking and schedules, device selection. Tests in `tests/test_rmm_backup_servers.py` and on MariaDB.
- [x] **3. Pages, API and docs.**
