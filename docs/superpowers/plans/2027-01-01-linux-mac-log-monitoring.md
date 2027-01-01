# Linux and Mac Log Monitoring Implementation Plan

**Goal:** Linux and Mac devices send their log files, and rules and asset pages respect each device's system.

**Architecture:** The portal picks logs by the agent's `os` and sends names in the existing `logs` list; the agent's
`eventlog` package gains a file and journal reader behind the same `Syncer` interface as the Windows one. Entries use the
existing ingest, storage and rules.

**Spec:** [design](../specs/2027-01-01-linux-mac-log-monitoring-design.md). Executed inline at the user's request.

## Global Constraints

- Migration is `expand`, idempotent and runs on SQLite; existing rules get `platforms = 'windows'`.
- A missing file is never an error, in the portal or the agent log.
- Windows behaviour and older agents are unchanged.

## Review Focus

- Log rotated between reads: the end of the old file and the start of the new one are both sent.
- Agent state lost: new lines are stored, not discarded as duplicates.
- Sending fails: the same lines keep the same record IDs next time.
- Every box cleared under *Works on*: an error, not a silent Windows rule.
- Run now on a Linux rule in a mixed company: Windows entries stay.

### Task 1: Settings, migration and collection by platform

- [ ] `config.py`, `.env.example`: the two settings. `migrations/704_rmm_log_monitoring_platforms.sql`:
  `rmm_event_log_rules.platforms`, `rmm_event_log_settings.extra_files`.
- [ ] `rmm_event_logs`: `platform_of(agent)`, `default_logs(platform)`, `parse_log_files(value)`,
  `collection_for(company_id, asset_id, platform)`, ingest matching `*` patterns.
- [ ] Tests in `tests/test_rmm_log_files.py`.

### Task 2: Rules by platform

- [ ] `rmm_event_log_rules`: `PLATFORMS`, `covers(rule, platform)`, checks in `save_rule`, `apply`,
  `run_due_scheduled` and `drop_stored`; repository reads and writes `platforms`.

### Task 3: Pages

- [ ] Asset page sections, Event logs page (company files, device rows) and rule form (*Works on*).

### Task 4: Agent

- [ ] `rmm/internal/eventlog`: `Syncer`, `files.go`, `parse.go`, `journal_linux.go`; loop and full check-in use it.

### Task 5: Docs, change log, full tests, pull request, merge, Release
