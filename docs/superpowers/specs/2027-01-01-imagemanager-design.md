# ImageManager verification and replication checks: design

**Why:** MyPortal reads ShadowProtect and SPX backup jobs, but not what StorageCraft ImageManager does with the images
afterwards. A backup can show Pass while its images fail verification, or its offsite copy has been stuck for weeks.

## Goals

* The hourly backup check finds ImageManager's folders and replication jobs and adds them to Backup history.
* A failed verification, stalled replication or a folder that no longer receives images raises a ticket.
* Leftovers from old folders and old replication targets never appear.

**Not included:** consolidation, retention, HeadStart Restore, a broken image chain that ImageManager hasn't reported as
a failed verification, and changing anything in ImageManager.

**Would make it a failure:** false alarms from old data, or a stopped server that is quietly left out.

## What appears

| Entry | Pass | Warn | Fail |
| --- | --- | --- | --- |
| `BDR01: Verify SQL01`, one per folder | Every image is verified | An image has waited over 24 hours to be verified, or no new image has arrived for 8 days | An image failed verification |
| `BDR01: Replicate SQL01 to 203.0.113.10`, one per replication job | No image has waited over 24 hours | | An image has waited over 24 hours and nothing was sent in the last 24 hours |

* These are states, not runs, so a result counts for the time of the check. The message says what is wrong and names up
  to three images.
* Replication that is behind but sent something in the last 24 hours shows as running, and its last result stays. If it
  doesn't catch up, the usual ticket for 3 days without a success is raised.
* 8 days lets a weekly backup pass.
* The machine's name comes from its images. A folder holding several machines, or sharing one with another current
  folder, uses the folder's name.
* Disable, rename, tickets, the asset page and **No longer on this server** work as for other products.
* If ImageManager can't be read, the asset page says why and no entry is marked failed.
* If its service is stopped, its database no longer changes and would look healthy. The entries aren't updated, the asset
  page says the service is stopped, and the usual ticket follows.
* Waiting is counted from when the image was created, because `SyncTime` may be refreshed by the nightly run.

## Reading ImageManager

Checked against version 7.9.0.23. The layout isn't documented by the vendor.

* `ImageManager.mdb` in the program folder is an Access database without a password. Windows includes the driver for
  32-bit programs only, so the reader runs in 32-bit PowerShell, opened read-only.
* `WatchPaths` and `TargetPaths` map an index to a path. Folder 43 uses `w43Files` and `w43Sets`; target 41 uses
  `ftp41Queue` and `ftp41Sent`. The prefix is the kind of target: `lan`, `loc`, `ftp` and others. `hsr` is skipped.
* `VerifyStatus` is 1 for verified, -1 for failed (with the time in `VerifyFailed`) and 0 for not checked yet. The
  meaning of 2 isn't known. Anything except 1 and -1 counts as not verified yet.
* `CreateTime` is UTC. `LastVerified`, `VerifyFailed`, `SyncTime`, `StartSend` and `Sent` are the server's local time.
* A queue or sent row's `SetGuid` is the same as in the folder's `w43Sets`, which links a replication job to its folder.

## Ignoring leftovers

Nothing is ever removed from these tables, and old targets keep thousands of queued files.

* **A folder is current** when an image in it was added or verified in the last 35 days. ImageManager verifies every image
  again at least every 30 days, so this includes a folder whose server stopped sending images.
* **A replication job is current** when it belongs to a current folder and the newest image it queued or sent is no more
  than 35 days older than that folder's newest verified image. A stalled job still has new images queued, so it stays.
  35 days allows for jobs that only send monthly images.

A replaced target therefore stays listed for up to 35 days, and can be disabled sooner.

## Changes

* `backups.ps1`: an `imagemanager` product, read when its service is installed.
* `rmm_backups.py`: the product's name. The entries use the existing storage, so there is no migration.
* `rmm_backups.list_devices`: also Windows PCs whose software inventory lists ImageManager.
* Backup Monitoring page in the wiki, a change log entry, and tests that run the reader against a stand-in database.

It is a portal change only, so no new agent or tray release is needed.

## Approaches considered

1. **Read ImageManager's database** (chosen): the only source found that records success as well as failure for every image.
2. Windows events: these report failures, but no success event was found, so a stopped job would look healthy.
3. Read the log files: they record both, but the text varies between versions and targets, and a stalled job writes nothing.

## Unverified

Only FTP and network targets have been seen with real data. The queue of a removed job is taken to stop growing, which
matches the sizes and dates seen. No failed verification has been seen in a current folder.
