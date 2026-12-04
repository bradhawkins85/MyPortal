# Native customer booking and Google Calendar free/busy — design

Date: 2026-12-04
Status: approved in conversation, pending written-doc approval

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
- Start times are on a **15-minute grid** within the working hours in the
  scheduling settings. A start is offered only when the whole duration is free
  of the technician's appointments, Microsoft 365 busy time and Google busy
  time.
- A confirmed booking becomes a normal scheduling appointment on the ticket,
  so the dispatch board, M365 calendar write, ticket note and the
  `appointments.scheduled` automation event all work as they do today.
- Technicians can connect a Google account and choose which of its calendars
  count. Only free/busy is read.

## Non-goals

- Booking with a technician other than the assigned one, round-robin or team
  pools.
- Customer-facing rescheduling or cancellation (staff do this from the board
  or ticket as today). A later follow-up.
- Writing appointments into Google calendars (M365 write-back stays as is).
- Payments, intake questionnaires, multiple event types per technician,
  embeddable widgets, or the rest of cal.com's feature set.
- Removing the external-link option or the per-user `booking_link_url` field.

## Anti-goals

- Reading or storing any Google event detail (title, attendees, location).
  The OAuth scopes must make this impossible, not just our code.
- A booking link that lets someone see or book on a ticket other than the one
  it was issued for, or that keeps working after the ticket's booking is made.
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
- `booking_link_ttl_days` — how long an issued link stays valid, default 14.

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

### 3. Signed booking links

- Token: `itsdangerous.URLSafeTimedSerializer(secret_key, salt="ticket-booking")`
  over `{"t": ticket_id, "u": assigned_technician_id, "n": nonce}`, max age
  `booking_link_ttl_days`. Pattern as `ticket_attachments`.
- The token is valid only while: the ticket exists and its status is not a
  closed-type status (any status the ticket status model treats as closed, not
  just the names "resolved"/"closed") *(builder's call, noted)*,
  its assigned technician still matches `u`, and the ticket has **no upcoming
  scheduled appointment created through this booking flow** (so one link =
  one booking; once used it shows the confirmation instead).
- The `n` nonce lets staff invalidate links: store `booking_nonce` on the
  ticket (new nullable column); regenerating it (on reassignment, or a staff
  *Reset booking link* action) invalidates older links.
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
- `POST /book/{token}` — confirm. No session, so no session CSRF; the signed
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

- Kinds are choice cards; durations a segmented control defaulting to the
  kind's default; days a horizontal strip; times a grid of buttons.
- Times are displayed in the scheduling time zone (stated on the page); the
  browser's zone may be shown as a secondary hint.
- Works without JavaScript: the server renders slots for the selected
  kind/duration/day via query parameters and a plain form post.
- After confirming: a confirmation view with the time, technician and kind,
  and an *Add to calendar* `.ics` download.

### 5. Slot calculation

Pure function in `app/services/scheduling.py`, unit-testable:

```
available_starts(day_window, duration, busy_intervals, now, min_notice, step=15)
```

- Candidates: every 15 minutes from the working-day start (scheduling time
  zone) such that `start + duration <= working-day end`.
- Excluded when `start < now + min_notice`, beyond the horizon, or when
  `[start, start+duration)` overlaps any busy interval (half-open, so
  back-to-back is allowed).
- Busy intervals = the technician's scheduled appointments + all
  `technician_busy_times` rows (both sources).
- Working days: use whatever the scheduling settings already define; if only
  hours exist, weekends are excluded by default (builder: confirm what
  `Settings` holds and use it; add a working-days setting only if absent,
  defaulting Mon–Fri).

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

- Token signed with the app secret and a dedicated salt; never contains data
  beyond ids and nonce. Pages disclose only: technician display name, ticket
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
- Unit: token valid/expired/wrong technician/rotated nonce/used.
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
- Whether working days already exist in settings (see §5).
- Splitting the work into independently shippable steps — suggested order:
  (1) busy-time `source` column + source-scoped replace; (2) booking-kind
  rules; (3) booking mode + signed links + booking page; (4) Google
  connection and sync.
