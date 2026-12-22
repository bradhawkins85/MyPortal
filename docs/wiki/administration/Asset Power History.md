# Asset Power & Sign-ins

## Overview

Each asset's page has a **Power & sign-ins** section (left menu, *Asset* group)
showing when the device was on over the last 7 days and who was signed in at
the console at the time, drawn as a day-by-day bar chart like MeshCentral's
power state view. Only on/off and the signed-in person are recorded — never
what anyone did.

## Where the data comes from

- The tray agent's check-ins: its live WebSocket keeps presence current every
  ~15 seconds, and it reports a change of signed-in user within a minute.
- A check-in within 5 minutes of the previous one extends the current session;
  a longer silence means the device was off (or offline) and the next check-in
  starts a new session.
- When someone signs in or out the session ends and a new one starts at the
  same moment, so each bar carries one user (or *nobody signed in*).
- The machine/SYSTEM account the older tray services reported is never shown
  as a person.
- The RMM agent's two-hourly check-in is too coarse to show on/off and is not
  used.

History is stored in `asset_power_sessions` (UTC) and kept for 90 days; the page
shows the last 7. Devices without the tray agent show an empty state.

## Who can see it

Staff who can open the asset's internal view. It is hidden from customer users
and from *View as customer*.

## Reading the chart

- One row per day in your local time, newest first, midnight to midnight.
- Dark bars: on with someone signed in. Grey bars: on with nobody signed in.
  Gaps: off or offline.
- Hover or focus a bar for its times and user. *Sessions* lists every session
  with its start, end, duration and user.
