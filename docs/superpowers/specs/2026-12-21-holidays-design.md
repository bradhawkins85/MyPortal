# Holidays — design

## Intent
Admins record named periods when the provider is closed (e.g. "Christmas 2026",
18 Dec 2026 – 11 Jan 2027). Message templates can then change their wording
during those periods without any change to automations or other settings,
and customers cannot book time with technicians while the provider is closed.

## Goals
- Administration → **Holidays** page, admin only (not technicians).
- Holiday = name + first closed day + last closed day (inclusive), stored in UTC-agnostic `DATE` columns; "today" is judged in the portal's default time zone.
- Template checks, usable in any message template body:
  - `{{if holiday}} … {{else}} … {{endif}}`
  - `{{if holiday.name == "Christmas 2026"}} … {{endif}}`
  - `{{if not holiday}} … {{endif}}` (hide a part during holidays)
  - values: `{{holiday.name}}`, `{{holiday.starts}}`, `{{holiday.reopens}}`
  - the existing one-line form keeps working: `{{if holiday then "We're closed"}}`
- Holidays close the provider's own (global) availability: customer booking
  offers no starts on holiday days, including when no global business-hours
  schedule is configured (the Mon–Fri fallback also skips them).

## Non-goals / anti-goals
- Client (per-company) business hours are **not** affected, even when a client
  schedule has "include global closures" on.
- No change to existing templates, automations, or the existing single-day
  business-hours closures list.
- A template without holiday checks must render exactly as before.

## Approaches considered
1. **Block conditionals in the shared renderer + holiday tokens (chosen).**
   Add `{{if X}}…{{else}}…{{endif}}` (with `not`) to `conditional_expressions`,
   processed before the existing inline form, and add `holiday*` tokens to the
   base token map. Works everywhere templates render; reuses existing
   comparisons.
2. Inline-only (`{{if holiday then "…" else "…"}}`). No renderer change, but
   whole paragraphs/HTML in quoted strings are awkward and capped at 4096 chars.
3. Reuse business-hours closures (one row per day). Would leak into client
   schedules via `include_global_closures` and has no period/name grouping.

## Decisions
- New table `holidays` (id, name, starts_on, ends_on, created_at, updated_at), via `/new-migration`.
- Holiday state is a small cached service (`app/services/holidays.py`): `active_holidays(on=date)`; tokens `holiday` ("true"/"" truthy), `holiday.name`, `holiday.starts`, `holiday.reopens` (day after last day). Overlapping holidays: the one that started earliest provides name/dates; `holiday.name == "X"` is true if **any** active holiday is named X (case-insensitive). Implemented by also exposing `holiday.names` and special-casing `holiday.name ==`/`!=` comparisons.
- Global schedule (`business_hours._load_schedule(None)`) adds every holiday day to its closures; company schedules do not.
- Booking fallback path skips holiday days.
- Page follows the design guidelines: list (Upcoming / Current / Past), "+ Add holiday" modal with live summary, Duplicate/Edit/Delete, CSRF forms, admin-only menu permission `menu.admin.holidays`, REST API with Swagger.
- Block syntax nests; `{{else}}` optional; unmatched blocks are left as-is.

## Left to the builder
Exact CSS, copy, and the feature-pack wiring details.
