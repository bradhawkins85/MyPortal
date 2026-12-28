# Email Domain Security Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A page that checks each of the selected company's email domains and gives the records to publish.

**Architecture:** A pure rules module turns DNS answers into results and records. A service gathers the answers (DNS over HTTPS, policy file, Microsoft 365, DMARC reports) and stores them. A new `email_security` feature pack serves the page and API.

**Tech Stack:** FastAPI, httpx, cryptography, Jinja2, existing SQL layer. No new dependencies.

**Spec:** `docs/superpowers/specs/2026-12-28-email-domain-security-design.md`

## Global Constraints

- Statuses: `pass`, `warning`, `fail`, `unknown`, `na`. Worst first: fail, warning, unknown, pass.
- Literal SQL with bound values; results always filtered by company.
- `.scf-*`, `.status`, `stat-strip` styles and design tokens; works without JavaScript.

## Review Focus

- A DNS timeout must be *Couldn't check*, never *Fail*.
- A mailbox or domain in the policy URL that resolves to a private address must not be fetched.
- An SPF include loop must end.
- A TXT value split into several strings must be joined before parsing.
- Another company's domain must return 404.

### Task 1: Rules — `app/services/email_security_rules.py`, `tests/test_email_security_rules.py`

**Produces:** `Answer(status, values)`, `check_mx`, `check_spf`, `check_dkim`, `check_dmarc`, `check_mta_sts`, `check_tls_rpt`, `overall(checks)`, `parse_sts_policy(text)`; every check returns `{key, status, label, summary, details, found, records}`.

- [ ] Write tests for each row of the spec's table, record suggestions, and joined TXT strings
- [ ] Run them (fail), implement, run them (pass), commit

### Task 2: Gathering and storage — `app/services/email_security.py`, `app/repositories/email_security.py`, `migrations/686_email_domain_checks.sql`, scheduler job

**Produces:** `resolve(client, name, rtype) -> Answer`, `fetch_policy(domain, addresses) -> PolicyFetch`, `check_domain(company_id, domain, context)`, `check_company(company_id, domains=None)`, `run_daily()`, `list_domains(company_id)`.

- [ ] Write tests: SERVFAIL and timeout are errors, private address refused, SPF loop ends, one failing domain does not stop the others, removed domains are pruned
- [ ] Run them (fail), implement, run them (pass), commit

### Task 3: Page, API and permission — `app/features/email_security/`, `app/templates/email_security/`, CSS, JS, menu, docs, change log

- [ ] Write tests: read versus write access, other company's domain is 404, page renders each state, download headers, sidebar and permission entries
- [ ] Run them (fail), implement, run them (pass)
- [ ] View the page in a browser on desktop and phone sizes, commit
