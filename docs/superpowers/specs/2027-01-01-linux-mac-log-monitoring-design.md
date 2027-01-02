# Linux and Mac log monitoring: design

Extends [RMM Event Logs](../../wiki/administration/RMM%20Event%20Logs.md) to Linux and macOS devices.

**Why:** Linux and Mac assets show Windows event logs and automations that can never apply to them, and nothing
watches their own logs. They should be able to raise tickets and run scripts from a log line like Windows devices do.

## Decided with the user

- The list of log files lives in the environment file; agents skip files a device does not have, without an error.
- Known useful and safe Linux and Mac logs are collected by default.
- Rules work on these logs as they do on Windows event logs.
- Every rule that exists today becomes *Works on: Windows* only.
- Design approved with the Linux system journal included.

## Goals

- An asset page shows only logs and rules for its own operating system: **Event logs** on Windows, **Logs** and
  **Log automations** elsewhere, without Event IDs.
- Each rule says which systems it works on (Windows, Linux, macOS; at least one). A rule for one device follows that
  device. *Run now* and scheduled scripts respect it.
- `EVENT_LOG_DEFAULT_LOGS_LINUX` and `EVENT_LOG_DEFAULT_LOGS_MACOS` list absolute paths, with `*` allowed in the file
  name. Empty uses the built-in list; `none` collects nothing by default. Companies and devices can add files.
- The agent sends new lines only, survives restarts, rotation (renamed or truncated) and offline periods.

Linux defaults: `journal`, syslog, messages, auth.log, secure, cron, apt history, dnf.rpm.log, yum.log, zypper history,
pacman.log, unattended-upgrades, fail2ban. Mac defaults: system, install, wifi, appfirewall, fsck_apfs, fsck_hfs.
`kern.log` and `ufw.log` are left out because syslog already has their lines.

`journal` is the systemd journal. The agent reads it only when neither `/var/log/syslog` nor `/var/log/messages` is
being written, so no line is stored twice.

## Non-goals

The macOS unified log (too noisy; since 2027-01-02 selected serious events are collected, at the user's request), binary or compressed logs, and changing what the AI troubleshooter reads.

## Approaches

1. **Reuse the event log pipeline (chosen).** A line becomes an entry with the file as its log, the program as its
   source and no event ID. Filters, rules, storage savings and retention work unchanged.
2. A separate log line table, pages and rules: cleaner names, but two of everything to keep in step.
3. RMM scripts that grep logs on a schedule: no agent release, but no history, filters or rules.

## Builder's calls

- Extra files are a separate setting from extra Windows logs (`rmm_event_log_settings.extra_files`).
- The agent works out level from the line (`[error]`, `WARNING`, `level=info`, then plain words); the journal has its own.
- Record IDs are a per-log counter that starts from the clock, so a reinstalled agent never reuses one.
- `/proc`, `/sys` and `/dev` are refused, by the portal and by the agent after following links.
