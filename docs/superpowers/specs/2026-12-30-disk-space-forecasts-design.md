# Disk space forecasts

## Why

Disk space checks fail once a drive is already nearly full. A limit that suits a
500 GB laptop is noise on a 10 TB file server. Technicians want "this drive fills
up in 12 days" while there is still time to order storage.

## What it does

- Keeps one free-space reading per drive per day for every device with an RMM
  agent, and works out when each drive fills up.
- **Monitoring → Disk space** lists a company's drives, soonest first.
- The asset page's Volumes table shows the same forecast.
- A **Disk space** check can fail a number of days before a drive fills up. It
  uses the existing ticket, script and maintenance handling.
- **Findings** names devices with a drive that fills up within 14 days.

## Approaches

1. **Forecast from the stats database.** It has a reading every five minutes, but
   it is optional and only covers devices with a disk space check.
2. **A daily reading in the main database (chosen).** Every agent already sends
   a snapshot each day, so this needs no agent change and no configuration. Where
   the stats database has history, missing past days are filled in from it.
3. **Forecast in the agent.** Needs a new agent release and loses its history on
   a reinstall.

## Rules

- Readings are for the last 30 days, since the drive was last resized (over 2%).
- A forecast needs seven readings over at least seven days.
- The longest of 30, 14 and 7 days in which the drive filled **steadily** is
  used: space was lost in both halves, with the smaller loss at least a third of
  the larger, and the total is at least 1% of the drive. One large copy is
  therefore not a trend, a drive that starts filling faster moves to a shorter
  period, and a weekly backup still counts.
- The rate is the median of the slopes between every pair of days, so one odd
  reading doesn't move it.
- Space freed in one go (over 5% of the drive) starts the count again. Twice or
  more in 30 days means the drive is cleared regularly, so no date is given.
- Dates over 90 days away are not shown.
- A drive not read for seven days has no forecast.

## Left out

- Forecasts for Proxmox storage and ZFS pools.
- Alerting by default. Findings covers this without opening tickets.
