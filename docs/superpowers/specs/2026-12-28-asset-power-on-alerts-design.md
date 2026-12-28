# Asset power-on alerts

Approved in conversation on 2026-12-28.

## Intent

Let an admin ask to be told when a particular device comes online. Requested:
set up per asset on the asset edit page, using whichever notification channels
the admin picks, with alerts able to go to people outside the portal.

Assumed purpose: catching devices that are rarely on, so someone can work on
them while they are reachable.

## Goals

- Set up in one place, on the asset itself.
- Quiet: brief dropouts and MyPortal's own restarts do not alert.
- One alert per return, however many workers handle the check-in.

**Not included:** alerts for a device going offline, bulk setup across assets, or
devices without the tray agent (the RMM agent's two-hourly check-in is too slow).

**Would make it a failure:** a burst of false alerts after MyPortal restarts, or
sending a person's name or a portal link outside the organisation.

## Behaviour

A **Power-on alert** section on the asset page, in the *Asset* group after
*Power & sign-ins*, for people who can manage the asset. It saves on its own.

    Power-on alert                                        [ Next time only ]
    Get told when this device comes online.

    Alert me        ( Off )  (•) Next time only   ( Every time )
    Only after it has been offline for  [ 15 minutes v ]

    Send by         [x] In-app  [x] Email  [ ] SMS  [ ] ntfy (not set up)

    Portal staff    [ Sam Lee x ] [ + Add ]
    Outside contacts
        Jane Citizen   jane@example.com   0400 000 000         [ Remove ]
        [ + Add a contact ]

    They'll see     "RECEPTION-PC came online at 9:04 am."
    Last alert      Today 9:04 am. Email sent to 2, SMS failed for 1.
                                                              [ Save alert ]

- **Alert me.** *Next time only* turns itself off after an alert is sent. If
  nothing could be sent on any channel it stays on. *Every time* keeps going.
- **Offline for.** 5 minutes, 15 minutes (default), 1 hour, 4 hours, 1 day or 7 days.
  A device with no earlier check-in on record counts as long enough.
- **Channels.** In-app, email, SMS and ntfy. One that is not set up is disabled
  with the reason. At least one channel that can reach someone is needed to save.
- **Portal staff.** People with an active login who can open this asset's
  internal view, starting with the person setting it up. These choices win over
  their notification preferences. Access is checked again when sending.
- **Outside contacts.** Pick from the asset's company contacts, or type a name with an
  email address, a mobile number or both. They get email and SMS only, using
  whichever details they have. Up to 10 per asset.
- **ntfy.** One post to the topic already configured, not one per person.

**Messages**

| To | Text |
|---|---|
| Portal staff (in-app, email, SMS) | RECEPTION-PC (Acme) came online at 9:04 am after 3 days offline. Signed in: Jane. + asset link |
| Outside contacts | RECEPTION-PC came online at 9:04 am. |
| ntfy | RECEPTION-PC (Acme) came online at 9:04 am after 3 days offline. |

"Came online" is used rather than "powered on": waking from sleep or regaining
internet looks the same. The alert waits up to 45 seconds for the device to report
who is signed in now, because the stored name is from before it went off. Without a
fresh report, or when nobody is signed in, that part is left out.

**When MyPortal was down.** A device last seen around the start of an outage is
treated as offline only from the end of it, so reconnecting devices stay quiet.
A device that was already off before the outage still alerts.

## Approaches

1. **Send from the check-in that starts a new power session (chosen).** The
   check-in already works out that a device has returned. The alert goes within
   about a minute of the agent connecting and costs nothing for other devices.
2. Compare every watched device once a minute. Rejected: slower, and it repeats
   work the check-in has already done.
3. Add a "device came online" trigger to Automations. Rejected: more flexible,
   but it is set up away from the asset and its actions are built around tickets.

## Builder's calls

- Settings live in one row per asset, recipients in a second table; both are
  removed with the asset. Company contacts are stored by reference, so a
  changed address or number is picked up.
- The check-in claims an alert with one conditional update, so two workers cannot
  both send. Sending runs in the background and never delays or fails a check-in.
- A change of signed-in user also starts a session but is not a return.
- MyPortal records a once-a-minute tick; a missing stretch is an outage.
- ntfy gets the message without the signed-in person because a topic may be public.
- Times in messages use the server's configured time zone (`CRON_TIMEZONE`).
- Typed mobiles are checked and stored in international format; emails validated.
- Archived assets never alert. Alerts still send during a maintenance window,
  because someone asked for them by name.
- Changes, and each alert sent, go in the audit log. Contact details are not
  copied into it.
- The API gets matching read, update and delete endpoints with the same
  permission. The user guide gets a page.

## Testing

First and later returns, a short dropout, a user change, no earlier history, two
simultaneous check-ins, an outage (device on before it, off before it, and
returning well after), *Next time only* with full and total send failure, lost
staff access, outside message contents, permissions and company scoping.
