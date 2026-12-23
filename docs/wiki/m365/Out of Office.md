# Office 365 out of office

**Office 365 → Out of Office** (`/m365/out-of-office`) shows and sets automatic
replies for the selected company's user mailboxes, now or later.

## Set now or schedule for later

Microsoft 365 holds one automatic reply per mailbox. Saving a new one replaces
the one that is there, even if the new one starts weeks later. The editor
therefore offers two choices:

- **Set now** saves to Microsoft 365 straight away.
- **Schedule for later** keeps the reply in MyPortal. Current replies keep
  running until its start time, then MyPortal sets it, usually within a minute.

You can schedule any number of replies for the same person. The editor says
when a reply takes over from another one.

**Example.** Everyone has a Christmas reply until 5 January, and two people need
a different message from 5 January. Select them, choose **Schedule a reply**,
then **When the current reply ends**, and write the new message. The Christmas
reply is not touched, and nobody has to change anything in January.

## What happens at the start and end

- When a scheduled reply starts, it replaces whatever reply the person has.
- When it ends, automatic replies stay off. An earlier reply is not restored,
  even if it would still have been running.
- If MyPortal was unavailable at the start time, it catches up as soon as it is
  back. If several replies are due by then, only the latest one is set.
- **Turn off replies** stops the current reply only. Replies scheduled for later
  still start.
- Offboarding someone through a workflow's Microsoft 365 step cancels their
  scheduled replies, so a leaver's message is not replaced later.

## When a reply cannot be set

People are handled one by one, so a problem with one mailbox does not stop the
others. MyPortal tries again after 1, 5, 15, 30 and 60 minutes. After that,
**Upcoming replies** shows who was missed and why, with **Retry** and
**Dismiss**, and the person who scheduled the reply is notified (*Scheduled
out-of-office reply not set*). A change made by hand on this page after the
start time stops the retries for that person.

A reply can be edited until it starts.

## Permissions, audit and API

The **Out of Office** menu permission (`menu.m365.out_of_office`) controls the
page; write access is needed to set, schedule, cancel or retry. The audit log
records who, when and which mailboxes, but not the message text.

The API is under `/m365/out-of-office/api` ("Office365 Out of Office" in the API
documentation). `/scheduled` lists and creates scheduled replies,
`/scheduled/{id}` reads, changes and cancels one, and `/scheduled/{id}/retry`
tries again.
