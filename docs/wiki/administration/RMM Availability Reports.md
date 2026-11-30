# RMM Availability Reports

**RMM → Availability** (`/rmm/availability`) is a monthly uptime report for the selected company,
for monthly or quarterly business reviews. **Download PDF** gives the same report as a PDF.

## How availability is measured

Every five minutes, while MyPortal is running, it looks at each active RMM agent: the five minutes
count as **measured** for every device, and as **online** when the agent checked in within the
last five minutes. A device's availability is its online time divided by its measured time. Times
when MyPortal itself was not running are neither measured nor counted as offline. Each five-minute
slot is counted once, however many MyPortal instances run. Days are UTC, and daily totals are kept
for about 13 months.

Planned maintenance and devices switched off overnight count as offline, so a workstation that is
shut down every evening shows well under 100%. Compare servers with servers.

## What the report shows

* **Availability** across all of the company's devices, how many devices are below 99%, and the
  total time offline.
* **By day**: a strip with one square per day, green at 99% or more, amber from 95% and red below
  95%; grey days have no data and outlined days are still to come.
* **Devices**, least available first, with time offline and time measured. Devices whose agent has
  since been removed are kept for the months they were measured.
* **Windows patching** from each Windows device's latest update scan: fully patched (no missing
  updates and scanned in the last 14 days), missing updates, waiting to restart and not scanned
  recently.
* **Checks failing now**, linked to the Checks page.

Choose a month in the header, or use **Previous month** and **Next month**. The current month shows
"so far".

## API

`GET /api/rmm/availability?month=YYYY-MM` returns the report as JSON, and
`GET /rmm/availability/report.pdf?month=YYYY-MM` the PDF. Both need access to RMM scripts for the
company.
