# Asset Power-on Alerts Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Tell chosen staff and outside contacts, on chosen channels, when a particular asset comes back online.

**Architecture:** `record_check_in` already starts a new power session when a device returns; it now reports that return. A service decides whether it warrants an alert, claims it with one conditional update, and delivers it in the background. Settings are edited in a new section of the asset page and through a JSON API.

**Tech Stack:** FastAPI, aiomysql/SQLite, Jinja2, plain JavaScript, pytest.

**Spec:** `docs/superpowers/specs/2026-12-28-asset-power-on-alerts-design.md`

## Global Constraints

- SQL is literal, every value bound with `?`; migration is `688`, `phase: expand`, idempotent, and runs on SQLite.
- Modes `off`, `once`, `always`. Offline choices in minutes: 5, 15 (default), 60, 240, 1440, 10080.
- Channels `in_app`, `email`, `sms`, `ntfy`. Outside contacts: at most 10 per asset, email and SMS only.
- Permission: `_asset_manage_context` (asset write plus admin or technician), scoped to the asset's company.
- Outside contacts and ntfy never receive the signed-in person; outside contacts never receive the company or a link.
- Audit entries hold recipient counts, never contact details.
- Nothing here may delay or fail a check-in.

## Review Focus

- A device whose stored user is from before shutdown: the message must not name them. (Task 2)
- A staff member deactivated, or moved out of the company, after being chosen: skipped at send. (Task 2)
- A contact who has left or been anonymised: skipped, and removed with their account's data. (Task 2)
- The same address chosen twice (a contact also typed in): one email, one SMS. (Task 2)
- A channel switched off after the alert was saved: reported as failed, the others still send, and the form still saves. (Tasks 2, 3)

---

### Task 1: Storage, detection and outage-aware timing

**Files:** Create `migrations/688_asset_power_on_alerts.sql`, `app/repositories/asset_power_alerts.py`; modify `app/repositories/asset_power.py`, `app/services/scheduler.py`; test `tests/test_asset_power_alerts.py`.

**Interfaces, produces:**
- Tables `asset_power_on_alerts` (asset_id PK, mode, min_offline_minutes, channels, last_triggered_at, last_result_json, updated_by_user_id, timestamps), `asset_power_on_alert_recipients` (id, asset_id, user_id, staff_id, name, email, mobile), `portal_uptime_periods` (id, started_at, last_tick_at).
- `asset_power.record_check_in(...) -> Return | None`, where `Return` is a frozen dataclass `(last_seen: datetime | None, seen: datetime)`.
- `asset_power_alerts`: `get(asset_id) -> dict | None` (with `channels: list[str]`, `last_result: dict | None`), `list_recipients(asset_id) -> list[dict]`, `save(asset_id, *, mode, min_offline_minutes, channels, recipients, updated_by_user_id)`, `delete(asset_id)`, `claim(asset_id, *, seen, min_offline_minutes) -> bool`, `finish(asset_id, *, seen, result, sent)`, `record_tick(now)`, `offline_since(last_seen) -> datetime`.

- [ ] Write failing tests against in-memory SQLite: first check-in and a gap over 5 minutes return a `Return`; extending, throttled and changed-user check-ins return `None`; two `claim` calls for the same `seen` give `True` then `False`; `finish(sent=True)` turns `once` off and leaves `always`; `finish(sent=False)` leaves `once` on; ticks 60 s apart extend one period and a gap over 3 minutes starts another; `offline_since` returns `last_seen` with no outage, the restart time when last seen within 5 minutes of the outage, `last_seen` when already off before it, and the last restart across back-to-back outages.
- [ ] Run them, expect failures; implement; run until they pass, with `tests/test_asset_power_history.py` still passing.
- [ ] Register a 60 s shared job `portal-uptime-tick` calling `record_tick`. Commit.

### Task 2: Deciding and delivering

**Files:** Create `app/services/asset_power_alerts.py`; modify `app/repositories/asset_power.py` (call the service), `app/core/notifications.py` (event `assets.power_on`, not user visible), `app/repositories/anonymisation.py`; test `tests/test_asset_power_alerts.py`.

**Interfaces, produces:**
- `device_returned(asset_id: int, device_id: int, event: Return) -> None`: checks settings and archive state, records a tick *before* reading outages (a restart's first check-in can beat the job), compares `seen - offline_since` with the chosen minimum, claims, queues `deliver`. No known `last_seen` counts as long enough.
- `deliver(asset_id, device_id, event)`: waits up to 45 s for a heartbeat newer than `event.seen` to learn who is signed in, then sends.
- `build_messages(asset, company_name, *, seen, last_seen, signed_in, link) -> Messages(staff, outside, ntfy)`.
- `channel_status() -> dict[str, dict]` with `label`, `available`, `reason`.
- `eligible_users(company_id) -> list[dict]`, `eligible_contacts(company_id) -> list[dict]`.
- `parse(payload, *, company_id) -> dict`, raising `AlertError(field, message)`.

- [ ] Write failing tests: exact text from the spec's message table, including no user, no history and singular durations; short dropout quiet; reconnect after an outage quiet; archived asset quiet; each Review Focus line; per-channel result counts; one channel raising does not stop the others; `parse` rejects no reachable recipient, bad email, bad mobile, an 11th contact, and a user or contact from another company; mobiles stored as E.164.
- [ ] Implement, run, commit.

### Task 3: Asset page and API

**Files:** Create `app/features/assets/power_alert_routes.py`, `app/templates/assets/_power_on_alert.html`, `app/static/js/asset_power_alert.js`; modify `app/features/assets/__init__.py` (router, version 1.34.0), `app/features/assets/routes.py` (context), `app/templates/assets/detail.html` (nav, section, script), `app/static/css/app.css` (`.asset-alert__*`); test `tests/test_asset_power_alert_routes.py`.

**Interfaces:** `POST /assets/{id}/power-on-alert` (form, redirects to `#power-on-alert`); `GET`, `PUT`, `DELETE /api/assets/{id}/power-on-alert`.

- [ ] Write failing tests: permission and cross-company refusals on all four routes; save, read back and delete; audit entry without contact details; the section renders only for managers; unavailable channels are disabled with a reason, and an already chosen one is still submitted.
- [ ] Implement. The form works without JavaScript (a blank contact row, selects to add people); JavaScript adds and removes rows and warns about unsaved changes.
- [ ] Check in a browser at desktop and phone widths, light and dark. Commit.

### Task 4: Documentation and release note

**Files:** Create `docs/wiki/administration/Asset Power-on Alerts.md`, `changes/<guid>.json` (helper script); modify `docs/wiki/administration/Asset Power History.md` (link) and the spec (signed-in wait).

- [ ] Write, run the related test files, review every SQL statement touched, commit, push and update the pull request.
