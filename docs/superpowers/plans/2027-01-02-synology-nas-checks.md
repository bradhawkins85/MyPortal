# Synology NAS checks Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** A **Synology NAS** RMM check type for low space, hardware health, temperature and DSM updates.

**Architecture:** The agent gains a generic SNMP subtree walk, configured and reported under `snmp_walks`. `app/services/rmm_synology.py` turns the values into volumes, drives and system state and judges one condition, as `rmm_proxmox.py` does. `rmm_checks.py` shares its SNMP connection settings and secrets between both SNMP types.

**Tech Stack:** Go (gosnmp), FastAPI, Jinja2, pytest.

**Spec:** docs/superpowers/specs/2027-01-02-synology-nas-checks-design.md

## Global Constraints

- Check type key `synology`, label `Synology NAS`. Conditions: `space`, `health`, `temperature`, `update`.
- Defaults: 15% free, 60 °C, duration 5 minutes. SNMP v2c and v3 only.
- Config: `snmp_walks: [{checks: [id], host, port, version, <credentials>, roots: [oid]}]`. Report: `snmp_walks: [{checks, host, port, values: [{oid, value}], error}]`.
- Limits: 20 walked devices, 2000 values a device.
- Secrets never reach the browser, logs or error text.

## Review Focus

- A storage pool with 0 bytes free beside a healthy volume: the space check passes.
- Two checks for one NAS, one with a wrong password: each shows its own result.
- A NAS that stops answering part-way through a walk: an error, never "healthy" from half the data.
- Copying details from a check the technician can't edit: refused, with nothing copied.
- A device that answers but isn't a Synology: says so instead of passing.

### Task 1: Agent walk

**Files:** `rmm/internal/client/client.go`, `rmm/internal/checks/{snmp,checks}.go`, `rmm/internal/checks/snmp_walk_test.go`, `rmm/README.md`

**Produces:** `client.SNMPWalkTarget`, `client.SNMPWalkResult`, `checks.WalkSNMP(ctx, client.SNMPWalkTarget) client.SNMPWalkResult`

- [ ] Test against a local UDP agent: values under each root and nothing beside it, a silent device, one that stops part-way, one that answers with an error, and the value limit
- [ ] Implement, run `go vet ./... && go test ./...`, commit

### Task 2: Judging a NAS

**Files:** `app/services/rmm_synology.py`, `tests/test_rmm_synology_checks.py`

**Produces:** `CONDITIONS`, `roots(condition) -> list[str]`, `parse(values) -> dict`, `volume_results(settings, nas) -> list[dict]`, `evaluate(settings, item) -> tuple[bool, str] | None`, `describe(host, settings) -> str`

- [ ] Test each condition, pools left out, a missing named volume, a non-Synology device and an unanswered poll
- [ ] Implement, commit

### Task 3: The check type

**Files:** `app/services/rmm_checks.py`, `app/features/rmm/check_routes.py`, `app/features/rmm/__init__.py`, `tests/test_rmm_synology_checks.py`

- [ ] Test parsing, override keys, grouped config, results matched by check ID, volume rows, scope rule and copied details
- [ ] Implement, run the `test_rmm_*check*` tests, commit

### Task 4: Form, docs and change log

**Files:** `app/templates/rmm/{_check_form,_macros,checks}.html`, `app/static/js/rmm_checks.js`, `docs/wiki/administration/RMM Checks.md`, `changes/`

- [ ] Test that the page renders the type and its errors, then implement
- [ ] Drive it in a browser: switch types, pick what to watch, copy details, save
- [ ] Full test suite, review, pull request, merge when green, release
