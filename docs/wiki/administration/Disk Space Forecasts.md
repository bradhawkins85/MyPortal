# Disk Space Forecasts

**Monitoring → Disk space** (`/rmm/disk-space`) shows when each drive on the selected company's
devices will be full, such as *In about 12 days*, with the soonest first. It covers every device
with an RMM agent and needs no setup.

The same forecast is next to each volume on the asset page, under **Hardware**.

## How a forecast is made

MyPortal keeps one free-space reading per drive per day, from the snapshot each RMM agent already
sends daily. If the [stats database](RMM%20Checks.md) is connected, earlier days are filled in from
it, so devices with a disk space check can have a forecast straight away.

A drive is **filling up** when it has lost space steadily over the last 30, 14 or 7 days. One large
copy isn't counted. If a drive starts to fill faster, the forecast follows the faster rate within
about a week.

| Forecast | Meaning |
| --- | --- |
| In about 12 days | The drive will be full on that date if it keeps filling at the rate shown. Red means within 14 days |
| Not filling up | Space is steady or growing, or would last more than 90 days |
| Cleared regularly | Space was freed at least twice in the last 30 days, so a date would be misleading |
| Learning | Fewer than 7 days of readings since the drive was first seen, resized or cleared |
| No recent reading | The device hasn't reported this drive in the last 7 days |

Forecasts update once a day. **Refresh now** on the asset page takes a reading sooner. Readings are
kept for 60 days.

## Getting an alert

Choose **+ Add an alert**. This adds a **Disk space** check that fails a number of days before a
drive is full, 14 by default. It can open a ticket or run a script like any other
[check](RMM%20Checks.md).

It works alongside a limit on free space for the same drive. Keep both: a forecast can't predict a
drive that fills within hours.

**Findings** also lists the devices of every company with a drive that will be full within 14 days.

## API

`GET /api/rmm/disk-space` returns the same list for the selected company.
