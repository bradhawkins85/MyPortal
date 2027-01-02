# RMM Event Logs

Windows devices with the [RMM agent](RMM%20Scripts.md) send their Windows event logs to MyPortal.
Every device sends the logs in `EVENT_LOG_DEFAULT_LOGS` (**Application** and **System** unless you
change it); technicians can add more logs for a whole company or for one device. Linux and macOS
devices send [log files](#linux-and-macos-logs) instead. Browse them from **Event logs** in the main menu
(`/rmm/event-logs`), filtered by device, log, level, event ID, source, message text and
date range (UTC days), or on an asset's page under **Event logs**. [Event log rules](#event-log-rules)
drop events you do not want to keep, or take actions in order when an event arrives: create a ticket, run scripts or schedule them.

Event logs are high volume, so they are stored in a **separate database**, not MyPortal's main
one, and are left out of backups unless you ask for them.

## Setting up the event log database

Add these to the environment file (`/etc/myportal.env` on bare metal, `myportal.env` on Docker)
and restart MyPortal:

| Variable | Default | Description |
|----------|---------|-------------|
| `EVENT_LOG_DB_HOST` | empty | MySQL or MariaDB host for event logs |
| `EVENT_LOG_DB_PORT` | `3306` | Port |
| `EVENT_LOG_DB_USER` | empty | User |
| `EVENT_LOG_DB_PASSWORD` | empty | Password |
| `EVENT_LOG_DB_NAME` | empty | Database name (letters, digits, `_` and `$`) |
| `EVENT_LOG_DB_BACKUP` | `false` | `true` also backs up the event log database (see [Backups](Backups.md)) |
| `EVENT_LOG_DEFAULT_LOGS` | `Application;System` | Logs every device sends, separated by `;` or `,`, for example `Application;System;Security`. Empty uses Application and System; invalid names are skipped and logged (at most 25) |
| `EVENT_LOG_DEFAULT_LOGS_LINUX` | see [below](#linux-and-macos-logs) | Log files every Linux device sends, separated by `;` or `,` (at most 25). Empty uses the built-in list; `none` sends nothing by default |
| `EVENT_LOG_DEFAULT_LOGS_MACOS` | see [below](#linux-and-macos-logs) | The same for macOS devices |
| `EVENT_LOG_RETENTION_DAYS` | `30` | Days of entries to keep; a daily job (03:30) deletes older ones. `0` keeps everything |
| `EVENT_LOG_MIN_LEVEL` | `warning` | Least severe level agents send: `critical`, `error`, `warning`, `information` or `verbose` (everything). Companies and devices can choose their own (see [Keeping storage small](#keeping-storage-small)) |
| `EVENT_LOG_REPEAT_WINDOW_MINUTES` | `60` | An event a device repeats within this many minutes of its first occurrence is stored once with a count. `0` stores every occurrence |

While `EVENT_LOG_DB_HOST`, `EVENT_LOG_DB_USER` or `EVENT_LOG_DB_NAME` is empty, event log
collection is **off**: agents are told not to send anything, and nothing is written to the main
database instead.

On startup MyPortal connects, creates the database if it is missing (when the user is allowed
to) and creates any missing tables. If it cannot connect, MyPortal still starts, the Event logs
page shows the error and MyPortal tries again every minute. The simplest set-up is a second
database on the same server, with its own user:

```sql
CREATE DATABASE myportal_eventlogs CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
CREATE USER 'myportal_events'@'%' IDENTIFIED BY 'a-strong-password';
GRANT CREATE, ALTER, INDEX, SELECT, INSERT, UPDATE, DELETE ON myportal_eventlogs.* TO 'myportal_events'@'%';
```

On Docker, run these in the bundled database with `myportal-docker` (or point
`EVENT_LOG_DB_HOST` at another server) and use `EVENT_LOG_DB_HOST=db`.

## Choosing logs

On the Event logs page, **Logs collected** lists extra logs, one per line:

- **Extra event logs for every Windows device** and **Extra log files for every Linux and macOS
  device** in the company you are working in.
- **Extra logs for this device**, beside each device with the RMM agent: event logs for a Windows
  device, log files for the others.

A Windows device collects the default logs (`EVENT_LOG_DEFAULT_LOGS`), then its company's extra logs,
then its own. Save a changed `EVENT_LOG_DEFAULT_LOGS` in `/etc/myportal.env` and the running
portal loads it within about 10 seconds, without a restart (see
[Changing settings without a restart](../getting-started/Configuration.md#changing-settings-without-a-restart));
agents pick it up within a minute after that. On Docker, apply it with `myportal-docker restart`.
Each new log starts from the last 24 hours. Use the
log's full name as shown in Event Viewer → the log's **Properties** → **Full Name**, for example
`Security`, `Windows PowerShell` or `Microsoft-Windows-PowerShell/Operational`. Changing the logs
needs write access to Scripts (`menu.rmm_scripts`).

## Linux and macOS logs

Linux devices need **RMM agent 0.12.39 or later** and macOS devices **0.12.40 or later**; older ones send
nothing, or on macOS only log files. The RMM agent has its own version, separate from the tray app's: publish it
under **Admin → Tray → Installer versions**, in the **RMM agent** list, and tray apps install it within about two
hours. Until then the Event logs page and the device's page say that its agent is too old. Devices send new lines from:

- **Linux** (`EVENT_LOG_DEFAULT_LOGS_LINUX`): the system journal, `syslog`, `messages`, `auth.log`,
  `secure`, `cron`, `apt/history.log`, `unattended-upgrades`, `dnf.rpm.log`, `yum.log`,
  `zypp/history`, `pacman.log` and `fail2ban.log`, all under `/var/log`.
- **macOS** (`EVENT_LOG_DEFAULT_LOGS_MACOS`): serious events from the unified log (see below), and
  `system.log`, `install.log`, `wifi.log`, `appfirewall.log`, `fsck_apfs.log` and `fsck_hfs.log`, all under
  `/var/log`.

A device skips the files it does not have, without an error, so one list suits every distribution.

`auth.log` and `secure` record sign-ins and `sudo` commands, including user names. Leave them out of
`EVENT_LOG_DEFAULT_LOGS_LINUX` if you do not want to store those.

**Adding files.** Use the full path, such as `/var/log/nginx/error.log`. `*` stands for any part of
the file name, so `/var/log/nginx/*.log` collects every log in that folder (up to 50 files) except
rotated ones such as `error.log.1`. Compressed and binary files, and anything under `/proc`, `/sys` or
`/dev`, are never collected.

**The journal.** `journal` in the Linux list is the systemd journal. Many distributions, such as
Debian 12 and Fedora, write no syslog files and keep everything there. The agent reads it only on
devices where neither `/var/log/syslog` nor `/var/log/messages` has been written in the last week,
so nothing is stored twice.

**The macOS unified log.** `unified` in the macOS list is the log modern macOS writes nearly everything to. Its
own levels are little help: a healthy Mac writes hundreds of different errors an hour that mean nothing to an
administrator. The agent therefore sends only these events, all stored as *Error*:

- disk and volume errors, failed disk checks and disks that stop responding
- Time Machine errors
- programs that crashed (source `ReportCrash`)
- starting up after anything but a normal shutdown, such as a power cut or a forced restart
- kernel faults
- wrong passwords (source `opendirectoryd`); macOS hides the user name as `<private>`

The agent reads the log every 10 minutes. Events from one program that differ only in numbers are sent once per
read, with how many there were. A Mac that was offline catches up on the last 24 hours, an hour at a time.

To stop collecting it, take `unified` out of `EVENT_LOG_DEFAULT_LOGS_MACOS`; an environment file that lists its own
macOS logs needs `unified` added to collect it. To drop events you do not care about, add an event log rule with
Log *is* `unified` and the program as the source.

**What an entry holds.** The log is the file's path (or `journal` or `unified`), the source is the program that
wrote the line, such as `sshd`, or else the file's name, and there is no event ID. Indented lines, such
as a stack trace, join the line before them. Journal entries have their own level. For files the agent
works it out from the line: a level written as one (`ERROR`, `[warn]`, `level=info`), else words such as
*failed*, *error* or *warning*. Lines that give no hint count as *Information*,
which the default **Levels kept** leaves out, so a healthy device can send nothing for a while.

Collection starts with lines written after the agent first sees a log. The agent keeps its place in
`logfile-cursors.json`, carries on after restarts and time offline, and follows log rotation.

## Keeping storage small

Every device logs many of the same events, so MyPortal keeps event logs small three ways:

- **Levels kept.** On the Event logs page choose **Levels kept** for the whole company, or beside
  each device (also on the asset page): *Everything (verbose)*, *Information or worse*, *Warning
  or worse*, *Error or worse* or *Critical only*. A device uses its own choice, else its
  company's, else `EVENT_LOG_MIN_LEVEL`. Agents leave out less severe events, so they are never
  sent or stored (MyPortal also drops them from older agents). The default is *Warning or worse*;
  an environment file that already sets `EVENT_LOG_MIN_LEVEL=verbose` keeps everything until you change it. "Log always" events, such as
  Security audits, are always kept. Event log rules and health check detections cannot see
  events that are left out, so keep *Information* where a rule or detection needs it.
- **Each message stored once.** The text of a message is stored once however many devices
  and entries share it. Entries stored before this was added are moved over by the daily job
  (03:30), and message text no entry uses any more is deleted with the entries.
- **Repeats counted.** When a device logs the same event again (same log, event ID, level,
  source, computer and message) within `EVENT_LOG_REPEAT_WINDOW_MINUTES` (60) of its first
  occurrence, the first entry counts it instead of storing another. Lists show how many times it
  happened and when it last did; health findings and **Run now** count every occurrence. Event
  log rules still see each occurrence as it arrives.

The event log database user needs `UPDATE` (to count repeats) and `ALTER` and `INDEX` (to add
the new columns to an existing database on startup).

## On the asset page

Each device's page (`/assets/{id}`) has two sections for technicians with Scripts access:

On Linux and macOS devices they are named **Logs** and **Log automations**, and show only that
system's logs and rules.

- **Event logs**: the latest 25 entries from the device, filters for log, level, event ID,
  source, message text and a date range (up to 100 matching entries), a link to the Event logs
  page, and the device's extra logs and levels kept.
- **Event log automations**: every rule that applies to the device (its own, its company's and
  those for every company) and what each last did on this device, with **Add a rule for this
  device**.

## Event log rules

Open **Event log rules** from the Event logs page (`/rmm/event-logs/rules`). A rule has:

- **Applies to**: one device, every device in the company you are working in, or every company
  (super admins only).
- **Works on**: Windows, Linux, macOS or any mix of them. A rule for one device always works on that
  device's system. Rules made before Linux and macOS logs were collected work on Windows only.
- **Which of those devices**: all devices in the scope, or devices that match the same
  nested AND/OR rules, fields and operators as Checks. **Preview matching devices** shows
  current matches. Device conditions narrow the scope; event conditions still apply.
- **Conditions**, all of which must match. Each compares one field of the event: Log, Event ID,
  Level, Source, Computer or Message. Text comparisons ignore case and can be *is*, *is not*,
  *is one of* / *is not one of* (comma separated), *contains*, *does not contain* or *starts
  with*. Event ID takes *is*, *is not*, *is one of* and *is not one of*; Level takes *is*, *is
  not* and *is at least* (that level or more severe). A rule needs at least one condition.
  Linux and macOS logs have no event ID. For failed sign-ins on a Linux device, for example, use
  Source *is* `sshd` and Message *contains* `Failed password`.
- **Then**: either drop the event, or store it and take actions.
  - **Drop the event**: matching events are not stored and no actions run. Drop rules are
    checked first, so a dropped event never starts another rule's actions.
  - **Store it and take actions**: add the actions to take, in any combination. They run one
    after another in the order listed, for the device that sent the event, so a rule can, for
    example, create a ticket, run a script, then schedule another script for out of hours. Use
    **+ Add an action** to add one, the arrows to reorder and **Remove** to take one out. Add as
    many scripts as you need (up to 10 actions); a rule creates at most one ticket per device. If
    one action fails, the actions after it still run.
    - **Create a ticket**: raises a ticket for the company the device belongs to, with the
      device's asset linked and the matching events in its description. While that ticket is not
      closed, later matches from the same rule on the same device are added to it as internal
      updates instead of raising another ticket; once it is closed, the next match raises a new
      one. Add the **Run Troubleshooting Bot** action to a *Ticket created* automation to have the
      AI troubleshooter investigate these tickets automatically (see
      [Tray App](../getting-started/Tray%20App.md#multi-stage-troubleshooter-ticket-assets)).
    - **Run a script**: runs an [RMM script](RMM%20Scripts.md) on the device that sent the event.
      It runs at most once per batch the agent sends, using the first matching event. The rule's
      scripts then do not run again on that device until the **cooldown** (60 minutes by default,
      **Run scripts again on a device at most every**) has passed. After you choose the script and
      save, its parameters appear in that action; besides the usual variables they can use the
      event's own, such as `{{event.message}}`, `{{event.event_id}}`, `{{event.level}}`,
      `{{event.provider}}`, `{{event.log_name}}`, `{{event.computer}}`, `{{event.record_id}}` and
      `{{event.time_created}}`. Rules for every company can only use scripts in the `Common` folder.
    - **Schedule a script**: runs a script on the device that sent the event later instead of
      straight away, for actions such as a reboot out of hours. Choose **After a delay** (in
      minutes) or **At the next time of day** (HH:MM in the action's time zone, which defaults to
      `DEFAULT_TIMEZONE`). Its script values work as for **Run a script**, using the event that
      scheduled it. One run waits per action and device: more matching events while it waits do
      not schedule another. The RMM automation job queues it when it is due; if the rule is turned
      off, the action is removed or the rule is deleted first, the waiting run is dropped. The
      rules list shows how many runs are waiting.

  Rules saved before actions could be combined keep their one action and work as before.

A [health check](Health%20Check.md#watching-for-problems-in-the-event-logs) suggests rules for
the problems it finds; **Create this rule** opens this form filled in to raise a ticket.

Each rule has an **Action** menu (on the rules page and in the asset page's Event log
automations) to edit it, turn it on or off, or delete it. Drop rules also have **Run now**, which
applies the rule to events already stored: MyPortal shows how many stored events in the rule's
scope match, and deletes them once you confirm. Run now only deletes; it never runs scripts.

Runs a rule starts show **Event log rule** as who started them in run history. The rules list
shows how many events each rule matched and what it last did. Changing rules needs write access
to Scripts (`menu.rmm_scripts`).

## How the agent sends logs

About 30 seconds after it starts, then every minute, the agent asks MyPortal which logs to
collect and sends anything new, in batches of up to 500 entries. It remembers the last record it
sent from each log (`eventlog-cursors.json` in its state folder), so nothing is lost while the
device is offline or MyPortal is unreachable. A log it has never sent starts from the last 24
hours. When a log is cleared on the device the agent notices and starts that log again.

The agent reads logs with Windows' `wevtutil`, which gives each entry its message as Event Viewer
shows it. Logs that do not exist on a device are reported once in the agent's log and skipped.
Linux and macOS agents read files and the journal instead (see
[Linux and macOS logs](#linux-and-macos-logs)).

## AI troubleshooter

When the AI troubleshooter on a ticket asset needs a Windows event log that is stored here, it
reads the stored entries instead of asking the endpoint for them, as long as the device keeps
*Information or worse* or more (the endpoint has every level), the asset's agent
has checked in within the last 10 minutes and retention keeps the whole window it asked for. See
[Tray App](../getting-started/Tray%20App.md#multi-stage-troubleshooter-ticket-assets).

## API

- `GET /api/rmm/event-logs` the current company's entries, newest first. Filters: `asset_id`,
  `log`, `level` (`1` critical, `2` error or worse, `3` warning or worse), `event_id`, `q` (text
  in the message or source), `source` (text in the source), `from` and `to` (UTC dates,
  inclusive) and `limit` (up to 1000). Answers 503 while collection is off.
- Agents use `GET /api/rmm/agent/event-logs/config` (which logs, and `max_level`, the least
  severe level to send: `1` critical to `5` verbose) and `POST /api/rmm/agent/event-logs`. An
  entry is stored once: resending a batch is harmless. Entries from logs the device is not set to
  collect are skipped. The answer counts entries `received`, `stored`, `repeats` (stored as a
  count on an earlier entry), `skipped`, `below_level` (less severe than the device keeps),
  `dropped` by rules, script `runs` the rules started, runs `scheduled` for later and new
  `tickets` they raised.
- Entries from `GET /api/rmm/event-logs` include `repeat_count` and `last_time_created` (the
  last occurrence, or null for a single one).

### Device rules

Event rules support the same asset, agent, company, software, hardware, network, tag and
custom-field filters as Checks. Device rules are evaluated using current details when
events arrive. Delayed scripts recheck both scope and device rules before running.
Running a drop rule against stored entries also restricts deletion to matching devices.
Existing rules without device conditions keep their original scope.
