# Asset Power-on Alerts

## Overview

Tell chosen people when a particular device comes online, for example a stolen
laptop, a PC that is rarely switched on, or a server you are waiting for. Each
asset has its own alert, set on its page under **Power-on alert** (left menu,
*Asset* group).

"Comes online" covers turning on, waking from sleep and getting a lost
connection back. MyPortal cannot tell these apart. The device needs the tray
agent; the page says so when it has none.

## Setting up an alert

You need write access to assets and an admin or technician role.

1. **When to alert**: *Off*, *Next time only* (sends one alert, then turns
   itself off) or *Every time*.
2. **Only after it has been offline for**: 5 or 15 minutes, 1 or 4 hours, 1 day
   or 7 days. Shorter gaps, such as a restart, are ignored. The default is 15
   minutes.
3. **Send by**: any mix of these. One that is not set up is greyed out with the
   reason.

   | Channel | Who gets it | Needs |
   | --- | --- | --- |
   | In-app | Portal staff | Nothing |
   | Email | Everyone chosen with an email address | Outgoing email |
   | SMS | Everyone chosen with a mobile number | An SMS service |
   | ntfy | One post to your topic | The ntfy module, with a topic |

4. **Portal staff**: anyone who can open the asset's internal page. They are
   told on every chosen channel, whatever their own notification settings.
5. **Outside contacts**: up to 10 of the company's contacts or people you type
   in. They are only told by email or SMS.

## What people are told

- Portal staff: `RECEPTION-PC (Acme) came online at 9:04 am after 3 days
  offline. Signed in: Jane.` with a link to the asset.
- Outside contacts: `RECEPTION-PC came online at 9:04 am.` Nothing else.
- ntfy: the staff message without the signed-in person or link, because a topic
  can be public.

Times are in the portal's time zone (`CRON_TIMEZONE`). Links need `PORTAL_URL`.
Each person gets their own message, so nobody sees who else was told.

## Timing

The alert goes out within about a minute. It waits up to 45 seconds for the
device to say who is signed in now; if it does not, the message leaves the
person out rather than naming whoever was there before.

A device that was only cut off because MyPortal itself was down does not raise
an alert. Time when MyPortal was not running does not count towards the time
offline.

## Who is skipped

At the moment of sending, MyPortal leaves out portal staff who are inactive or
can no longer open the asset, and contacts who are disabled, have left or have
moved to another company. Archived assets never alert. Anonymising someone
removes them from every alert.

The section shows the last alert and how many messages were sent, failed or had
no address on each channel. *Next time only* stays on if nothing could be sent.
Changes and sent alerts are in the audit log, with counts but no names, email
addresses or numbers.

## API

`GET`, `PUT` and `DELETE /api/assets/{asset_id}/power-on-alert`, and
`GET /api/assets/{asset_id}/power-on-alert/people` for who can be chosen. See
the Swagger page for the fields.

## See also

- [Asset Power & Sign-ins](Asset%20Power%20History.md)
