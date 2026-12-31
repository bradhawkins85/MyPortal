# Backup Discovery Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Check every server's backups hourly through the RMM agent and add the jobs found to Backup history.

**Architecture:** `rmm_backups` queues `rmm_builtin/backups.ps1` as a `backup_scan` run, reads its marker line and writes
to the existing `backup_jobs` and `backup_job_events`. `backup_job_sources` links a job to the device and product it was
found on. The backups pack shows and manages it; the RMM pack adds the asset section.

**Tech Stack:** FastAPI, Jinja2, aiomysql/aiosqlite, PowerShell 5.1 and 7, pytest.

**Spec:** `docs/superpowers/specs/2026-12-31-backup-discovery-design.md`

## Global Constraints

- Check every hour; a run waits at most 30 minutes; at most 25 devices queued per tick.
- Default alert for new jobs: 3 days without a success. Settings row absent means on, 3 days.
- Script posts are ignored for 24 hours after an agent report.
- `run_source` is at most 16 characters. Every runtime SQL value is bound. Migration is idempotent with a phase header.
- Only `backup_scan` runs may report jobs. Each job is written only to the agent's own company.

## Review Focus

- The same job name on several servers: separate jobs, no wrong takeover (Task 2, `test_same_job_name_on_two_servers`).
- A backup still running: the last finished run is kept, nothing is marked failed (Tasks 1 and 2).
- A weekday-only job on Monday: no ticket until 3 full days since its last success (Task 3).
- Server clock ahead of UTC now: the run is recorded today, not in the future (Task 2).
- One product fails to answer: other products' jobs still update and none are marked gone (Task 2).

### Task 1: The check script

**Files:** Create `app/services/rmm_builtin/backups.ps1`, `tests/test_rmm_backups_script.py`.

**Produces:** a `##myportal-backups=` line of base64 gzip JSON:
`{version: 1, products: [{key, lists_all, problem}], jobs: [{product, id, name, type, enabled, running, problem,
run: {ended, result, detail}}], errors: []}`. `key` is `veeam`, `veeam_agent`, `shadowprotect` or `windows_backup`;
`result` is `success`, `warning`, `failed` or `unknown`; `ended` is UTC ISO 8601.

- [ ] Tests run the script in `pwsh` (skipped when absent) with stand-in cmdlets for each product: finished, running,
  failed, cancelled, unreadable name, module error. Without `pwsh`, a static test checks the marker and product keys.
- [ ] Implement, run, commit.

### Task 2: Storing a check

**Files:** Create `migrations/697_backup_discovery.sql`, `app/repositories/rmm_backups.py`, `app/services/rmm_backups.py`,
`tests/test_rmm_backups.py`. Modify `app/repositories/backup_jobs.py` (job rows carry their source).

**Produces:** `rmm_backups.capture(agent, run, stdout) -> str`, `ingest(agent, payload) -> dict[str, int]`,
`queue_scan(agent, *, user_id=None, expires_in=...) -> int | None`, `tick()`, `for_device(agent) -> dict | None`,
`replace_existing(job_id, existing_id) -> dict`, `get_settings()`, `save_settings(...)`, `can_delete(job) -> bool`.

- [ ] Tests: discovery, idempotent repeat, takeover rules, disabled handling, missing jobs, moved and reinstalled agents,
  pass protection, clock skew, limits, history pruning, due devices.
- [ ] Implement, run, commit.

### Task 3: Alerts and old scripts

**Files:** Modify `app/services/backup_jobs.py`. Test: `tests/test_rmm_backups.py`, `tests/test_backup_jobs.py`.

- [ ] Tests: 3 days counted from last success or discovery; script posts ignored within 24 hours and accepted after.
- [ ] Implement, run, commit.

### Task 4: Pages

**Files:** Modify `app/features/backups/{handlers,routes,__init__}.py`, `app/templates/admin/backup_jobs.html`,
`app/static/js/backup_jobs.js`, `app/schemas/backup_jobs.py`, `app/api/routes/backup_jobs.py`,
`app/features/rmm/__init__.py`, `app/features/assets/routes.py`, `app/templates/assets/detail.html`,
`app/templates/rmm/_macros.html`. Create `app/features/rmm/backup_routes.py`, `app/templates/rmm/_asset_backups.html`.

- [ ] Tests: routes and permissions, rendering, delete refused while the job is on the server, audit entries.
- [ ] Implement, check in a browser, commit.

### Task 5: Documentation

- [ ] `docs/wiki/administration/Backup Monitoring.md`, README entry, pack versions, change log entry. Run related suites.
