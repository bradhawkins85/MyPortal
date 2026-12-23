# Scheduled Out-of-Office Replies Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let technicians queue out-of-office replies that MyPortal sends to Microsoft 365 when each one starts.

**Architecture:** Two tables (reply + one row per person) behind a repository; `app/services/m365_oof_schedules.py` owns create/edit/cancel/retry and the due runner, reusing the batched Graph writes in `m365_out_of_office.py`. A shared one-minute scheduler job calls the runner. The existing page and editor gain a "when to set it" choice and an upcoming list.

**Tech Stack:** FastAPI, async `db`, Jinja2, vanilla JS, pytest-asyncio.

**Spec:** `docs/superpowers/specs/2026-12-23-scheduled-out-of-office-design.md`

## Global Constraints
- Permission `menu.m365.out_of_office` (write for changes); every query filtered by `company_id`.
- Naive-UTC in the database, aware UTC in Python, viewer's zone in the browser.
- Literal SQL with bound `%s` parameters.
- Retry delays 1, 5, 15, 30, 60 minutes, then `failed`.
- Never put message text in audit entries.

## Review Focus
- Two replies due at once after downtime: only the latest start is sent.
- A retry of an older reply after a newer one was sent must not overwrite it.
- Technician uses *Set now* to fix a failed switch-over: the retry must not undo it.
- A mailbox removed since scheduling fails alone; the others still switch.
- Another company's schedule id returns not found.

### Task 1: Storage
**Files:** Create `migrations/<next>_m365_oof_schedules.sql`, `app/repositories/m365_oof_schedules.py`; Test `tests/test_m365_oof_schedules.py` (against `migration_schema.connect()`).
**Produces:** `create`, `update`, `get(company_id, id)`, `list_open(company_id)`, `list_due(now)`, `latest_started(company_id, mailboxes, now)`, `mark(schedule_id, mailbox, status, ...)`, `cancel`, `retry`, `supersede_started`, `cancel_for_mailbox`.
- [ ] Failing repository tests: create/get round trip, company scoping, due selection respects `next_attempt_at`.
- [ ] Migration and repository; tests pass; commit.

### Task 2: Scheduling rules and the runner
**Files:** Create `app/services/m365_oof_schedules.py`; Modify `app/schemas/m365_out_of_office.py`, `app/services/m365_out_of_office.py`, `app/core/notifications.py`, `app/services/scheduler.py`, `app/services/staff_onboarding_workflows.py`; Test as above.
**Produces:** `create_schedule`, `update_schedule`, `cancel_schedule`, `retry_schedule`, `list_schedules`, `process_due(now=None) -> dict[str, int]`, `cancel_for_mailbox`.
- [ ] Failing tests for every Review Focus line, plus: start in the past rejected, edit after start rejected, retry then failed then notified once, ended reply is `missed`, offboarding cancels.
- [ ] Implement; tests pass; commit.

### Task 3: API and page routes
**Files:** Modify `app/features/m365_admin/api_routes.py`, `routes.py`, `__init__.py` (version 1.10.0); Test `tests/test_m365_oof_schedule_routes.py`.
**Produces:** `GET/POST /m365/out-of-office/api/scheduled`, `GET/PUT/DELETE …/{id}`, `POST …/{id}/retry`; page form field `mode=now|later`, `schedule_id`; `POST /m365/out-of-office/scheduled/{id}/cancel|retry`.
- [ ] Failing route tests (permission, 404, create, retry); implement; commit.

### Task 4: Page and editor
**Files:** Modify `app/templates/m365/out_of_office.html`, `app/static/js/m365_out_of_office.js`, `app/static/css/app.css`.
- [ ] Choice cards *Set now* / *Schedule for later*; overlap notes; upcoming list with Edit, Duplicate, Cancel, Retry; "Next:" chip.
- [ ] Drive the page in Chromium at desktop and phone widths; commit.

### Task 5: Docs and change log
- [ ] `docs/wiki/m365/Out of Office.md`, change log entry, SQL review of touched files, related tests; push and open the PR.
