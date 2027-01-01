# Proxmox VE backups: implementation plan

**Goal:** list and check each Proxmox guest's backups hourly through the existing RMM agent.

**Spec:** [`docs/superpowers/specs/2027-01-01-proxmox-backups-design.md`](../specs/2027-01-01-proxmox-backups-design.md)

**Constraints:** no agent release, no migration, read-only on the host, only what Proxmox installs (Perl and its core modules).

## Review focus

- A task that fails before it names any guest must not leave yesterday's Pass looking current.
- A guest that migrates right after its backup keeps that result.
- A host that can't be read must not mark its guests as gone.
- Two clusters in one company may use the same VMID.
- Mixed table collations in MariaDB.

## Tasks

- [x] **1. Check script** `app/services/rmm_builtin/backups_proxmox.sh`, tested in `tests/test_rmm_backups_proxmox.py` with a stand-in `pvesh` and real log text. Produces the existing marker payload, product `proxmox`, plus jobs with `"moved": true`.
- [x] **2. Storing** in `app/services/rmm_backups.py`: product, script by platform, following a guest to another agent, moved runs, ignoring older runs. `list_devices` in `app/repositories/rmm_backups.py` adds Proxmox hosts. Tests in `tests/test_rmm_backups.py` and the MariaDB test.
- [x] **3. Wording and docs:** asset section, Automatic checks, wiki, README, change log.
