# RMM Wallboard

The wallboard (`/rmm/wallboard`) is a full-screen board for a TV in the office or a second monitor.
It shows what needs attention right now and refreshes itself every minute without reloading.

* **Failing checks**: every check failing on an active device, newest first, with its result and
  how long it has been failing.
* **Went offline in the last day**: devices whose agent stopped checking in between 15 minutes and
  24 hours ago. Devices offline for longer are left to their **Agent offline** checks, so a laptop
  in a drawer does not stay on the board forever.
* **Tickets needing attention**: open tickets whose SLA is **Breached** (first) or **At risk**,
  with company, priority and who they are assigned to.
* Counters for each list, and how many devices are online.

Signed-in technicians see the selected company. Super admins can switch to **Every company**.
The board keeps showing the last good data, with a note, if a refresh fails.

## Screens without a signed-in user

Super admins make **kiosk links** under **RMM → Wallboard** (`/rmm/wallboard/links`): name the
screen and choose one company or every company. The link is shown once. Open it on the screen and
bookmark it there. Anyone with the link can see that board (and nothing else in MyPortal), so treat
it like a password. **Revoke** stops it working straight away. MyPortal stores only a hash of the
link's token, shows when each link was last used, and audits making and revoking links.
