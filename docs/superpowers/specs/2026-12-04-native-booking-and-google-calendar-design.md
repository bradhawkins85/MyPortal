# Native customer booking and Google Calendar free/busy — design

Date: 2026-12-04
Status: decisions agreed in conversation; pending written-doc approval

## Intent

MyPortal currently relies on an external booking service (cal.com, Calendly or
Microsoft Bookings) for customers to book time with a technician: each
technician pastes a **Booking link** on their profile and tickets assigned to
them show a *Book* button that opens it (`tickets.build_booking_link_url`).

We want to stop depending on cal.com while keeping that option. MyPortal gains
its own booking portal: a customer opens a link from an email, or the *Book*
button on the ticket, sees the assigned technician's availability and books a
call or onsite visit. Only one booking system is active at a time.

Technicians also want their personal Google calendars to count as busy time,
alongside the Microsoft 365 busy time already imported, so customers are only
offered times they are genuinely free.

## Goals

- A site-wide choice of booking system: **External link** (today's behaviour,
  unchanged) or **MyPortal booking**. Exactly one is active.
- A customer-facing booking page reached by a **signed link** for one ticket,
  usable without logging in.
- The customer books the ticket's **assigned technician** only.
- The customer chooses a **booking kind** (e.g. Phone call, Onsite visit),
  then a **duration** from that kind's list, then a **start time**.
- Start times are on a **15-minute grid** within MyPortal's own (global)
  **business hours**, excluding closure days. A start is offered only when the whole duration is free
  of the technician's appointments, Microsoft 365 busy time and Google busy
  time.
- The same link lets the customer **reschedule or cancel** their booking
  while the ticket stays open, and book again after a cancellation.
- The customer receives a **confirmation email with a calendar entry**
  (`.ics`) on booking, and an update on reschedule or cancellation.
- **Phone calls** require a contact number: prefilled from the requester,
  and asked for when we have none. **Onsite visits** prefill the location
  from the company's address, editable by the customer.
- A confirmed booking becomes a normal scheduling appointment on the ticket,
  so the dispatch board, M365 calendar write, ticket note and the
  `appointments.scheduled` automation event all work as they do today.
- Technicians can connect a Google account and choose which of its calendars
  count. Only free/busy is read.

## Non-goals

- Booking with a technician other than the assigned one, round-robin or team
  pools.
- Writing appointments into Google calendars (M365 write-back stays as is).
- Payments, intake questionnaires, multiple event types per technician,
  embeddable widgets, or the rest of cal.com's feature set.
- Removing the external-link option or the per-user `booking_link_url` field.

## Anti-goals

- Reading or storing any Google event detail (title, attendees, location).
  The OAuth scopes must make this impossible, not just our code.
- A booking link that lets someone see, book, move or cancel anything on a
  ticket other than the one it was issued for, or that keeps working after
  the ticket is closed.
- Double-booking a technician because busy data was stale.
- Showing billing codes (labour types) to the customer.
- A separate design system for the booking page.

## Constraints

- Follows `.github/agents.md`: async FastAPI, file-driven migrations via
  `/new-migration` (idempotent), parameterised SQL, CSRF on authenticated
  state-changing requests, UTC storage, `data-utc` rendering, Design
  Guidelines, change log entry via `/changelog-entry`, `.env.example` for any
  new environment variables.
- The work belongs to the `scheduling` feature pack (`app/features/scheduling`,
  `app/services/scheduling.py`, `app/repositories/appointments.py`); bump its
  version (minor). Changes in `app/main.py` and ticket templates mean a full
  restart, which is fine.
- `technician_busy_times` currently has no source column and
  `repo.replace_busy_times` deletes **all** of a technician's busy time in the
  window. Adding Google requires a `source` column (`m365` / `google`) and
  source-scoped replace/clear, otherwise each sync wipes the other.
- Secrets (Google client secret, refresh tokens) are stored with
  `app.security.encryption.encrypt_secret` / `decrypt_secret`.

## Approaches

### Customer choice: booking kind vs labour type

- **A — booking kind (chosen).** The customer picks a booking kind. Each kind
  gains a duration list, a default duration and a default labour type.
  Labour types stay internal billing codes.
- B — labour type directly, marked bookable with durations and call/onsite.
  Rejected: exposes billing codes and duplicates the booking-kind concept the
  dispatch board already uses.

### Customer access

- **Signed link (chosen).** A per-ticket signed token, no login, like a
  password-reset link. Matches the cal.com experience; many requesters never
  log in.
- Portal login. Rejected: customers without portal accounts could not book
  from an email.

### Google Calendar

- **1 — per-technician OAuth, busy blocks stored like M365 (chosen).** Admin
  configures a Google OAuth client once; each technician connects and selects
  calendars; the existing sync job imports Google free/busy into
  `technician_busy_times` tagged `google`; a fresh fetch for the one technician
  runs just before a booking is confirmed.
- 2 — live free/busy on every booking-page view. Rejected: slower, rate-limit
  exposure, and the dispatch board's *Unavailable* bands would lack Google
  time.
- 3 — Workspace service account with domain-wide delegation. Rejected: cannot
  reach personal Gmail calendars, which is the stated need.

## Design

### 1. Booking system setting

Add to `scheduling_settings`:

- `booking_mode` — `external` (default, preserves today) or `native`.
- `booking_min_notice_minutes` — default 120.
- `booking_horizon_days` — default 30, capped at `BUSY_LOOKAHEAD_DAYS` (60).
- `booking_emails` — email customers about their bookings, default on.

Shown on the scheduling settings card (super admins) as a segmented control
*External booking link* / *MyPortal booking*, with plain help text.

Behaviour by mode:

- `external`: everything as today (profile booking link, provider prefills).
- `native`: the ticket *Book* button and email variable point at the MyPortal
  booking page; the profile's *Booking link* field is shown but marked as
  unused while MyPortal booking is on.

### 2. Booking kinds gain booking rules

Add to `booking_kinds`:

- `customer_bookable` (bool) — offered to customers. Default on for *Phone
  call* and *Onsite visit*, off for others.
- `duration_options` — JSON list of minutes, e.g. `[5, 15, 30, 60]` for calls,
  `[60, 120, 240, 480]` for onsite.
- `default_duration_minutes` — must be one of the options.
- `requires_phone` / `requires_address` — which contact detail the booking
  page asks for (§4). Defaults: phone on *Phone call*, address on *Onsite
  visit*.
- `default_labour_type_id` — nullable FK to labour types; applied to time
  logged against appointments of this kind where the existing time-entry flow
  supports a default (builder to wire to the existing appointment/time
  entry path; if none exists, store it on the appointment for staff to see).

Edited in the existing booking-kind editor (Actions menu on the schedule
page): a row-by-row duration builder with friendly units (minutes / hours),
a default selector, a labour type select, and a *Customers can book this*
toggle. Staff appointment booking keeps the existing `DURATIONS` list; the 5
minute option is customer-booking only unless the builder finds it trivial to
merge.

### 3. Per-ticket booking links

- **Each ticket has one unique, stable booking link**, the same in every
  email and on the ticket page. Token: a random value
  (`secrets.token_urlsafe(32)`) generated the first time it is needed and
  stored on the ticket as `booking_token_hash` (SHA-256; lookup by hash, so a
  database read does not reveal working links) plus the token itself
  encrypted with `encrypt_secret` so the same link can be re-rendered into
  later emails. No time-based expiry.
- The link is valid while the ticket exists and its status is not a
  closed-type status (any status the ticket status model treats as closed, not
  just the names "resolved"/"closed") *(builder's call, noted)*. Reopening the
  ticket makes it work again.
- The link is not tied to a technician: it always books the ticket's
  **current** assigned technician, so reassigning the ticket needs no new
  link. An existing customer booking stays with the technician it was made
  with until rescheduled; rescheduling uses the current assigned technician.
- The link is **reusable while the ticket is open**. Opening it shows:
  - no upcoming customer booking → the booking flow;
  - an upcoming customer booking (`source='customer_booking'`, status
    scheduled) → that booking with *Reschedule* and *Cancel booking*.
    Reschedule reuses the slot picker and moves the same appointment;
    cancel sets it cancelled via the existing `set_status`. After a cancel
    the link offers booking again.
  - At most one upcoming customer booking per ticket at a time; a confirm
    while one exists is treated as a reschedule of it (idempotent on
    double-submit).
  - Staff-created appointments on the ticket are shown read-only ("You also
    have …") and cannot be moved or cancelled from the link.
- Staff can **Reset booking link** from the ticket's Actions menu (e.g. if a
  link was forwarded to the wrong person); this replaces the token, and the
  old link stops working. Audited.
- Exposed as:
  - ticket pages (customer and admin): the *Book* button href in native mode;
  - a template/automation variable `ticket.booking_url` (empty when the ticket
    has no assigned technician or mode is `external` — in external mode it
    holds the prefilled external link, so existing emails can switch to the
    one variable).
- No assigned technician: no *Book* button; the booking page for an invalid
  or unassigned link explains plainly and suggests replying to the ticket.

### 4. Customer booking page

Public routes (no session required, token in path), in the scheduling pack:

- `GET /book/{token}` — the page.
- `GET /book/{token}/slots?kind=…&duration=…&from=YYYY-MM-DD` — JSON of
  available start times for a window of days.
- `POST /book/{token}` — confirm a new booking.
- `POST /book/{token}/reschedule` and `POST /book/{token}/cancel` — act on the
  ticket's upcoming customer booking only.
- For all three: No session, so no session CSRF; the signed
  token plus a per-render form nonce bound to the token serves as the CSRF
  equivalent. Rate-limited per token and per IP.

Page (follows Design Guidelines, public/unauthenticated layout used by other
public pages; builder to pick the closest existing public template):

```
 Book time with Alex Smith
 Ticket #1234 — Printer offline in reception

 1  What do you need?    ( 📞 Phone call )  ( 🚗 Onsite visit )
 2  How long?            [ 15 min | 30 min | 1 h ]
 3  Pick a time          ‹ Mon 7  Tue 8  Wed 9 … ›
                         09:00  09:15  09:45  10:00 …
                         Times shown in Australia/Brisbane

                                         [ Confirm booking ]
```

- After choosing a kind, a **contact** step appears **only when we are
  missing the detail that kind needs**. Privacy rule: the booking page never
  displays, prefills or hints at contact details we already hold (no masked
  numbers, no "we'll call you on …", no address), so a leaked link exposes
  none of them.
  - Phone-call kinds (`requires_phone`, on by default for *Phone call*): if
    the requester has a phone number on record, no field is shown and that
    number is used. If not, an empty, required phone field is shown. A number
    entered is stored on the appointment and saved to the requester's profile
    (which had none) *(my call)*.
  - Onsite kinds (`requires_address`, on by default for *Onsite visit*): if
    the ticket's company has an address, no field is shown and it becomes the
    appointment location. If not, an empty, required address field is shown,
    stored on the appointment only.
  - The notes box hint reads "Need us to call a different number or visit a
    different address? Tell us here." so customers can still redirect us
    without us revealing what we hold *(my call)*.
  - All kinds: an optional "Anything we should know?" notes box, added to
    the appointment and the ticket note.
- Kinds are choice cards; durations a segmented control defaulting to the
  kind's default; days a horizontal strip; times a grid of buttons.
- Times are displayed in the scheduling time zone (stated on the page); the
  browser's zone may be shown as a secondary hint.
- Works without JavaScript: the server renders slots for the selected
  kind/duration/day via query parameters and a plain form post.
- After confirming: a confirmation view with the time, technician and kind
  (never the phone number or address — same privacy rule),
  an *Add to calendar* `.ics` download, and *Reschedule* / *Cancel booking*.

**Emails.** On book, reschedule and cancel, send the ticket requester an email
(through the existing outbound mail path and message-template conventions)
with the time in the scheduling time zone, technician, kind, location or
phone number, the ticket link and the booking link. Book and reschedule
attach an `.ics` (`METHOD:REQUEST`, stable `UID` per appointment, incremented
`SEQUENCE` on reschedule); cancel attaches `METHOD:CANCEL` with the same UID
so calendar apps update or remove the entry. Default on; a setting
*Email customers about their bookings* turns it off.

**Staff-made bookings.** When a technician books, moves or cancels an
appointment on a ticket (ticket Appointments card or dispatch board editor,
including drag-to-move where practical), the editor shows a checkbox
*Send confirmation to <requester name>* (hidden when the ticket's requester
has no email or `booking_emails` is off). Ticked → the same book/update/
cancel email with `.ics` and the ticket's booking link is sent. Default:
ticked for appointments the customer booked, unticked for staff-created ones
*(my call)*. Drag-to-move on the board, which has no editor, asks in its
confirmation prompt when the appointment is a customer booking, otherwise
sends nothing *(my call)*.

### 5. Slot calculation

Pure function in `app/services/scheduling.py`, unit-testable:

```
available_starts(day_window, duration, busy_intervals, now, min_notice, step=15)
```

- Open time comes from MyPortal's **global business-hours schedule**
  (`business_hours.get_schedule(None)` — the primary company's hours, with
  global closures such as public holidays), via `iter_open_intervals`. If no
  global schedule is configured, fall back to the scheduling settings'
  `day_start_hour`–`day_end_hour`, Monday to Friday *(my call)*.
- Candidates: every 15 minutes from each open interval's start (aligned to the
  quarter hour in the schedule's time zone) such that the whole duration fits
  inside that open interval. A booking never spans a break or closing time.
- Excluded when `start < now + min_notice`, beyond the horizon, or when
  `[start, start+duration)` overlaps any busy interval (half-open, so
  back-to-back is allowed).
- Busy intervals = the technician's scheduled appointments + all
  `technician_busy_times` rows (both sources).

On confirm:

1. Re-validate token and inputs (kind is customer-bookable, duration in its
   options, start on the grid and inside window).
2. Refresh busy time for **that technician only** (M365 and Google) —
   a best-effort, time-boxed call; on failure proceed with stored data.
3. Call the existing `check_available`; if taken, re-render slots with
   "That time was just taken — please pick another."
4. Create the appointment via existing `save()` with `user=None` /
   a system actor, `source='customer_booking'` recorded on the appointment
   (new nullable column) for the one-booking rule and auditing.

### 6. Google Calendar free/busy

**Admin setup** (scheduling settings card, super admins): Google OAuth client
ID and client secret (secret encrypted), with the redirect URI shown to copy
into Google Cloud Console, and a short how-to.

**Technician connection** (profile page, near *Contact and booking*):

- *Connect Google Calendar* → Google OAuth (authorization code, `access_type=
  offline`, `prompt=consent`, PKCE + `state` bound to the session) with
  scopes:
  - `https://www.googleapis.com/auth/calendar.calendarlist.readonly`
  - `https://www.googleapis.com/auth/calendar.freebusy`
- On return, store the refresh token (encrypted), Google account email and
  the calendar list; preselect the primary calendar.
- The card lists their calendars with checkboxes (*Count as busy*), the
  connected account, last sync time / error, and *Disconnect* (revokes the
  token at Google and deletes stored Google busy blocks).
- More than one Google account per technician: not in scope; one connection
  per user.

**Storage:** new table `technician_google_calendars` (user id, google email,
encrypted refresh token, selected calendar ids JSON, cached calendar list
JSON, synced_at, sync_error). `technician_busy_times` gains `source`
(`m365` default for existing rows).

**Sync:** `sync_busy_times` additionally, for each technician with a Google
connection, calls `POST https://www.googleapis.com/calendar/v3/freeBusy` for
the selected calendars over the same window, and replaces that technician's
`google`-source blocks. Errors are recorded per connection; an
`invalid_grant` marks the connection as needing reconnection (shown on the
profile and summarised on the settings card). Google sync runs whether or not
M365 calendar sync is enabled; M365 replace is changed to touch only
`source='m365'`.

`busy_conflicts` (used by `check_available`) currently returns early unless
M365 calendar sync is configured; that gate is removed so stored busy time
from either source is always honoured — for customer bookings, staff bookings
and the dispatch board alike *(builder's call, noted: slightly changes staff
booking when only Google is connected)*.

Google blocks show on the dispatch board as *Unavailable* like M365 blocks
(`show_as='busy'`).

New dependency: none required — use `httpx` for OAuth and the API.

### 7. Security

- The booking page and its JSON endpoints never return the requester's or
  company's phone number, email or address (tested). Emails, which go to the
  requester's own address, may include them.
- Booking token is 256 bits of randomness, stored hashed for lookup (and
  encrypted for re-rendering); it carries no data itself. Pages disclose only: technician display name, ticket
  number and subject, and free start times — never busy block details or
  other tickets.
- Public endpoints rate-limited; confirm is idempotent per token (a second
  confirm shows the existing booking).
- Google tokens encrypted at rest; scopes cannot read event details.
- All SQL parameterised; audit log entries for booking created via link,
  Google connect/disconnect, and booking-mode changes.
- Security headers / CSP: the existing `security_headers.py` mentions cal.com;
  keep those allowances for external mode, add none for native.

### 8. Testing

- Unit: `available_starts` (grid, duration fit, overlaps, back-to-back,
  min notice, horizon, DST day in the scheduling zone).
- Unit: token stable across calls; valid/unknown/reset/closed/reopened
  ticket; follows reassignment;
  reusable after cancel; confirm with an existing booking reschedules.
- Unit: `.ics` REQUEST/CANCEL with stable UID and SEQUENCE.
- Route tests: phone kind with a known number shows no phone field and the
  number appears nowhere in the response; with none, a required empty field;
  same for onsite address; reschedule/cancel cannot touch staff-created appointments.
- Unit: Google free/busy response → busy blocks; source-scoped replace does
  not touch the other source.
- Route tests: booking page renders per mode; confirm success; confirm on a
  taken slot; unassigned ticket; external mode unchanged
  (`tests/test_ticket_booking_link.py` keeps passing).
- OAuth callback with mocked Google endpoints; disconnect clears blocks.

### 9. Docs and housekeeping

- Wiki page for MyPortal booking and Google Calendar setup (Google Cloud
  Console steps, scopes, redirect URI).
- Swagger: the JSON slot endpoint and any new `/api/scheduling/...` endpoints
  documented.
- Change log entry; migration(s) via `/new-migration`; pack version bump.

## Left to the builder

- Exact public page template/layout to extend.
- How `default_labour_type_id` reaches time entries (see §2).
- Splitting the work into independently shippable steps — suggested order:
  (1) busy-time `source` column + source-scoped replace; (2) booking-kind
  rules; (3) booking mode + signed links + booking page; (4) Google
  connection and sync; (5) reschedule/cancel and booking emails.
