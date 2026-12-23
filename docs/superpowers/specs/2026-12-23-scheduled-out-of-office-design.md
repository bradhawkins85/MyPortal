# Scheduled out-of-office replies — design

## Intent
Microsoft 365 holds one automatic reply per mailbox, so saving a January reply
today replaces the Christmas one that is still running. MyPortal holds any
number of later replies and sends each to Microsoft 365 when it is due, so a
technician can set up a customer's holiday period in one sitting.

## Goals
- **Set now** works exactly as before.
- **Schedule for later** stores the reply (people, start, end, both messages,
  outside audience). Microsoft 365 is not touched until the start time.
- Any number of scheduled replies per person. When one starts it replaces
  whatever is running. When it ends, replies **stay off**; an earlier message
  is not restored (decided with the requester).
- An *Upcoming replies* list with Edit, Duplicate and Cancel, and a "Next: …"
  chip on each person. The editor warns about overlaps.
- Switch-over within about a minute. After downtime, catch up unless the reply
  has already ended.
- Failed people are retried automatically, then shown with *Retry*, and the
  person who scheduled the reply is notified.
- Offboarding someone in Microsoft 365 cancels their queued replies.
- Changes and switch-overs are audited; the API offers the same scheduling.

## Non-goals
- Replies that repeat every year.
- Restoring an earlier reply when a later one ends.
- Scheduling "turn off": every reply already has an end.

## Approaches considered
1. **MyPortal stores the replies and a one-minute job sends each when due
   (chosen).** Works around the one-reply limit and allows retries and a list.
2. Outlook calendar-event replies per mailbox. No per-event message control
   through Graph, and it clutters customers' calendars.
3. The admin *Scheduled tasks* page with a new command. Built for recurring
   admin-only jobs; no per-person results, and technicians cannot use it.

## Decisions
- Outcome is tracked per person: `pending`, `applied`, `failed`, `missed`,
  `superseded`, `cancelled`.
- If several replies for one person are due together, only the one with the
  latest start is sent; the rest are `superseded`. A late retry therefore never
  overwrites a newer reply.
- *Set now* and *Turn off* supersede a person's scheduled replies that have
  already started but not been sent, for the same reason. Later ones stay queued.
- Retries after 1, 5, 15, 30 and 60 minutes, then `failed`. A reply that ends
  before it could be sent is `missed`.
- A reply can be edited until its start time. After that only *Retry* and
  *Cancel* (which clears it from the list) apply.
- Times are stored in UTC and shown in the viewer's time zone.
- Audit entries hold people, dates and audience, never message text (as today).
- Uses the existing *Out of Office* permission; everything is scoped to the
  active company.
