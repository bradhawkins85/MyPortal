# Fail2ban UniFi Gateway Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Keep address lists on a UniFi Cloud Gateway in step with every Fail2ban jail.

**Changed while building:** address rules and the on/off switch moved to `.env` so the web UI can't unblock, and blocking from the page (addresses, ranges, ISPs) was added. Where this plan differs, the spec is right.

**Architecture:** The existing root snapshot reports all jails. A pure planner turns bans, rules and kept addresses into two lists; a small API client reads and replaces the gateway lists; a one-minute singleton job in the `fail2ban` pack ties them together.

**Tech Stack:** FastAPI, httpx, Jinja, MySQL/SQLite.

**Spec:** `docs/superpowers/specs/2027-01-01-fail2ban-unifi-gateway-design.md`

## Global Constraints

- MyPortal never creates or edits firewall rules; it replaces only the two named lists.
- No removal from the gateway without a current, healthy snapshot.
- All SQL is literal with bound values; the API key never reaches a log, page or error.

## Review Focus

- A whole jail failing to report must not unblock its addresses.
- A gateway that reformats IPv6 must not cause a write every minute.
- Turning the feature off while the gateway is unreachable must still clear it later.
- A range containing an office address must not be sent.
- A kept address that becomes a known client must be released.

### Task 1: Snapshot every jail
Files: `scripts/fail2ban_snapshot.py`, `app/features/fail2ban/service.py`, their tests.
- [ ] `DEFAULT_JAIL_PREFIX = ""`; test all jails are reported and the prefix still narrows.
- [ ] The "reads a different file" check applies only to `EXPECTED_JAILS`; test with `sshd`.

### Task 2: Storage and settings
Files: `migrations/701_fail2ban_gateway.sql`, `app/repositories/fail2ban_gateway.py`, `app/core/config.py`, `.env.example`.
- Tables `fail2ban_gateway_state` (one row), `fail2ban_gateway_rules` (`never_block` / `auto_unblock`), `fail2ban_gateway_kept`.
- [ ] Repository round trip on SQLite.

### Task 3: Planner — `app/features/fail2ban/gateway_plan.py`
- Produces `build_plan(bans, *, kept, never_block, max_entries) -> Plan(ipv4, ipv6, skipped)`, `parse_keep(value) -> KeepPolicy`.
- [ ] Tests for private, never-block overlap, wide ranges, duplicates, covered addresses, cap order.

### Task 4: API client — `app/features/fail2ban/unifi_firewall.py`
- Produces `GatewayConfig`, `UnifiFirewallClient.find_site/find_list/replace_list`, `GatewayError`.
- [ ] Tests with `httpx.MockTransport`: paging, header, body, each error, key never in the message.

### Task 5: Sync and job — `app/features/fail2ban/gateway.py`
- Produces `sync()`, `test_connection()`, `view()`, `gateway_job()`.
- [ ] Tests for every Review Focus line plus hold conditions.

### Task 6: Hourly release — `app/features/fail2ban/release.py`, `scripts/fail2ban_snapshot.py`
- Produces `request_release() -> dict | None`, `release_job()`; script `read_release_request(path, now)`, `apply_release(run, snapshot, request)`.
- [ ] Tests: manual jail untouched, symlink / stale / repeated / malformed request ignored, old reports not released.

### Task 7: Page, routes, docs, change log
- [ ] Gateway section, customer column on *Blocked now*, routes with audit, wiki guide, change log entry, screenshots.
