# Native Booking and Google Calendar Free/Busy Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let customers book, reschedule and cancel a call or onsite visit with a ticket's assigned technician from a per-ticket link, using M365 and Google busy time, as an alternative to an external booking link.

**Architecture:** Everything lives in the `scheduling` feature pack. A pure slot function computes 15-minute starts from global business hours minus appointments and stored busy blocks. A public `/public/book/{token}` route set (token = per-ticket random secret) drives the existing `scheduling.save()` / `set_status()` so the board, M365 write, ticket note and automation events keep working. Google free/busy is imported by the existing sync job into `technician_busy_times`, tagged by source.

**Tech Stack:** Python 3.11, FastAPI, Jinja2, async MySQL/SQLite (`app.core.database.db`), httpx, pytest-asyncio.

**Spec:** `docs/superpowers/specs/2026-12-04-native-booking-and-google-calendar-design.md`

## Global Constraints

- Every migration is created with the `/new-migration` skill (next free number on branch and `origin/main`, phase metadata header), is idempotent (`IF NOT EXISTS`), and runs on SQLite (see `tests/test_scheduling_busy_times.py::test_migration_runs_on_sqlite`).
- All SQL is literal with bound parameters; dynamic `IN` lists generate placeholders only.
- Times stored naive UTC; displayed in the scheduling time zone; templates use `data-utc` for timestamps.
- Secrets (Google client secret, refresh tokens, booking token) via `app.security.encryption.encrypt_secret` / `decrypt_secret`.
- Google OAuth scopes are exactly `https://www.googleapis.com/auth/calendar.calendarlist.readonly` and `https://www.googleapis.com/auth/calendar.freebusy`. Never request event-reading scopes.
- The public booking page and its JSON never output the requester's or company's phone, email or address. Ticket number, subject and technician name may be shown.
- Booking mode `external` must behave exactly as today (`tests/test_ticket_booking_link.py` stays green).
- Start grid 15 minutes; defaults: min notice 120 min, horizon 30 days (max 60 = `BUSY_LOOKAHEAD_DAYS`), `booking_emails` on.
- UI follows `docs/wiki/developer/Design Guidelines.md`; modals are `<div class="modal" role="dialog" hidden>`; page JS in its own file under `app/static/js/`; data via `<script type="application/json">`.
- Bump `PACK.version` in `app/features/scheduling/__init__.py` to `1.4.0` in the final task. Add a change log entry with `/changelog-entry`.
- Run focused tests only: `pytest tests/test_<file>.py -q`.

## Review Focus

1. **DST and zone mismatch** — business hours are in the schedule's own zone (portal `CRON_TIMEZONE`), the page displays the scheduling zone. Slots must be computed in UTC from the business-hours intervals and only formatted in the scheduling zone; a DST-change day must not produce duplicate or missing starts. Test in Task 4.
2. **Double submit / two customers on one slot** — two confirms for the same slot: the second gets "That time was just taken"; two confirms on the same ticket create one booking (second becomes a no-op reschedule). Test in Task 6.
3. **Ticket reassigned while the page is open** — confirm re-reads the current assignee; if it changed, slots are recomputed and the customer is told to pick again. Test in Task 6.
4. **Requester has no email** — booking still works; no email sent; staff checkbox hidden. Test in Tasks 8 and 9.
5. **Google token revoked** — sync marks the connection `needs_reconnect`, keeps going for other technicians, and leaves existing Google blocks untouched until reconnect or disconnect. Test in Task 11.

---

### Task 1: Busy-time sources and source-scoped sync

**Files:**
- Create: `migrations/<next>_technician_busy_time_source.sql` (via `/new-migration`)
- Modify: `app/repositories/appointments.py` (`replace_busy_times`, `clear_busy_times`)
- Modify: `app/services/scheduling.py` (`busy_conflicts`, `sync_busy_times`; new `refresh_technician_busy`)
- Test: `tests/test_scheduling_busy_times.py`

**Interfaces:**
- Produces: `repo.replace_busy_times(technician_user_id: int, start: datetime, end: datetime, blocks: list[tuple[datetime, datetime, str]], *, synced_at: datetime, source: str = "m365") -> None` — deletes/replaces only rows with that `source`.
- Produces: `repo.clear_busy_times(*, source: str | None = None, technician_user_id: int | None = None) -> None`.
- Produces: `scheduling.BUSY_SOURCES = ("m365", "google")`.
- Produces: `async scheduling.refresh_technician_busy(technician_user_id: int, *, timeout: float = 8.0) -> None` — best-effort re-import of one technician's busy time from every connected source; swallows and logs errors. (Task 11 adds the Google part.)

- [ ] **Step 1: Write failing tests**

```python
async def test_replace_busy_times_leaves_other_source(sqlite_busy_db):
    await repo.replace_busy_times(1, START, END, [(A, B, "busy")], synced_at=NOW, source="google")
    await repo.replace_busy_times(1, START, END, [], synced_at=NOW, source="m365")
    rows = await repo.list_busy_between(START, END, technician_user_id=1)
    assert [(r["starts_at"], r["source"]) for r in rows] == [(A, "google")]

async def test_busy_conflicts_without_m365_sync_still_blocks(sqlite_busy_db):
    settings = scheduling.Settings(m365_company_id=None, timezone="UTC")
    await repo.replace_busy_times(1, START, END, [(A, B, "busy")], synced_at=NOW, source="google")
    found = await scheduling.busy_conflicts({"status": "scheduled", "technician_user_id": 1,
                                             "starts_at": A, "ends_at": B}, settings)
    assert len(found) == 1
```

Plus the migration SQLite test: `technician_busy_times.source` defaults to `'m365'`.

- [ ] **Step 2: Run** `pytest tests/test_scheduling_busy_times.py -q` — expect the new tests to FAIL.
- [ ] **Step 3: Migration** — `ALTER TABLE technician_busy_times ADD COLUMN IF NOT EXISTS source VARCHAR(16) NOT NULL DEFAULT 'm365';` and an index on `(technician_user_id, source, starts_at)`.
- [ ] **Step 4: Implement** the repo changes (`source` in SELECT and in the DELETE's `WHERE`), drop the `not settings.calendar_sync` gate from `busy_conflicts`, pass `source="m365"` in `sync_busy_times`, and add `refresh_technician_busy` (M365 part: same calendarView call for one mailbox, wrapped in `asyncio.wait_for(timeout)`).
- [ ] **Step 5: Run** `pytest tests/test_scheduling_busy_times.py tests/test_scheduling.py -q` — PASS.
- [ ] **Step 6: Commit** `feat(scheduling): tag busy time by calendar source`.

---

### Task 2: Booking rules on booking kinds

**Files:**
- Create: `migrations/<next>_booking_kind_rules.sql`
- Modify: `app/repositories/appointments.py` (`_KIND_SELECT`, `_kind`, `create_kind`, `update_kind`)
- Modify: `app/services/scheduling.py` (`parse_kind_form`, new `customer_kinds`)
- Modify: `app/features/scheduling/routes.py` (`_save_kind`, `_store_kind`, `_kind_json`)
- Modify: the booking-kind modal in `app/templates/scheduling/` (and its JS under `app/static/js/`)
- Test: `tests/test_scheduling_booking_kinds.py` (new)

**Interfaces:**
- Produces: kind dicts gain `customer_bookable: bool`, `duration_options: list[int]` (minutes, sorted, unique), `default_duration_minutes: int | None`, `default_labour_type_id: int | None`, `requires_phone: bool`, `requires_address: bool`.
- Produces: `async scheduling.customer_kinds() -> list[dict[str, Any]]` — non-archived, `customer_bookable`, with ≥1 duration option.

- [ ] **Step 1: Failing tests**

```python
def test_parse_kind_form_durations():
    values = scheduling.parse_kind_form({"label": "Phone call", "tone": "success", "customer_bookable": "1",
        "duration_options_json": "[60, 5, 15, 30, 15]", "default_duration_minutes": "15", "requires_phone": "1"})
    assert values["duration_options"] == [5, 15, 30, 60]
    assert values["default_duration_minutes"] == 15
    assert values["requires_phone"] is True and values["requires_address"] is False

def test_parse_kind_form_default_must_be_an_option():
    with pytest.raises(scheduling.AppointmentError) as err:
        scheduling.parse_kind_form({"label": "Onsite", "tone": "warning", "customer_bookable": "1",
            "duration_options_json": "[60, 120]", "default_duration_minutes": "30"})
    assert "default_duration_minutes" in err.value.errors

def test_parse_kind_form_bookable_needs_durations(): ...   # customer_bookable with [] -> error
def test_parse_kind_form_rejects_out_of_range(): ...        # each option 5..1440, at most 12 options
def test_migration_seeds_phone_and_onsite():                # sqlite: phone [5,15,30,60] default 15 requires_phone;
    ...                                                     # onsite [60,120,240,480] default 60 requires_address
```

(Match how `parse_kind_form` currently reports errors — read it first and use the same mechanism.)

- [ ] **Step 2: Run** `pytest tests/test_scheduling_booking_kinds.py -q` — FAIL.
- [ ] **Step 3: Migration** — on `booking_kinds` add `customer_bookable TINYINT(1) NOT NULL DEFAULT 0`, `duration_options VARCHAR(255) NULL` (JSON text), `default_duration_minutes INT NULL`, `default_labour_type_id INT NULL`, `requires_phone TINYINT(1) NOT NULL DEFAULT 0`, `requires_address TINYINT(1) NOT NULL DEFAULT 0`. Seed with `UPDATE … WHERE kind_key='phone' AND duration_options IS NULL` and the same for `'onsite'` using the values above.
- [ ] **Step 4: Implement** the repo/service/route changes. Editor UI: *Customers can book this* toggle; duration row builder (number + minutes/hours unit, remove, Enter-to-add) serialised to hidden `duration_options_json`; default duration select fed from the rows; labour type `<select>` from `labour_types.list_labour_types()` (optional); *Ask for a phone number* / *Ask for an address* toggles with help "Only asked when we don't already have one". The staff `DURATIONS` list is unchanged.
- [ ] **Step 5:** `default_labour_type_id` reaches staff via the appointment: `_note()` adds "Labour type: <name>" when the kind has one, and `appointment_context` gains `labour_type` (name). Test: `test_note_includes_kind_labour_type`.
- [ ] **Step 6: Run** `pytest tests/test_scheduling_booking_kinds.py tests/test_scheduling.py -q` — PASS.
- [ ] **Step 7: Commit** `feat(scheduling): customer booking rules on booking kinds`.

---

### Task 3: Booking settings

**Files:**
- Create: `migrations/<next>_scheduling_booking_settings.sql`
- Modify: `app/repositories/appointments.py` (`get_settings`, `save_settings`)
- Modify: `app/services/scheduling.py` (`Settings`, `load_settings`, `parse_settings_form`)
- Modify: scheduling settings card template + `routes.save_settings`
- Test: `tests/test_scheduling_booking_settings.py` (new)

**Interfaces:**
- Produces: `Settings.booking_mode: str = "external"` (`"external" | "native"`), `Settings.booking_min_notice_minutes: int = 120`, `Settings.booking_horizon_days: int = 30` (clamped 1..60), `Settings.booking_emails: bool = True`, property `Settings.native_booking -> bool`.

- [ ] **Step 1: Failing tests** — `parse_settings_form` accepts `booking_mode=native`, rejects `booking_mode=calcom` with an error on `booking_mode`, clamps horizon `90 -> 60`, min notice range 0..10080; `load_settings()` on a fresh DB returns `booking_mode == "external"`.
- [ ] **Step 2: Run** — FAIL.
- [ ] **Step 3: Migration** — add `booking_mode VARCHAR(16) NOT NULL DEFAULT 'external'`, `booking_min_notice_minutes INT NOT NULL DEFAULT 120`, `booking_horizon_days INT NOT NULL DEFAULT 30`, `booking_emails TINYINT(1) NOT NULL DEFAULT 1` to `scheduling_settings`.
- [ ] **Step 4: Implement**, and add a *Customer booking* group to the settings card: segmented control *External booking link* / *MyPortal booking* (help: "Only one booking system is active. External uses each technician's Booking link from their profile."), minimum notice, how far ahead, *Email customers about their bookings*. Audit the mode change with the existing audit helper used by `save_settings`.
- [ ] **Step 5: Run** `pytest tests/test_scheduling_booking_settings.py tests/test_scheduling.py -q` — PASS.
- [ ] **Step 6: Commit** `feat(scheduling): booking system setting`.

---

### Task 4: Slot calculation

**Files:**
- Create: `app/services/booking_slots.py`
- Test: `tests/test_booking_slots.py`

**Interfaces:**
- Consumes: `business_hours.get_schedule(None)`, `business_hours.iter_open_intervals`, `Settings` (Task 3), `repo.list_overlapping` / `repo.list_busy_between`.
- Produces (pure): `available_starts(open_intervals: Iterable[tuple[datetime, datetime]], busy: Iterable[tuple[datetime, datetime]], *, duration: timedelta, earliest: datetime, latest: datetime, step: timedelta = timedelta(minutes=15)) -> list[datetime]` — all naive UTC.
- Produces: `async open_intervals(start: datetime, end: datetime, settings: Settings) -> list[tuple[datetime, datetime]]` — from the global business-hours schedule (closures excluded); if `get_schedule(None)` is `None` or has no open time, `settings.day_start_hour`–`day_end_hour` Mon–Fri in `settings.zone`.
- Produces: `async technician_slots(technician_user_id: int, day_from: date, days: int, duration_minutes: int, settings: Settings, *, now: datetime | None = None, exclude_appointment_id: int | None = None) -> dict[date, list[datetime]]` — keyed by local date in `settings.zone`; `earliest = now + min_notice`, `latest = now + horizon`; busy = scheduled appointments (minus `exclude_appointment_id`, for reschedule) + all busy blocks.

Rules for `available_starts`: candidates step from each interval's start rounded **up** to the step boundary measured in the interval's local quarter hour (business-hours intervals start on whole minutes; round up to :00/:15/:30/:45 UTC-equivalent of local time — since all supported zones have offsets that are multiples of 15 min, rounding naive UTC to 15 min is equivalent); keep `s` when `s >= earliest`, `s + duration <= interval_end`, `s <= latest`, and `[s, s+duration)` overlaps no busy `[b0, b1)` (`s < b1 and s + duration > b0`). Sorted, unique.

- [ ] **Step 1: Failing tests**

```python
def test_starts_every_15_minutes_within_hours():
    starts = available_starts([(T(9), T(10))], [], duration=M(30), earliest=T(0), latest=T(23))
    assert starts == [T(9), T(9, 15), T(9, 30)]

def test_duration_must_fit_before_close(): ...      # 60-min at 9..10 -> [T(9)]
def test_busy_block_excludes_overlaps():             # busy 10:00-10:30, 30 min, hours 9-12
    starts = available_starts([(T(9), T(12))], [(T(10), T(10, 30))], duration=M(30), earliest=T(0), latest=T(23))
    assert T(9, 30) in starts and T(9, 45) not in starts and T(10, 30) in starts
def test_back_to_back_allowed(): ...
def test_min_notice_and_horizon(): ...
def test_never_spans_lunch_break(): ...               # intervals 9-12, 13-17; 2h -> no 11:00, has 13:00
def test_odd_interval_start_rounds_up(): ...           # opens 08:40 -> first 08:45
async def test_open_intervals_falls_back_to_settings_hours_weekdays(monkeypatch): ...
async def test_open_intervals_excludes_global_closure(monkeypatch): ...
async def test_dst_day_has_no_duplicate_starts(): ...  # schedule zone Australia/Sydney, first Sunday of Oct
```

- [ ] **Step 2: Run** `pytest tests/test_booking_slots.py -q` — FAIL.
- [ ] **Step 3: Implement** the three functions.
- [ ] **Step 4: Run** — PASS.
- [ ] **Step 5: Commit** `feat(scheduling): customer booking slot calculation`.

---

### Task 5: Per-ticket booking links and the Book button

**Files:**
- Create: `migrations/<next>_ticket_booking_tokens.sql`
- Create: `app/services/booking_links.py`
- Modify: `app/main.py` (two places building `ticket_booking_link_url`, ~lines 11565 and 12498)
- Modify: `app/templates/tickets/detail.html`, `app/templates/admin/ticket_detail.html` (Book button condition; admin *Reset booking link* in the ticket Actions menu)
- Modify: `app/services/system_variables.py` (`ticket.booking_url`)
- Modify: `app/features/scheduling/routes.py` (`POST /admin/tickets/{ticket_id}/booking-link/reset`)
- Modify: `app/templates/admin/profile.html` (Booking link help text in native mode)
- Test: `tests/test_booking_links.py`

**Interfaces:**
- Produces: `async booking_links.link_for_ticket(ticket_id: int, *, portal_url: str) -> str` — returns `{portal_url}/public/book/{token}`; creates and stores the token on first use (`secrets.token_urlsafe(32)`), store `booking_token_hash` (hex SHA-256, unique index) and `booking_token_enc` (`encrypt_secret`). Same URL on every call.
- Produces: `async booking_links.resolve(token: str) -> dict[str, Any] | None` — ticket row for the hash, or `None` if unknown or the ticket is closed.
- Produces: `async booking_links.reset(ticket_id: int) -> None` — new token; old one stops resolving.
- Produces: `booking_links.is_closed_status(status: str | None) -> bool` — `True` when the slug, or the `public_status` slug of its definition in `ticket_statuses`, is `"resolved"` or `"closed"` (read the definitions through the existing ticket-status service/repo; cache like other status lookups).
- Produces: `async booking_links.booking_url_for_ticket(ticket: Mapping[str, Any], *, portal_url: str, settings: Settings, assigned_user: Mapping[str, Any] | None) -> str | None` — native: `link_for_ticket` when the ticket has an assigned technician and is not closed, else `None`; external: existing `tickets.build_booking_link_url(...)` result.

- [ ] **Step 1: Failing tests** — `link_for_ticket` is stable across calls; `resolve` returns the ticket; after `reset` the old token resolves to `None` and the new one works; `resolve` is `None` for a ticket with status `closed` and works again after reopening; `is_closed_status("resolved")` and a custom status whose `public_status` is "Closed" are `True`; system variables expose `ticket.booking_url` as the native link in native mode and the prefilled external link in external mode; Book button absent on an unassigned ticket in native mode; DB column `booking_token_hash` never equals the token.
- [ ] **Step 2: Run** `pytest tests/test_booking_links.py -q` — FAIL.
- [ ] **Step 3: Migration** — on `tickets`: `booking_token_hash CHAR(64) NULL`, `booking_token_enc TEXT NULL`, unique index on `booking_token_hash`.
- [ ] **Step 4: Implement**. In `main.py`, replace the direct `build_booking_link_url` calls with `booking_url_for_ticket`. The Book button shows when that URL is not `None` (native) or as today (external). Reset is a POST with CSRF from the admin ticket page's Actions menu, audited (`ticket.booking_link_reset`), redirecting back with a flash "Booking link reset. The old link no longer works." In native mode, the profile Booking link help reads "Not used while MyPortal booking is on."
- [ ] **Step 5: Run** `pytest tests/test_booking_links.py tests/test_ticket_booking_link.py tests/test_admin_ticket_detail.py -q` — PASS.
- [ ] **Step 6: Commit** `feat(scheduling): per-ticket booking links`.

---

### Task 6: Public booking page — book a time

**Files:**
- Create: `migrations/<next>_appointment_booking_source.sql`
- Create: `app/services/customer_booking.py`
- Create: `app/features/scheduling/booking_routes.py` (registered in `PACK.routers`)
- Create: `app/templates/scheduling/public_booking.html` (standalone page like `app/templates/credential_share.html`: `noindex`, `referrer no-referrer`, site logo/favicon from `site_settings`), `app/static/css/public_booking.css` (prefix `.pb-`, shared tokens), `app/static/js/public_booking.js`
- Modify: `app/security/csrf.py` (`DEFAULT_EXEMPT_PREFIXES` += `"/public/book/"`)
- Modify: `app/main.py` (rate limits)
- Modify: `app/repositories/appointments.py` (`_SELECT`, `create`, `update` handle `booking_source`, `contact_phone`)
- Test: `tests/test_customer_booking.py`

**Interfaces:**
- Consumes: `booking_links.resolve`, `booking_slots.technician_slots`, `scheduling.customer_kinds`, `scheduling.check_available`, `scheduling.save`, `scheduling.refresh_technician_busy`.
- Produces: appointment columns `booking_source VARCHAR(16) NOT NULL DEFAULT 'staff'` (`'staff' | 'customer'`) and `contact_phone VARCHAR(40) NULL`.
- Produces: `async customer_booking.page_state(ticket: Mapping, settings: Settings) -> dict` — technician display name, ticket number/subject, kinds (id, key, label, durations, default, `needs_phone`, `needs_address` — computed: kind requires it **and** we hold none), `current_booking` (upcoming `booking_source='customer'` scheduled appointment or `None`, shown **without** location/phone), `other_appointments` (staff ones: kind, technician, start only), time zone name. Contains no phone/email/address.
- Produces: `async customer_booking.book(ticket: Mapping, form: Mapping[str, str], settings: Settings) -> dict` (the saved appointment) raising `scheduling.AppointmentError` with keys `kind`, `duration`, `start`, `phone`, `address`, `conflict`, `technician_changed`.
- Produces: `customer_booking.form_nonce(token: str, issued: datetime) -> str` / `check_form_nonce(token: str, nonce: str) -> bool` — HMAC (app secret, salt `"public-booking-form"`) over token + issued time, valid 2 hours.
- Routes: `GET /public/book/{token}` (query `kind`, `duration`, `day` for no-JS), `GET /public/book/{token}/slots?kind=&duration=&from=YYYY-MM-DD&days=7` → `{"timezone": str, "days": [{"date": "YYYY-MM-DD", "label": "Mon 7 Dec", "starts": [{"utc": iso, "label": "09:15"}]}]}`, `POST /public/book/{token}`. Unknown/closed token → 404 page "This booking link isn't available. Reply to your ticket email and we'll sort out a time." Unassigned ticket → same page with "No technician is assigned yet…".

`book()` steps: resolve kind (customer-bookable) and duration (in options, else default); parse `start` (UTC ISO) and verify it is in `technician_slots(...)` for the **current** assignee (if the form's `technician_user_id` hidden field differs from the current assignee → `technician_changed`); required phone/address when `needs_*`; `await refresh_technician_busy(tech)`; `check_available`; if an upcoming customer booking exists and has the same kind/start, return it unchanged (double submit); if it differs, raise `AppointmentError({"start": …})` until Task 7 turns this into a reschedule; else `scheduling.save({..., "booking_source": "customer", "contact_phone": phone or held number, "location": address or company address or "", "notes": customer notes, "status": "scheduled"}, appointment_id=None, user=None, settings=settings)`. If a phone was entered and the requester's `mobile_phone` is empty, save it there via the users repo. Audit `appointment.customer_booked`.

Page anatomy (copy fixed by spec): heading "Book time with {technician}", sub "Ticket #{number} — {subject}"; steps "What do you need?" (choice cards), "How long?" (segmented control), contact step only when needed ("What number should we call?" / "Where should we visit?"), notes "Anything we should know? Need us to call a different number or visit a different address? Tell us here." (optional), "Pick a time" (day strip + time grid, "Times shown in {zone}"), primary "Confirm booking". Works without JS via GET params and a plain POST. Success view: "You're booked", time/technician/kind, `.ics` download link (Task 8 route; until then hide), *Reschedule*/*Cancel booking* (Task 7).

- [ ] **Step 1: Failing tests** (route tests with the existing test client/fixtures pattern from `tests/test_scheduling.py`):
  - `test_page_renders_kinds_and_no_contact_details` — requester has mobile `0400 111 222`, company address `1 Main St`; GET page; assert neither string (nor `0400`, `Main St`) appears; assert no phone field for Phone call.
  - `test_phone_required_when_none_held` — POST Phone call without phone → 400 with `phone` error; with phone → appointment created, `contact_phone` saved, requester `mobile_phone` updated.
  - `test_address_required_when_company_has_none` / `test_company_address_used_silently`.
  - `test_slots_json_respects_duration` — busy 10:00–10:30: duration 15 offers 09:45, duration 60 does not offer 09:30.
  - `test_taken_slot_rejected` — create a conflicting appointment between GET and POST → 409 with "That time was just taken — please pick another."
  - `test_double_submit_creates_one_booking`.
  - `test_reassigned_ticket_asks_to_pick_again`.
  - `test_closed_ticket_link_404` / `test_unknown_token_404`.
  - `test_bad_form_nonce_rejected`.
  - `test_booking_creates_note_and_fires_event` — `appointments.scheduled` handled, `booking_source == "customer"`.
- [ ] **Step 2: Run** `pytest tests/test_customer_booking.py -q` — FAIL.
- [ ] **Step 3: Migration + repo columns.**
- [ ] **Step 4: Implement** service, routes, template, CSS, JS. Rate limits in `main.py`: GET slots 120/600s per IP, POST 20/3600s per IP (the limiter matches exact paths: add a prefix-match option to `EndpointRateLimiter.add_limit` — `prefix: bool = False` — with its own test in `tests/test_endpoint_rate_limiting.py`).
- [ ] **Step 5: Run** `pytest tests/test_customer_booking.py tests/test_scheduling.py -q` — PASS.
- [ ] **Step 6: Commit** `feat(scheduling): public customer booking page`.

---

### Task 7: Reschedule and cancel from the link

**Files:**
- Modify: `app/services/customer_booking.py`, `app/features/scheduling/booking_routes.py`, the page template/JS
- Test: `tests/test_customer_booking.py`

**Interfaces:**
- Modify `book()`: an existing upcoming customer booking with a different kind/start is now rescheduled via `reschedule()` instead of raising.
- Produces: `async customer_booking.reschedule(ticket: Mapping, appointment_id: int, form: Mapping[str, str], settings: Settings) -> dict` — same validation as `book`, slots computed with `exclude_appointment_id=appointment_id`, technician becomes the current assignee, saved via `scheduling.save(..., appointment_id=appointment_id)`. Audit `appointment.customer_rescheduled`.
- Produces: `async customer_booking.cancel(ticket: Mapping, appointment_id: int, settings: Settings) -> dict` via `scheduling.set_status(appointment_id, "cancelled", user=None, settings=settings)`. Audit `appointment.customer_cancelled`.
- Routes: `POST /public/book/{token}/reschedule`, `POST /public/book/{token}/cancel`. Both act only on the ticket's upcoming `booking_source='customer'` scheduled appointment; any other id → 404.

- [ ] **Step 1: Failing tests** — reschedule moves the same appointment id and its old slot is offered again; cancel sets `cancelled` and the page then shows the booking flow; a staff-created appointment id → 404 and unchanged; staff appointments listed read-only on the page; cancel confirmation is a plain form (works without JS) with "Cancel this booking?".
- [ ] **Step 2: Run** — FAIL. **Step 3: Implement.** **Step 4: Run** `pytest tests/test_customer_booking.py -q` — PASS.
- [ ] **Step 5: Commit** `feat(scheduling): reschedule and cancel customer bookings`.

---

### Task 8: Calendar files and booking emails

**Files:**
- Create: `app/services/booking_emails.py`
- Create: `app/templates/scheduling/emails/booking_confirmed.html`, `booking_updated.html`, `booking_cancelled.html` (+ text versions)
- Create: `migrations/<next>_appointment_ics_sequence.sql`
- Modify: `app/features/scheduling/booking_routes.py` (`GET /public/book/{token}/appointment.ics`)
- Modify: `app/services/customer_booking.py` (send after book/reschedule/cancel)
- Test: `tests/test_booking_emails.py`

**Interfaces:**
- Produces: appointment column `ics_sequence INT NOT NULL DEFAULT 0`, incremented by `booking_emails.send(...)` on `updated`/`cancelled`.
- Produces: `booking_emails.build_ics(appointment: Mapping, *, method: str, sequence: int, portal_host: str, organizer_email: str, settings: Settings) -> bytes` — `METHOD:REQUEST|CANCEL`, `UID:appointment-{id}@{portal_host}`, `SEQUENCE`, `DTSTART/DTEND` in UTC (`Z`), `SUMMARY:{kind label} — Ticket #{number}`, `LOCATION` (address or phone), `STATUS:CANCELLED` on cancel; CRLF line endings, lines folded at 75 octets, text escaped per RFC 5545.
- Produces: `async booking_emails.send(action: str, appointment: Mapping, *, settings: Settings) -> bool` — `action in {"confirmed", "updated", "cancelled"}`; no-op `False` when `settings.booking_emails` is off or the ticket requester has no email; sends via `app.services.email.send_email(subject=…, recipients=[requester_email], html_body=…, text_body=…, attachments=[{"filename": "appointment.ics", "content": ics, "content_type": "text/calendar; method=REQUEST"}])` (check `send_email`'s attachment dict keys and match them). Subjects: "Booked: {kind} on {date} at {time}", "Updated: …", "Cancelled: {kind} on {date}". Body: time in scheduling zone, technician, kind, location or phone, ticket link, booking link.

- [ ] **Step 1: Failing tests** — `build_ics` REQUEST has stable UID and `SEQUENCE:0`; after `updated` the sequence is 1; CANCEL carries the same UID and `STATUS:CANCELLED`; commas/semicolons/newlines in location escaped; `send` returns `False` with no requester email and when `booking_emails` is off (assert `send_email` not called); `send` calls `send_email` once with one `.ics` attachment; `.ics` download route returns `text/calendar` for the ticket's customer booking and 404 for another ticket's appointment; customer book/reschedule/cancel each call `send` with the right action.
- [ ] **Step 2: Run** `pytest tests/test_booking_emails.py -q` — FAIL. **Step 3: Implement.** **Step 4: Run** — PASS.
- [ ] **Step 5: Commit** `feat(scheduling): booking confirmation emails with calendar entries`.

---

### Task 9: Staff "Send confirmation" option

**Files:**
- Modify: `app/services/scheduling.py` (`parse_form`, `editor_state`)
- Modify: `app/features/scheduling/routes.py` (`_save`, `appointment_status`, API move endpoint `/api/appointments/{id}/move`)
- Modify: booking editor template(s) in `app/templates/scheduling/` and the ticket Appointments card; board drag JS
- Test: `tests/test_scheduling_staff_confirmation.py`

**Interfaces:**
- Consumes: `booking_emails.send`.
- Produces: form field `notify_customer` (`"1"` when ticked). `editor_state(...)` gains `notify_customer_available: bool` (`settings.booking_emails` and the ticket requester has an email) and `notify_customer_default: bool` (`True` if the appointment's `booking_source == "customer"`, else `False`), and `requester_name: str`.
- Produces: move API accepts JSON `notify_customer: bool` (default `False`); board JS, when the dragged appointment has `booking_source == "customer"` and notification is available, asks in its existing confirmation step "Email {requester} the new time?" and passes the answer.

Mapping: new appointment → `confirmed`; moved/edited time → `updated`; status cancelled → `cancelled`; completed or notes-only edits → no email.

- [ ] **Step 1: Failing tests** — staff create with `notify_customer=1` sends `confirmed`; without it sends nothing; editing a customer booking defaults the checkbox ticked in `editor_state`; cancel with `notify_customer=1` sends `cancelled`; checkbox absent when requester has no email; move API with `notify_customer: true` sends `updated`.
- [ ] **Step 2: Run** — FAIL. **Step 3: Implement** (checkbox label "Send confirmation to {requester_name}", help "Emails the time and a calendar entry."). **Step 4: Run** `pytest tests/test_scheduling_staff_confirmation.py tests/test_scheduling.py -q` — PASS.
- [ ] **Step 5: Commit** `feat(scheduling): optional customer confirmation for staff bookings`.

---

### Task 10: Google OAuth connection

**Files:**
- Create: `migrations/<next>_google_calendar_connections.sql`
- Create: `app/repositories/google_calendars.py`, `app/services/google_calendar.py`
- Modify: `app/repositories/appointments.py` / `scheduling.Settings` (Google client settings)
- Modify: `app/features/scheduling/routes.py` (OAuth routes), scheduling settings card, `app/templates/admin/profile.html` (+ `app/static/js/google_calendar_profile.js`)
- Test: `tests/test_google_calendar_connection.py`

**Interfaces:**
- Produces: `scheduling_settings.google_client_id VARCHAR(255) NULL`, `google_client_secret TEXT NULL` (encrypted); `Settings.google_client_id: str | None`, `Settings.google_configured -> bool`.
- Produces: table `technician_google_calendars` (`user_id INT PRIMARY KEY` FK users ON DELETE CASCADE, `google_email VARCHAR(255)`, `refresh_token TEXT` encrypted, `selected_calendar_ids TEXT` JSON, `calendars TEXT` JSON `[{"id","summary","primary"}]`, `status VARCHAR(20) DEFAULT 'connected'` — `connected|needs_reconnect`, `synced_at DATETIME NULL`, `sync_error VARCHAR(500) NULL`, timestamps).
- Produces in `google_calendar`: `SCOPES = ("https://www.googleapis.com/auth/calendar.calendarlist.readonly", "https://www.googleapis.com/auth/calendar.freebusy")`; `authorization_url(*, client_id: str, redirect_uri: str, state: str, code_challenge: str) -> str` (`access_type=offline`, `prompt=consent`, `include_granted_scopes=false`, S256 PKCE); `async exchange_code(code: str, *, verifier: str, redirect_uri: str, settings: Settings) -> dict` (token response); `async access_token(user_id: int, settings: Settings) -> str` (refresh; on `invalid_grant` set `needs_reconnect` and raise `GoogleReconnectRequired`); `async list_calendars(token: str) -> list[dict]`; `async revoke(refresh_token: str) -> None`; `class GoogleReconnectRequired(Exception)`.
- Routes: `GET /admin/profile/google-calendar/connect` (stores `state` + verifier in the session), `GET /admin/profile/google-calendar/callback` (checks state; on success stores tokens, Google email from the token's `id_token` is **not** available with these scopes — read it from the primary calendar's `id`), `POST /admin/profile/google-calendar/calendars` (selected ids, must be from the stored list), `POST /admin/profile/google-calendar/disconnect` (revoke, delete row, `repo.clear_busy_times(source="google", technician_user_id=…)`). Redirect URI = `{portal_url}/admin/profile/google-calendar/callback`, shown on the settings card for copying. Only technicians (`scheduling.list_technicians()`) see the card.

- [ ] **Step 1: Failing tests** (mock Google with `respx`, already a test dependency):
  - `authorization_url` contains exactly the two scopes, `access_type=offline`, `code_challenge_method=S256`.
  - callback with wrong `state` → 400, nothing stored.
  - callback success stores encrypted refresh token (DB value ≠ token), calendars list, primary preselected.
  - selecting a calendar id not in the stored list is rejected.
  - disconnect revokes, deletes row and google busy rows, keeps m365 rows.
  - `access_token` on `invalid_grant` → `status == "needs_reconnect"` and raises `GoogleReconnectRequired`.
  - settings: client secret stored encrypted, form shows "Saved" placeholder not the secret.
- [ ] **Step 2: Run** `pytest tests/test_google_calendar_connection.py -q` — FAIL. **Step 3: Implement** (profile card: "Google Calendar" — connected account, calendar checkboxes "Count as busy", last sync via `data-utc`, error/"Reconnect" state, *Disconnect*; settings card: client ID, secret, redirect URI with copy button, two-line how-to linking the new wiki page). Audit connect/disconnect. **Step 4: Run** — PASS.
- [ ] **Step 5: Commit** `feat(scheduling): connect Google calendars for free/busy`.

---

### Task 11: Google free/busy import

**Files:**
- Modify: `app/services/google_calendar.py`, `app/services/scheduling.py` (`sync_busy_times`, `refresh_technician_busy`)
- Test: `tests/test_google_calendar_sync.py`

**Interfaces:**
- Produces: `async google_calendar.free_busy(token: str, calendar_ids: list[str], start: datetime, end: datetime) -> list[tuple[datetime, datetime, str]]` — `POST https://www.googleapis.com/calendar/v3/freeBusy` with `timeMin`/`timeMax` RFC 3339 UTC and `items=[{"id": …}]`; merges `calendars[*].busy` into naive-UTC blocks `(start, end, "busy")`, overlapping blocks merged; per-calendar `errors` recorded but not fatal.
- Produces: `async google_calendar.sync_user(user_id: int, settings: Settings, *, start: datetime, end: datetime, now: datetime) -> None` — replaces `source="google"` blocks; records `synced_at`/`sync_error`; skips when no calendars selected (clears google blocks).

`sync_busy_times` runs the M365 part only when `settings.calendar_sync` (as today) and then, independently, `sync_user` for every connected technician; per-user failures go into that connection's `sync_error`. `refresh_technician_busy` calls `sync_user` for the one technician too. The settings card shows a count "N Google calendars connected, M need reconnecting".

- [ ] **Step 1: Failing tests** — freeBusy JSON → merged blocks; google sync replaces only google rows; M365 not configured still imports Google; `invalid_grant` for one user leaves another user's import working and keeps the revoked user's existing google blocks; request body contains only selected calendar ids; nothing but `busy` time ranges is persisted (table has no other text columns written).
- [ ] **Step 2: Run** `pytest tests/test_google_calendar_sync.py -q` — FAIL. **Step 3: Implement.** **Step 4: Run** `pytest tests/test_google_calendar_sync.py tests/test_scheduling_busy_times.py -q` — PASS.
- [ ] **Step 5: Commit** `feat(scheduling): import Google free/busy time`.

---

### Task 12: Docs, API docs, change log, version

**Files:**
- Create: `docs/wiki/administration/MyPortal Booking.md` and `docs/wiki/integrations/Google Calendar.md`: choosing the booking system, booking kinds rules, links and privacy, emails, Google Cloud setup (enable Google Calendar API, OAuth consent screen, Web client, redirect URI, the two scopes).
- Modify: `app/features/scheduling/__init__.py` (docstring lists new routes; `version="1.4.0"`)
- Modify: route `summary=`/`description=` for every new route so Swagger documents them.
- Create: change log entry via `/changelog-entry`.

- [ ] **Step 1:** Write the docs and update the pack docstring/version.
- [ ] **Step 2:** Add the change log entry with `/changelog-entry`.
- [ ] **Step 3: Run** `pytest tests/test_scheduling.py tests/test_scheduling_busy_times.py tests/test_scheduling_booking_kinds.py tests/test_scheduling_booking_settings.py tests/test_booking_slots.py tests/test_booking_links.py tests/test_customer_booking.py tests/test_booking_emails.py tests/test_scheduling_staff_confirmation.py tests/test_google_calendar_connection.py tests/test_google_calendar_sync.py tests/test_ticket_booking_link.py tests/test_security_headers.py -q` — all PASS.
- [ ] **Step 4:** SQL review of every touched file (literal SQL, bound parameters, placeholder counts) per `.github/agents.md`.
- [ ] **Step 5: Commit** `docs(scheduling): MyPortal booking and Google Calendar`.
