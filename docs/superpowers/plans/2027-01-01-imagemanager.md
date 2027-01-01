# ImageManager checks: implementation plan

**Goal:** show ImageManager's verification and replication in Backup history through the existing hourly backup check.

**Spec:** [`docs/superpowers/specs/2027-01-01-imagemanager-design.md`](../specs/2027-01-01-imagemanager-design.md)

**Constraints:** no agent release, no migration, read-only on the server, Windows PowerShell 5.1, and a reader short enough
to pass to 32-bit PowerShell on its command line (32,767 characters once encoded).

## Review focus

- A server that stopped sending images weeks ago must show, not be dropped as old.
- An old target's queue of thousands of files must not raise a failure.
- A stopped ImageManager service must not keep reporting Pass.
- A folder and its local copy can hold the same image sets.
- `CreateTime` is UTC while the other times are local.

## Tasks

- [x] **1. Reader** in `app/services/rmm_builtin/backups.ps1`, product `imagemanager`. Tested in
  `tests/test_rmm_backups_imagemanager.py` by running the script's own queries on a stand-in SQLite database.
- [x] **2. Portal:** the name in `rmm_backups.PRODUCTS`, and PCs with ImageManager in `rmm_backups.list_devices`. Tests in
  `tests/test_rmm_backups.py`.
- [x] **3. Wording and docs:** asset section, Automatic checks, wiki, change log.
