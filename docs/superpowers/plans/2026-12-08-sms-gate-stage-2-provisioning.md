# SMS Gate Stage 2: Provisioning Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** MyPortal's bare-metal and Docker installers install, configure, run and upgrade a private SMS Gate server (API, worker, web dashboard) next to MyPortal, generate every SMS secret once, and give the owner what they need to connect the phone.

**Architecture:** A new `scripts/provision_sms_gate.sh ENV_FILE`, modelled line-for-line on `scripts/provision_gitea.sh` (env file parsed as data, idempotent, "changed" markers drive restarts), installs the pinned goreleaser release binaries as three systemd units on localhost with their own `sms_gate` database. `upgrade.sh` runs it from the target revision exactly like Gitea; nginx exposes only the phone's API path. `myportal-docker.sh` gains `sms-gate`, `sms-gate-worker` and `sms-gate-dashboard` services in a `local-sms-gate` profile, mirroring its Gitea functions. A small health service lets MyPortal report whether the server and phone are connected.

**Tech Stack:** Bash, embedded `python3` helpers (stdlib only), systemd, nginx, MariaDB `file_key_management`, Docker Compose, FastAPI/httpx, pytest.

**Spec:** `docs/superpowers/specs/2026-12-08-sms-gate-two-way-messaging-design.md` — sections 1, 2, 3, 9 ("SMS Gate database"), 10, "Verified against SMS Gate source". Stage 1 plan: `docs/superpowers/plans/2026-12-08-sms-gate-stage-1-messaging-core.md`.

**This is stage 2 of 4.** Stage 3: ticket reply box + removing the "Enable SMS" checkbox. Stage 4: SMS inbox page (its connection banner consumes Task 5's health service).

## Global Constraints

- Follow `.github/agents.md`; shell scripts follow `provision_gitea.sh` conventions: `set -euo pipefail`, functions sourceable for tests (`if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then main "$@"; fi`), env file read with the python `env_value` parser and written only with `env_default` (fill when missing/empty, **never overwrite**), credentials to `curl`/`mariadb` on stdin or a 0600 `--defaults-extra-file`, never in argv.
- **Direct connection only:** never use the SMS Gate cloud. Server: `GATEWAY__MODE=private`, `GATEWAY__UPSTREAM_URL=http://127.0.0.1:9/upstream/v1` (unroutable). Dashboard: `GATEWAY__URL` points at the local server. No script, unit or config may contain `api.sms-gate.app` (tested).
- **No secret on stdout/stderr:** upgrade runs under cron and its output is logged. Tokens, passphrases and passwords go only to root-only files; scripts print the file path.
- Pinned releases (from the release `checksums.txt` files, fetched 2026-12-08):
  - server `1.54.0`: `server_Linux_x86_64.tar.gz` `1168a698a8309f90e2cf04f0fda890fe73a27de61f3bc718d90f32cb9d34dcbb`, `server_Linux_arm64.tar.gz` `c0537302384d640a4e555ca409514311152f3076f11b67432f4a162f69199bd2`; archive member `server`. URL `https://github.com/android-sms-gateway/server/releases/download/v1.54.0/<asset>`.
  - dashboard `0.7.1`: `web-dashboard_Linux_x86_64.tar.gz` `874f4035152f136d46628312fc9ecd6f0d9a4a693f1cb88c0d44e39841bcbb2f`, `web-dashboard_Linux_arm64.tar.gz` `779c13915894fb168e1ecb9746d847e6f7ca5c2c4c115385683fc0aea4c6f7dc`; archive member `web-dashboard`. URL `https://github.com/android-sms-gateway/web-dashboard/releases/download/v0.7.1/<asset>`.
  - Docker images: `ghcr.io/android-sms-gateway/server:v1.54.0`, `ghcr.io/android-sms-gateway/web-dashboard:v0.7.1`.
- Bare-metal layout: binaries `/usr/local/bin/sms-gateway`, `/usr/local/bin/sms-gate-dashboard`; account `smsgate`; `/etc/sms-gate/` (root:smsgate 0750) holding `config.yml` (0640), `secrets.env` (root 0600), `phone-setup` (root 0600); data `/var/lib/sms-gate` (smsgate 0750) with `server.version`/`dashboard.version` markers; units `sms-gate.service` (API, `127.0.0.1:3100`, `ExecStartPre=/usr/local/bin/sms-gateway db:migrate up`), `sms-gate-worker.service` (`sms-gateway worker`, `HTTP__LISTEN=127.0.0.1:3101`), `sms-gate-dashboard.service` (`127.0.0.1:3102`). Every path overridable by a `MYPORTAL_SMS_GATE_*` variable for tests, as Gitea does.
- Server retention (worker): `TASKS__MESSAGES_CLEANUP__INTERVAL=1h`, `TASKS__MESSAGES_CLEANUP__MAX_AGE=24h`, `TASKS__INBOX_CLEANUP__INTERVAL=1h`, `TASKS__INBOX_CLEANUP__MAX_AGE=24h`, `TASKS__MESSAGES_HASHING__INTERVAL=1h`. Server: `HTTP__PROXIES=127.0.0.1`, `HTTP__API__PATH=/sms-gate/api`, `HTTP__OPENAPI__ENABLED=false`, `DATABASE__TIMEZONE=UTC`.
- nginx exposes **only** `/sms-gate/api/mobile/v1/` (what the phone calls, including its SSE stream); everything else under `/sms-gate/` returns 404. The 3rd-party API stays on localhost / the Compose network.
- MyPortal env settings written (only when empty): always — `SMS_ENCRYPTION_KEYS=k1:<b64 32 bytes>` + `SMS_ENCRYPTION_ACTIVE_KEY_ID=k1` (only when **both** are empty), `SMS_FINGERPRINT_KEY=<b64 32 bytes>`, `SMS_GATE_WEBHOOK_SIGNING_KEY=<token_urlsafe(32)>`; when managed — `SMS_GATE_URL` (`http://127.0.0.1:3100` bare metal, `http://sms-gate:3000` Docker), `SMS_GATE_PUBLIC_URL=<PORTAL_URL scheme://host[:port]>/sms-gate`, `SMS_GATE_E2E_PASSPHRASE=<phone code>`. `SMS_GATE_USERNAME`/`SMS_GATE_PASSWORD` stay owner-entered (no API creates accounts).
- Phone code format (private token and passphrase, typed on a phone): 6 groups of 5 from `abcdefghjkmnpqrstuvwxyz23456789`, joined by `-`; regex `^[a-hjkmnp-z2-9]{5}(-[a-hjkmnp-z2-9]{5}){5}$`.
- Opt-out: `SMS_GATE_PROVISION=false|0|no|off`, or `SMS_GATE_URL` set to anything but the managed URL. Development installs default to `SMS_GATE_PROVISION=false`.
- A provisioning failure never blocks a MyPortal install/upgrade: warn and let the next upgrade retry (Gitea's contract).
- No MyPortal SQL migration is needed (no schema change). Change log via `/changelog-entry` (Feature). Bump `sms_gateway` `PACK.version` 1.1.1 → **1.2.0**.

## Review Focus

1. **Re-running on a configured host** (keys, signing key, passphrase, DB password, quoted values, `SMS_ENCRYPTION_KEYS` set but `SMS_ENCRYPTION_ACTIVE_KEY_ID` empty) → nothing is regenerated or overwritten; the half-configured key ring is warned about, not "fixed". Tests in Task 1.
2. **`PORTAL_URL` empty or `http://`** → the phone rejects non-HTTPS webhook URLs (app `WebHooksService.replace`: "url must start with https:// or http://127.0.0.1"), so provisioning warns and the health check lists it as a problem. Tests in Tasks 1 and 5.
3. **Download or checksum failure on an upgrade of a working install** → old binaries, units and data untouched, services keep running, exit non-zero with a warning; on a fresh install nothing is half-installed. Tests in Task 2.
4. **Remote MyPortal database whose account cannot create the `sms_gate` user** → clean skip with the exact variables to set; no units installed, no config written. Test in Task 2.
5. **MariaDB will not restart with the encryption config** → config removed, MariaDB restarted without it, warning printed, provisioning continues on E2E + 24 h retention. Test in Task 2 (bare metal) and Task 4 (Docker).

---

### Task 1: `provision_sms_gate.sh` — settings, secrets and decisions

**Files:**
- Create: `scripts/provision_sms_gate.sh` (header comment like Gitea's; this task adds the helpers and a `main` that stops after the skip check)
- Test: `tests/test_provision_sms_gate_script.py` (same `run()`/`env_file()` helpers as `tests/test_provision_gitea_script.py`)

**Interfaces:**
- Produces (shell functions, all sourceable):
  - `env_value KEY`, `env_default KEY VALUE [REPLACE]` — copied verbatim from `provision_gitea.sh`.
  - `secret_value FILE KEY`, `secret_default FILE KEY VALUE` — same semantics on `/etc/sms-gate/secrets.env` (`SMS_GATE_SECRETS`), creating it `umask 077`, mode 0600.
  - `phone_code` → prints a code matching the phone-code regex (python `secrets.choice`).
  - `b64_key` → base64 of 32 random bytes.
  - `managed_sms_gate` → status 0 when provisioning applies (`SMS_GATE_PROVISION` not false-like and `SMS_GATE_URL` empty or `http://127.0.0.1:3100[/]`).
  - `ensure_myportal_sms_keys` → fills the "always" settings from Global Constraints; prints `Warning: … SMS_ENCRYPTION_KEYS and SMS_ENCRYPTION_ACTIVE_KEY_ID …` when exactly one is set.
  - `portal_origin` → `scheme://host[:port]` of `PORTAL_URL` (quotes stripped), else `http://$(hostname -f)`.
  - `public_url` → `$(portal_origin)/sms-gate`; `phone_server_address` → `$(public_url)/api/mobile/v1`.
  - `warn_unless_https` → prints a warning naming `PORTAL_URL` when `portal_origin` is not `https://`.
  - `database_mode` → prints `supplied` (`SMS_GATE_DATABASE_HOST` set), `sqlite` (`DB_HOST`, `DB_USER`, `DB_NAME` all empty), `local` (`DB_HOST` is `localhost|127.0.0.1|::1`) or `remote`.
  - `cache_url` → when `REDIS_URL` host is `127.0.0.1|localhost`, the same URL with its path replaced by `/3` (auth and port kept); else `memory://`.
  - `ensure_gateway_settings` → when managed: `env_default` `SMS_GATE_URL`, `SMS_GATE_PUBLIC_URL`, `SMS_GATE_E2E_PASSPHRASE`; private token = `SMS_GATE_PRIVATE_TOKEN` from the env file if set, else `secret_default "$SMS_GATE_SECRETS" SMS_GATE_PRIVATE_TOKEN "$(phone_code)"`; `secret_default` `SMS_GATE_JWT_SECRET` (token_urlsafe 48) and `SMS_GATE_DB_PASSWORD` (token_urlsafe 32).
  - `private_token` → `SMS_GATE_PRIVATE_TOKEN` from the env file if set, else from the secrets file.
  - `main ENV_FILE` (this task): `ensure_myportal_sms_keys`; if not `managed_sms_gate` print `SMS Gate provisioning skipped: SMS_GATE_PROVISION is disabled or SMS_GATE_URL points to another server.` and exit 0; if `database_mode` is `sqlite` print `SMS Gate needs MySQL or MariaDB; MyPortal uses SQLite, so SMS Gate was not installed.` and exit 0. (Task 2 extends `main`.)

- [ ] **Step 1: Write failing tests** in `tests/test_provision_sms_gate_script.py`:
  - `test_only_a_local_or_unset_sms_gate_is_managed` — parametrized like Gitea's: `""`, `"SMS_GATE_URL=\n"`, `"SMS_GATE_URL=http://127.0.0.1:3100/\n"` → managed; `"SMS_GATE_PROVISION=false\n"`, `'export SMS_GATE_PROVISION="off"\n'`, `"SMS_GATE_URL=https://sms.example.com\n"` → not.
  - `test_myportal_keys_are_generated_once` — empty env file → after `ensure_myportal_sms_keys` the file has `SMS_ENCRYPTION_KEYS=k1:<b64>` where `base64.b64decode(value[3:])` is 32 bytes, `SMS_ENCRYPTION_ACTIVE_KEY_ID=k1`, a 32-byte `SMS_FINGERPRINT_KEY`, a non-empty `SMS_GATE_WEBHOOK_SIGNING_KEY`; a second run leaves the file byte-identical; mode stays 0640.
  - `test_existing_keys_are_never_overwritten` — file with `SMS_ENCRYPTION_KEYS="old:AAAA"` and `SMS_ENCRYPTION_ACTIVE_KEY_ID=` → unchanged lines, no active id invented, stderr contains `SMS_ENCRYPTION_ACTIVE_KEY_ID`.
  - `test_keys_are_generated_even_when_provisioning_is_off` — `SMS_GATE_PROVISION=false`: `bash scripts/provision_sms_gate.sh FILE` exits 0, stderr has `SMS Gate provisioning skipped`, file now has `SMS_FINGERPRINT_KEY=` with a value and no `SMS_GATE_URL=` line.
  - `test_phone_code_format` — ten calls all match the regex and are distinct.
  - `test_public_url_follows_the_portal_address` — `https://portal.example.com/app` → `https://portal.example.com/sms-gate`; `'"https://p.example.com:8443/"'` → `https://p.example.com:8443/sms-gate`; empty with stubbed `hostname` → `http://myhost/sms-gate`; `phone_server_address` for the first → `https://portal.example.com/sms-gate/api/mobile/v1`.
  - `test_http_portal_url_is_warned_about` — `PORTAL_URL=http://portal` → stderr of `warn_unless_https` contains `https`; `https://portal` → empty stderr.
  - `test_database_mode` — parametrized: `SMS_GATE_DATABASE_HOST=db2` → `supplied`; empty file → `sqlite`; `DB_HOST=localhost\nDB_USER=u\nDB_NAME=n` → `local`; `DB_HOST=10.0.0.5\nDB_USER=u\nDB_NAME=n` → `remote`.
  - `test_sqlite_host_skips_with_a_message` — empty env: script exits 0, stderr contains `needs MySQL or MariaDB`.
  - `test_cache_url` — `redis://127.0.0.1:6379/0` → `redis://127.0.0.1:6379/3`; `redis://:pw@localhost:6380` → `redis://:pw@localhost:6380/3`; `redis://cache.example:6379/0` → `memory://`; empty → `memory://`.
  - `test_gateway_settings_fill_only_missing_values` — env `PORTAL_URL=https://portal.example.com\nSMS_GATE_E2E_PASSPHRASE=keep\n`, `SMS_GATE_SECRETS` in tmp: after `ensure_gateway_settings` env has `SMS_GATE_URL=http://127.0.0.1:3100`, `SMS_GATE_PUBLIC_URL=https://portal.example.com/sms-gate`, `SMS_GATE_E2E_PASSPHRASE=keep`, **no** `SMS_GATE_PRIVATE_TOKEN` line; secrets file mode 0600 with a phone-code `SMS_GATE_PRIVATE_TOKEN`, `SMS_GATE_JWT_SECRET`, `SMS_GATE_DB_PASSWORD`; second run changes neither file; stdout+stderr contain none of the secret values.
  - `test_operator_private_token_is_used` — env `SMS_GATE_PRIVATE_TOKEN=mine` → secrets file has no `SMS_GATE_PRIVATE_TOKEN` line and `private_token` prints `mine`.
- [ ] **Step 2: Run** `pytest tests/test_provision_sms_gate_script.py -q` — FAIL (script missing).
- [ ] **Step 3: Implement** the functions above in `scripts/provision_sms_gate.sh` (`chmod +x`).
- [ ] **Step 4: Run** `pytest tests/test_provision_sms_gate_script.py -q` and `bash -n scripts/provision_sms_gate.sh` — PASS.
- [ ] **Step 5: Commit** `git add scripts/provision_sms_gate.sh tests/test_provision_sms_gate_script.py && git commit -m "Add SMS Gate provisioning settings and secret generation"`

### Task 2: `provision_sms_gate.sh` — install, database, encryption, units

**Files:**
- Modify: `scripts/provision_sms_gate.sh`
- Test: `tests/test_provision_sms_gate_script.py`

**Interfaces:**
- Consumes: Task 1 helpers.
- Produces:
  - `sms_gate_arch` → `x86_64` or `arm64` from `uname -m` (`x86_64|amd64`, `aarch64|arm64`), else status 1.
  - `install_release NAME` (`NAME` = `server` | `dashboard`) → downloads the asset for the pinned version (`MYPORTAL_SMS_GATE_VERSION`/`MYPORTAL_SMS_GATE_DASHBOARD_VERSION`, base URLs `MYPORTAL_SMS_GATE_DOWNLOAD_URL`/`MYPORTAL_SMS_GATE_DASHBOARD_DOWNLOAD_URL`) into a `mktemp -d`, checks sha256 against the pinned table (`declare -A`, key `<version>/<arch>`; a version not in the table needs `MYPORTAL_SMS_GATE_SHA256` / `MYPORTAL_SMS_GATE_DASHBOARD_SHA256`, else refuse with "no pinned checksum"), extracts only the member (`server` / `web-dashboard`), `install -m 0755` to the target, writes `<home>/<name>.version`. Any failure: warn, remove the temp dir, return 1, target untouched.
  - `installed_version NAME` → contents of the marker, empty when absent or the binary is missing.
  - `ensure_account` → `smsgate` system user, directories and modes from Global Constraints.
  - `ensure_database MODE` → `local`: SQL on stdin to `mariadb --protocol=socket` (python-built like `provision_mysql.sh`: `CREATE DATABASE IF NOT EXISTS sms_gate CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci`; for hosts `localhost` and `127.0.0.1`: `CREATE USER IF NOT EXISTS`, `ALTER USER … IDENTIFIED BY`, `GRANT ALL PRIVILEGES ON sms_gate.*`). `remote`: same statements for host `%` through `mariadb --defaults-extra-file=<0600 temp with MyPortal's DB_USER/DB_PASSWORD/DB_HOST/DB_PORT>`; on failure print `SMS Gate needs its own database on ${DB_HOST}; MyPortal's database account cannot create it. Set SMS_GATE_DATABASE_HOST, SMS_GATE_DATABASE_PORT, SMS_GATE_DATABASE_NAME, SMS_GATE_DATABASE_USER and SMS_GATE_DATABASE_PASSWORD in ENV_FILE, then upgrade again.` and return 2. `supplied`: no-op. Prints the connection as `host port name user` (password read separately by `database_password MODE`).
  - `render_config MODE` → writes `config.yml` (python: every scalar emitted with `json.dumps`, which is valid YAML) with `database.*`, `gateway.mode: private`, `gateway.private_token`, `gateway.upstream_url: http://127.0.0.1:9/upstream/v1`, `http.listen: 127.0.0.1:3100`, `http.proxies: ["127.0.0.1"]`, `http.api.host: <host of PORTAL_URL>`, `http.api.path: /sms-gate/api`, `http.openapi.enabled: false`, `jwt.secret`, `cache.url`/`pubsub.url` = `cache_url`, and the `tasks:` retention block from Global Constraints. Compare-and-replace (temp file, `cmp -s`), `chown root:smsgate`, 0640; prints `changed` only when replaced.
  - `write_units` → the three units (dashboard: `Environment=HTTP__ADDRESS=127.0.0.1:3102 GATEWAY__URL=http://127.0.0.1:3100/api/3rdparty/v1 WEBHOOKS__URL=http://127.0.0.1:3102/api/webhooks/callback HTTP__OPENAPI__ENABLED=false CACHE__URL=memory://`; server and worker: `Environment=CONFIG_PATH=/etc/sms-gate/config.yml`, worker adds `HTTP__LISTEN=127.0.0.1:3101`); all `User=smsgate`, `Restart=always`, `NoNewPrivileges=true`, `PrivateTmp=true`, `ProtectSystem=strict`, `ReadWritePaths=/var/lib/sms-gate`, `WorkingDirectory=/var/lib/sms-gate`; compare-and-replace each; prints `changed` if any changed.
  - `wait_for_sms_gate` → polls `http://127.0.0.1:3100/health/ready` up to 90 s.
  - `ensure_mariadb_encryption` (local mode only) → keyfile `/etc/mysql/encryption/keyfile` created once as `1;<64 hex>` (dir 0500, file 0400, both `mysql:mysql` — mysqld reads it as `mysql`); conf `/etc/mysql/mariadb.conf.d/60-myportal-encryption.cnf` with `[mariadb]`, `plugin_load_add = file_key_management`, `file_key_management_filename = /etc/mysql/encryption/keyfile`, `innodb_encrypt_log = ON`, `innodb_encrypt_temporary_tables = ON`, `encrypt_tmp_files = ON`. When the conf was written or changed: `systemctl restart mariadb`; if that fails, delete the conf, restart again, warn `MariaDB did not start with encryption at rest; SMS Gate relies on end-to-end encryption and 24-hour retention.` and return 1. Prints `changed` on a successful change.
  - `encrypt_sms_gate_tables` → `SELECT TABLE_NAME FROM information_schema.TABLES WHERE TABLE_SCHEMA = 'sms_gate' AND ENGINE = 'InnoDB' AND CREATE_OPTIONS NOT LIKE '%ENCRYPTED%=YES%'`, each name validated `^[A-Za-z0-9_]+$` (others skipped with a warning), then ``ALTER TABLE `sms_gate`.`<name>` ENCRYPTED=YES``. Skipped with a warning unless `file_key_management` is `ACTIVE` in `information_schema.PLUGINS`.
  - `warn_if_push_relay_used` → local/remote mode: `SELECT COUNT(*) FROM sms_gate.devices WHERE push_token IS NOT NULL`; > 0 warns `A phone registered a push token; set its notification channel to "SSE only" so SMS Gate never uses the cloud relay.`
  - `write_phone_setup` → `/etc/sms-gate/phone-setup` (root 0600): `server_address=$(phone_server_address)`, `private_token=…`, `encryption_passphrase=…`, `dashboard=ssh -L 3102:127.0.0.1:3102 <host>, then open http://127.0.0.1:3102/`; prints `Phone setup details for SMS Gate: /etc/sms-gate/phone-setup (root only).`
  - Full `main`: after Task 1's checks — require systemd (as Gitea); `ensure_gateway_settings`; `warn_unless_https`; for each of server/dashboard install when `installed_version` ≠ pinned (failure with nothing installed → exit 1; with an older one installed → "keeping SMS Gate <v>" and continue); `ensure_account`; `ensure_database` (status 2 → exit 0 after its message); encryption in local mode (failure is a warning only); `render_config`, `write_units`; `systemctl daemon-reload`; restart the three units when anything printed `changed`, else `enable --now`; `wait_for_sms_gate` or warn with `journalctl -u sms-gate` and exit 1; `encrypt_sms_gate_tables`; `warn_if_push_relay_used`; `write_phone_setup`.

- [ ] **Step 1: Write failing tests** (stub `curl`, `systemctl`, `mariadb`, `useradd`, `install`-sensitive paths via `MYPORTAL_SMS_GATE_*` overrides, as Gitea's tests do; build fake archives with `tarfile` in the test):
  - `test_release_is_installed_when_its_checksum_matches` — fake `curl` serves a tar.gz containing `server`; `MYPORTAL_SMS_GATE_VERSION=9.9.9` + `MYPORTAL_SMS_GATE_SHA256=<digest>`; after `install_release server` the target is executable with the member's bytes, `installed_version server` prints `9.9.9`, the called URL ends `/v9.9.9/server_Linux_x86_64.tar.gz`.
  - `test_pinned_checksums_cover_both_architectures` — sourcing the script, the table has keys `1.54.0/x86_64`, `1.54.0/arm64` (server) and `0.7.1/x86_64`, `0.7.1/arm64` (dashboard) with the exact digests from Global Constraints.
  - `test_checksum_mismatch_keeps_the_installed_binary` — existing target with content `old` and marker `1.0.0`; bad digest → status ≠ 0, target still `old`, marker `1.0.0`, stderr contains `checksum`.
  - `test_unpinned_version_without_checksum_is_refused` — `MYPORTAL_SMS_GATE_VERSION=9.9.9` without a checksum → status ≠ 0, `curl` never called, stderr `no pinned checksum`.
  - `test_failed_upgrade_download_leaves_services_running` — run `main` with installed markers at an old version, `curl` failing, stubbed `systemctl` logging calls → stderr `keeping SMS Gate`, no `stop`/`disable` in the systemctl log.
  - `test_local_database_sql_goes_on_stdin` — stub `mariadb` records argv and stdin; argv has `--protocol=socket` and no password; stdin has `CREATE DATABASE IF NOT EXISTS \`sms_gate\``, `'sms_gate'@'localhost'`, `'sms_gate'@'127.0.0.1'`, and the password from the secrets file, with a `'` in the password doubled.
  - `test_remote_database_without_privileges_skips_cleanly` — `DB_HOST=10.0.0.5` and a failing stub `mariadb` → `main` exits 0, stderr names all five `SMS_GATE_DATABASE_*` variables, no unit file and no `config.yml` written, no password in argv.
  - `test_config_disables_the_cloud_relay_and_sets_retention` — after `render_config local` the text contains `"private"`, `"http://127.0.0.1:9/upstream/v1"`, `"127.0.0.1:3100"`, `"/sms-gate/api"`, `"24h"` under `messages_cleanup` and `inbox_cleanup`; mode 0640; second call prints nothing; no file under `scripts/` or `deploy/` contains `api.sms-gate.app` (grep the repo paths in the test).
  - `test_units_run_the_api_worker_and_dashboard_on_localhost` — after `write_units` the three files exist; API has `ExecStartPre=` with `db:migrate up`; worker has `HTTP__LISTEN=127.0.0.1:3101` and `ExecStart=… worker`; dashboard has `HTTP__ADDRESS=127.0.0.1:3102` and `GATEWAY__URL=http://127.0.0.1:3100/api/3rdparty/v1`; all have `User=smsgate`; rerun prints nothing.
  - `test_encryption_config_rolls_back_when_mariadb_will_not_start` — stub `systemctl` fails the first `restart mariadb` and succeeds the second → conf file gone, status 1, stderr contains `end-to-end encryption`; keyfile mode 0400 with one `1;` + 64-hex line.
  - `test_encryption_config_unchanged_means_no_restart` — conf already identical → no `restart mariadb` call.
  - `test_tables_are_encrypted_by_name_only` — stub `mariadb` answers `ACTIVE` then `devices\nmessages\nbad-name` → stdin of the next call has ``ALTER TABLE `sms_gate`.`devices` ENCRYPTED=YES`` and `messages`, not `bad-name`; stderr warns about `bad-name`.
  - `test_phone_setup_is_root_only_and_never_printed` — after `write_phone_setup` file mode 0600 with `server_address=https://portal.example.com/sms-gate/api/mobile/v1`; stdout+stderr contain the path and neither the token nor the passphrase.
  - `test_push_token_warning` — stub count `1` → stderr contains `SSE only`; `0` → nothing.
- [ ] **Step 2: Run** `pytest tests/test_provision_sms_gate_script.py -q` — new tests FAIL.
- [ ] **Step 3: Implement** the functions and the full `main`.
- [ ] **Step 4: Run** `pytest tests/test_provision_sms_gate_script.py -q` and `bash -n scripts/provision_sms_gate.sh` — PASS. Review every SQL string in the script: identifiers only from constants or the validated table-name regex, values only through the python `sql_string` quoting, nothing in argv.
- [ ] **Step 5: Commit** `git commit -am "Install and upgrade the SMS Gate server, worker and dashboard on bare metal"` (include the test file).

### Task 3: Bare-metal wiring — upgrade, installer, nginx, settings, wizard

**Files:**
- Modify: `scripts/upgrade.sh` (new `provision_sms_gate_for_revision` beside `provision_gitea_for_revision` ~1176; call after the Gitea call ~1422, **before** `redis_env_after=` so new env values trigger the worker refresh), `scripts/install_environment.sh` (development: `ensure_env_default "SMS_GATE_PROVISION" "false"` then `bash "${SCRIPT_DIR}/provision_sms_gate.sh" "$ENV_FILE" || true` so developers get keys; production final message adds an SMS Gate note when `/etc/sms-gate/phone-setup` exists: `SMS Gate (phone):  sudo cat /etc/sms-gate/phone-setup`), `deploy/nginx/myportal-bluegreen.conf` (after the Gitea block), `.env.example` (SMS Gate block), `app/core/config.py` (`sms_gate_public_url: str = Field(default="", validation_alias="SMS_GATE_PUBLIC_URL")`), `scripts/onboarding_wizard.py` (`sms_gateway` feature)
- Test: `tests/test_provision_sms_gate_script.py`, `tests/test_upgrade_script.py`, `tests/test_onboarding_wizard.py`, `tests/test_env_flag_defaults.py`

**Interfaces:**
- Consumes: `scripts/provision_sms_gate.sh ENV_FILE`.
- Produces: `provision_sms_gate_for_revision REVISION` (same body as the Gitea function with `scripts/provision_sms_gate.sh` and temp prefix `provision-sms-gate.`); call site:
  `provision_sms_gate_for_revision "$TARGET_REVISION" \` / `  || echo "Warning: SMS Gate was not set up or upgraded; the next upgrade retries." >&2`.
- nginx (bare metal):
  - `location ^~ /sms-gate/api/mobile/v1/ { client_max_body_size 32m; proxy_pass http://127.0.0.1:3100/api/mobile/v1/; proxy_http_version 1.1; proxy_set_header Connection ""; proxy_set_header Host $host; proxy_set_header X-Real-IP $remote_addr; proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for; proxy_set_header X-Forwarded-Proto $scheme; proxy_buffering off; proxy_cache off; proxy_read_timeout 3600s; proxy_send_timeout 3600s; }` with a comment that this is the phone's API and SSE stream (direct connection, no cloud relay).
  - `location ^~ /sms-gate/ { return 404; }`
- `.env.example` additions (each with a one-line purpose; replace stage 1's "generated by the installer from stage 2; until then…" comment with "generated by the installer when empty"): `SMS_GATE_PROVISION=true`, `SMS_GATE_PUBLIC_URL=`, `SMS_GATE_PRIVATE_TOKEN=` (optional: use this registration token instead of a generated one), `SMS_GATE_DATABASE_HOST=`, `SMS_GATE_DATABASE_PORT=3306`, `SMS_GATE_DATABASE_NAME=`, `SMS_GATE_DATABASE_USER=`, `SMS_GATE_DATABASE_PASSWORD=` (only when MyPortal's database is remote and its account cannot create users), and commented documentation lines `# MYPORTAL_SMS_GATE_VERSION=1.54.0` / `# MYPORTAL_SMS_GATE_IMAGE=ghcr.io/android-sms-gateway/server:v1.54.0` explaining they are installer environment overrides (set in the shell running the installer, not in this file).
- Wizard `sms_gateway` settings: add `S("SMS_GATE_PUBLIC_URL", "Address the phone connects to", "url")`; give `SMS_ENCRYPTION_KEYS` `generate=_vault_key`, `SMS_FINGERPRINT_KEY` `generate=_b64_key` (new: `base64.b64encode(os.urandom(32)).decode("ascii")`), `SMS_GATE_E2E_PASSPHRASE` `generate=_phone_code` (new, same alphabet/format as Global Constraints), `SMS_ENCRYPTION_ACTIVE_KEY_ID` `default="k1"`.

- [ ] **Step 1: Write failing tests:**
  - `test_baremetal_upgrade_provisions_sms_gate_without_blocking_and_nginx_serves_only_the_phone_api` (in `tests/test_provision_sms_gate_script.py`, modelled on Gitea's `test_baremetal_upgrade_provisions_gitea_without_blocking_and_nginx_serves_it`): upgrade.sh contains the call site above; `index(provision_gitea…) < index(provision_sms_gate…) < index("redis_env_after=")`; nginx block for `/sms-gate/api/mobile/v1/` has `proxy_buffering off;`, `proxy_read_timeout 3600s;`, `proxy_pass http://127.0.0.1:3100/api/mobile/v1/;`; `location ^~ /sms-gate/ {` block contains `return 404;`; `3rdparty` does not appear in the nginx file.
  - `test_sms_gate_provisioning_uses_target_revision_with_dirty_control_checkout` in `tests/test_upgrade_script.py` — copy of the Gitea test with the SMS Gate helper and function names.
  - `test_install_environment_development_disables_sms_gate_provisioning` in `tests/test_env_flag_defaults.py` — script text contains `ensure_env_default "SMS_GATE_PROVISION" "false"` inside the development branch and `provision_sms_gate.sh` after it.
  - `test_sms_gate_wizard_generates_keys` in `tests/test_onboarding_wizard.py` — the feature's settings by key: `SMS_ENCRYPTION_KEYS.generate()` matches `^k1:` and decodes to 32 bytes; `SMS_FINGERPRINT_KEY.generate()` decodes to 32 bytes; `SMS_GATE_E2E_PASSPHRASE.generate()` matches the phone-code regex; `SMS_GATE_PUBLIC_URL` present with kind `url`.
  - `test_env_example_documents_sms_gate_provisioning` — `.env.example` has lines starting `SMS_GATE_PROVISION=`, `SMS_GATE_PUBLIC_URL=`, `SMS_GATE_PRIVATE_TOKEN=`, each `SMS_GATE_DATABASE_*=` and the two `# MYPORTAL_SMS_GATE_` lines; it no longer contains `from stage 2`.
- [ ] **Step 2: Run** `pytest tests/test_provision_sms_gate_script.py tests/test_upgrade_script.py tests/test_onboarding_wizard.py tests/test_env_flag_defaults.py -q` — new tests FAIL.
- [ ] **Step 3: Implement** the changes listed under Files.
- [ ] **Step 4: Run** the same command plus `bash -n scripts/upgrade.sh scripts/install_environment.sh` and `pytest tests/test_provision_gitea_script.py tests/test_worker_startup.py -q` (other nginx-file readers) — all PASS.
- [ ] **Step 5: Commit** `git commit -m "Run SMS Gate provisioning on upgrade and serve the phone API through nginx"`.

### Task 4: Docker — SMS Gate services in `myportal-docker.sh`

**Files:**
- Modify: `scripts/myportal-docker.sh`
- Test: `tests/test_myportal_docker_script.py`

**Interfaces:**
- Consumes: Global Constraints values; existing helpers `get_setting`, `set_setting`, `random_secret`, `sql_string`, `compose`, `service_container`.
- Produces:
  - Settings: `MYPORTAL_SMS_GATE_IMAGE` (default `ghcr.io/android-sms-gateway/server:v1.54.0`), `MYPORTAL_SMS_GATE_DASHBOARD_IMAGE` (default `ghcr.io/android-sms-gateway/web-dashboard:v0.7.1`), `SMS_GATE_ENV="${MYPORTAL_DIR}/sms-gate.env"`, `SMS_GATE_PHONE_FILE="${MYPORTAL_DIR}/sms-gate-phone.txt"`, `MARIADB_CONF_FILE="${MYPORTAL_DIR}/mariadb-encryption.cnf"`, `MARIADB_KEY_DIR="${MYPORTAL_DIR}/mariadb-encryption"`, `SMS_GATE_INTERNAL_URL="http://sms-gate:3000"`.
  - `sms_gate_managed` — as `gitea_managed`, against `SMS_GATE_PROVISION` / `SMS_GATE_URL` in `myportal.env`.
  - `sms_gate_needs_setup` — `sms_gate_managed && SMS_GATE_URL empty`; `cmd_upgrade`'s current-release branch redeploys when `[[ -z "$redis_url" ]] || gitea_needs_setup || sms_gate_needs_setup`.
  - `phone_code`, `b64_key` — pure bash (`/dev/urandom`, `tr -dc`, `base64`), same formats as Task 1.
  - `ensure_sms_gate_settings` — always: the MyPortal "always" keys in `myportal.env` (only when empty, same both-empty rule); `MARIADB_CONF_FILE` exists (comment-only `# SMS Gate encryption at rest is off.` when unmanaged); `MARIADB_KEY_DIR` exists; `SMS_GATE_ENV` created once (0600) with `DATABASE__PASSWORD=<random_secret 32>`, `GATEWAY__PRIVATE_TOKEN=<SMS_GATE_PRIVATE_TOKEN from myportal.env or phone_code>`, `JWT__SECRET=<random_secret 64>`; `.env` gets `SMS_GATE_IMAGE`, `SMS_GATE_DASHBOARD_IMAGE`, `SMS_GATE_CACHE_URL` (`redis://redis:6379/3` when `REDIS_URL` starts `redis://redis`, else `memory://`), `SMS_GATE_API_HOST` (host of `PORTAL_URL`). When managed also `SMS_GATE_URL=http://sms-gate:3000`, `SMS_GATE_PUBLIC_URL=<origin>/sms-gate` (origin from `PORTAL_URL`, else `http://host[:HTTP_PORT]`), `SMS_GATE_E2E_PASSPHRASE=<phone_code>` in `myportal.env` (only when empty).
  - Compose services (profile `local-sms-gate`, `restart: unless-stopped`, no `ports:` except the dashboard's loopback one, `depends_on: db: condition: service_healthy`):
    - `sms-gate`: `image: ${SMS_GATE_IMAGE}`, `env_file: sms-gate.env`, environment `GATEWAY__MODE: private`, `GATEWAY__UPSTREAM_URL: http://127.0.0.1:9/upstream/v1`, `HTTP__LISTEN: 0.0.0.0:3000`, `HTTP__PROXIES: 10.0.0.0/8,172.16.0.0/12,192.168.0.0/16`, `HTTP__API__HOST: ${SMS_GATE_API_HOST}`, `HTTP__API__PATH: /sms-gate/api`, `DATABASE__HOST: db`, `DATABASE__PORT: "3306"`, `DATABASE__USER: sms_gate`, `DATABASE__DATABASE: sms_gate`, `DATABASE__TIMEZONE: UTC`, `CACHE__URL`/`PUBSUB__URL: ${SMS_GATE_CACHE_URL}` (the image's entrypoint runs `db:migrate up`; its built-in `HEALTHCHECK` is used by `--wait`).
    - `sms-gate-worker`: same image/env_file/database env, `command: ["/app/app", "worker"]`, plus the retention variables from Global Constraints.
    - `sms-gate-dashboard`: `image: ${SMS_GATE_DASHBOARD_IMAGE}`, environment `HTTP__ADDRESS: 0.0.0.0:3000`, `GATEWAY__URL: http://sms-gate:3000/api/3rdparty/v1`, `WEBHOOKS__URL: http://127.0.0.1:3102/api/webhooks/callback`, `HTTP__OPENAPI__ENABLED: "false"`, `ports: ["127.0.0.1:3102:3000"]`.
    - `db` gains volumes `./mariadb-encryption.cnf:/etc/mysql/conf.d/60-myportal-encryption.cnf:ro` and `./mariadb-encryption:/etc/mysql/encryption:ro`.
  - `ensure_sms_gate_database` — SQL (`CREATE DATABASE IF NOT EXISTS`, `CREATE USER IF NOT EXISTS 'sms_gate'@'%'`, `ALTER USER … IDENTIFIED BY`, `GRANT ALL PRIVILEGES ON sms_gate.*`) built with `sql_string`, piped to `compose exec -T db sh -c 'exec mariadb -uroot -p"$MARIADB_ROOT_PASSWORD"'` (the in-container variable, as the existing dump at ~1378 does).
  - `ensure_docker_mariadb_encryption` — managed only: keyfile `MARIADB_KEY_DIR/keyfile` once (`1;<64 hex>`, `chown 999:999`, 0400); write the encryption conf (same lines as Task 2) to `MARIADB_CONF_FILE`; when its content changed, `compose restart db` and wait healthy; if the db does not become healthy, rewrite the comment-only file, restart again, warn as in Task 2.
  - `encrypt_docker_sms_gate_tables` — Task 2's query/validation/ALTER through the same root exec.
  - `ensure_local_sms_gate` — `sms_gate_managed || return 0`; encryption; database; `compose up -d --pull missing --wait sms-gate sms-gate-worker sms-gate-dashboard`; on failure warn `SMS Gate did not start; MyPortal runs without it. Inspect it with 'myportal-docker logs sms-gate'.` and return 0; encrypt tables; write `SMS_GATE_PHONE_FILE` (0600, same keys as Task 2, `dashboard=ssh -L 3102:127.0.0.1:3102 <host>`); print its path; warn when `PORTAL_URL` is not https.
  - `deploy_release`: `ensure_sms_gate_settings || return 1` after `ensure_gitea_settings`; `ensure_local_sms_gate` after `ensure_local_gitea`. Refresh path (~1908): `ensure_sms_gate_settings` after `ensure_gitea_settings`.
  - `write_proxy_config`: after the Gitea locations, `location ^~ /sms-gate/api/mobile/v1/ { set $myportal_sms_gate sms-gate:3000; rewrite ^/sms-gate(/.*)$ $1 break; proxy_pass http://$myportal_sms_gate; proxy_http_version 1.1; proxy_set_header Host $http_host; proxy_set_header Connection ""; proxy_set_header X-Real-IP $remote_addr; proxy_set_header X-Forwarded-For $remote_addr; proxy_set_header X-Forwarded-Proto $myportal_forwarded_proto; proxy_connect_timeout 10s; proxy_read_timeout 3600s; proxy_send_timeout 3600s; }` and `location ^~ /sms-gate/ { return 404; }`.
  - Header comment, `usage` text and the `refresh` help line mention SMS Gate and `sms-gate.env`.

- [ ] **Step 1: Write failing tests** in `tests/test_myportal_docker_script.py`:
  - `test_sms_gate_runs_only_when_not_disabled_or_external` — parametrized like the Gitea one (`http://sms-gate:3000` managed; `https://sms.example.com` and `SMS_GATE_PROVISION=no` not).
  - `test_sms_gate_settings_generate_secrets_once` — empty `myportal.env` with `PORTAL_URL=https://portal.example.com` and `REDIS_URL=redis://redis:6379/0`: after `ensure_sms_gate_settings` twice, `sms-gate.env` (0600) unchanged between runs with exactly `DATABASE__PASSWORD`, `GATEWAY__PRIVATE_TOKEN` (phone-code regex), `JWT__SECRET`; `myportal.env` has `SMS_GATE_URL=http://sms-gate:3000`, `SMS_GATE_PUBLIC_URL=https://portal.example.com/sms-gate`, phone-code `SMS_GATE_E2E_PASSPHRASE`, `SMS_ENCRYPTION_KEYS=k1:…` (32 bytes), `SMS_ENCRYPTION_ACTIVE_KEY_ID=k1`; `.env` has `SMS_GATE_CACHE_URL=redis://redis:6379/3` and `SMS_GATE_API_HOST=portal.example.com`.
  - `test_unmanaged_sms_gate_still_gets_myportal_keys_and_an_inert_db_config` — `SMS_GATE_URL=https://sms.example.com`: keys generated, no `SMS_GATE_E2E_PASSPHRASE` written, `mariadb-encryption.cnf` exists and has no `plugin_load_add`.
  - `test_compose_file_publishes_the_port_only_on_the_proxy` — **update** the existing test: the only other published port allowed is the dashboard's, and it must start with `127.0.0.1:`.
  - `test_compose_defines_sms_gate_services_without_the_cloud_relay` — the written compose file has `sms-gate:`, `sms-gate-worker:`, `sms-gate-dashboard:` in profile `local-sms-gate`, `GATEWAY__UPSTREAM_URL: http://127.0.0.1:9/upstream/v1`, `command: ["/app/app", "worker"]`, `TASKS__INBOX_CLEANUP__MAX_AGE: 24h`, `sms_gate` database env, and the two db encryption mounts; the whole script does not contain `api.sms-gate.app`.
  - `test_sms_gate_database_sql_goes_to_the_db_container_on_stdin` — stubbed `compose` records argv and stdin: argv is `exec -T db sh -c …` with no password, stdin has `CREATE DATABASE IF NOT EXISTS` and the `sms-gate.env` password via `sql_string`.
  - `test_docker_encryption_rolls_back_when_db_will_not_start` — stubbed health wait fails once → cnf file back to comment-only, a second `restart db` call, warning on stderr.
  - `test_sms_gate_failure_does_not_block_the_deploy` — like Gitea's: `compose() { return 1; }; ensure_local_sms_gate; echo continued`.
  - `test_deploy_starts_sms_gate_before_the_new_slot` — like Gitea's ordering test, asserting `compose up -d --pull missing --wait sms-gate sms-gate-worker sms-gate-dashboard` precedes the slot start.
  - `test_upgrade_on_current_release_sets_up_sms_gate_once` — current release, Redis set, Gitea connected (`GITEA_API_TOKEN=x`), `SMS_GATE_URL` empty → `deploy v1` printed.
  - `test_proxy_serves_only_the_sms_gate_phone_api` — generated proxy config has the mobile location with `rewrite ^/sms-gate(/.*)$ $1 break;`, `set $myportal_sms_gate sms-gate:3000;`, `proxy_read_timeout 3600s;`, and `location ^~ /sms-gate/ {` with `return 404;`.
  - `test_phone_file_is_private_and_secrets_are_not_printed` — after `ensure_local_sms_gate` with stubs, `sms-gate-phone.txt` is 0600 with `server_address=https://portal.example.com/sms-gate/api/mobile/v1`; stdout+stderr contain neither the token nor the passphrase.
- [ ] **Step 2: Run** `pytest tests/test_myportal_docker_script.py -q` — new tests FAIL.
- [ ] **Step 3: Implement** the functions, compose services, proxy locations and call sites.
- [ ] **Step 4: Run** `pytest tests/test_myportal_docker_script.py -q` and `bash -n scripts/myportal-docker.sh` — PASS. Review every SQL string touched (values only through `sql_string`, identifiers constant or regex-validated).
- [ ] **Step 5: Commit** `git commit -m "Run SMS Gate in the Docker installation"`.

### Task 5: SMS Gate connection health

**Files:**
- Create: `app/services/sms_gate/health.py`, `app/features/sms_gateway/health.py`
- Modify: `app/services/sms_gate/client.py` (two methods), `app/features/sms_gateway/__init__.py` (add the health router, version **1.2.0**)
- Test: `tests/test_sms_gate_health.py`, `tests/test_sms_gateway_feature_pack.py` (version/routers assertions)

**Interfaces:**
- Consumes: stage 1 `load_config()`, `SMSGateClient`, `registration.WEBHOOK_EVENTS`, `registration._webhook_url()`; Task 3 `settings.sms_gate_public_url`.
- Produces:
  - `SMSGateClient.server_ready(self) -> bool` — unauthenticated GET `{base_url}/health/ready`; True on 2xx, False on non-2xx or `httpx.HTTPError` (never raises).
  - `SMSGateClient.list_webhooks(self) -> list[dict[str, Any]]` — GET `/webhooks`.
  - In `app/services/sms_gate/health.py`: `DEVICE_STALE_AFTER = timedelta(hours=1)`; `@dataclass(frozen=True) DeviceStatus: id: str; name: str; last_seen: datetime | None; stale: bool`; `@dataclass(frozen=True) SMSGateHealth: configured: bool; server_reachable: bool; credentials_valid: bool; devices: tuple[DeviceStatus, ...]; missing_webhooks: tuple[str, ...]; phone_server_address: str; problems: tuple[str, ...]` with `healthy` property (`configured and server_reachable and credentials_valid and devices and not problems`); `async def check_health(client: SMSGateClient | None = None, *, now: datetime | None = None) -> SMSGateHealth`.
  - Behaviour: not configured → `configured=False`, one problem `"SMS Gate is not set up: enter the SMS Gate username and password shown in the phone app."`. Otherwise: `server_ready`; then `list_devices` (an `SMSGateError` with status 401 → `credentials_valid=False`, problem `"MyPortal could not sign in to SMS Gate; check SMS_GATE_USERNAME and SMS_GATE_PASSWORD."`); parse `lastSeen` (ISO-8601, `Z` allowed) to aware UTC; no devices → problem `"No phone is connected to SMS Gate yet."`; each stale device → `"<name> was last seen <n> minutes ago."` (name is the device name, never a phone number); `missing_webhooks` = `myportal-<event>` ids from `WEBHOOK_EVENTS` not in `list_webhooks()` ids, non-empty → problem `"MyPortal's webhooks are not registered with SMS Gate yet; they are retried every 15 minutes."`; webhook URL not `https://` → problem `"The phone only delivers messages to an https:// address; set PUBLIC_BASE_URL or PORTAL_URL to the portal's https address."`. `phone_server_address` = `settings.sms_gate_public_url.rstrip("/") + "/api/mobile/v1"` when set, else `""`. Never raises for SMS Gate/HTTP errors.
  - `app/features/sms_gateway/health.py`: `router = APIRouter(prefix="/api/integration-modules/sms-gate", tags=["SMS Gate"])`; `GET /health` (summary "Check the SMS Gate connection", `dependencies=[Depends(require_super_admin)]` from `app.api.dependencies.auth`, **not** gated on the module so an admin can check before enabling) returning a pydantic `SMSGateHealthResponse` mirroring the dataclass (`last_seen` as ISO UTC strings) plus `healthy: bool`.

- [ ] **Step 1: Write failing tests** in `tests/test_sms_gate_health.py` (httpx `MockTransport`; monkeypatch `get_settings()` as stage 1 tests do):
  - `test_not_configured`.
  - `test_healthy_server_with_recent_device` — devices `[{"id":"d1","name":"Office phone","lastSeen":"2026-12-08T10:00:00Z"}]`, `now=2026-12-08T10:20Z`, all five `myportal-*` webhooks listed, `PUBLIC_BASE_URL=https://portal.example.com`, `SMS_GATE_PUBLIC_URL=https://portal.example.com/sms-gate` → `healthy is True`, `problems == ()`, `phone_server_address == "https://portal.example.com/sms-gate/api/mobile/v1"`.
  - `test_stale_device_reported` — last seen 2 h earlier → `devices[0].stale`, a problem mentioning `Office phone` and `120 minutes`.
  - `test_bad_credentials` — `/devices` 401 → `credentials_valid is False`, `server_reachable is True`.
  - `test_server_down` — transport raises `httpx.ConnectError` for every request → `server_reachable is False`, no exception.
  - `test_missing_webhooks_listed` — only `myportal-sms-received` registered → `missing_webhooks` holds the other four ids.
  - `test_http_portal_url_is_a_problem` — `PUBLIC_BASE_URL=http://portal.local` → a problem containing `https://`.
  - `test_health_endpoint_requires_super_admin_and_serialises` — `TestClient` on the router with `require_super_admin` overridden and `check_health` patched → 200 JSON with `healthy`, `devices[0]["last_seen"] == "2026-12-08T10:00:00+00:00"`; without the override → 401/403.
  - In `tests/test_sms_gateway_feature_pack.py`: version `1.2.0` and both routers mounted.
- [ ] **Step 2: Run** `pytest tests/test_sms_gate_health.py tests/test_sms_gateway_feature_pack.py -q` — FAIL.
- [ ] **Step 3: Implement** the client methods, health service, router and pack registration.
- [ ] **Step 4: Run** `pytest tests/test_sms_gate_health.py tests/test_sms_gateway_feature_pack.py tests/test_sms_gate_client.py tests/test_module_capability_validation.py -q` — PASS.
- [ ] **Step 5: Commit** `git commit -m "Report SMS Gate server, phone and webhook health"`.

### Task 6: Documentation, change log, full check

**Files:**
- Create: `docs/wiki/integrations/SMS Gate.md`
- Modify: `docs/wiki/getting-started/Setup and Installation.md` (deployment step list next to the Gitea bullet ~88; files table ~207: `/etc/sms-gate`, `/var/lib/sms-gate`, `/etc/mysql/encryption`), `docs/wiki/getting-started/Docker.md` (services list ~29, setup steps ~34, `refresh` row ~159 adds `sms-gate.env`), `changes/<guid>.json` via `/changelog-entry`
- Test: `tests/test_change_log_service.py`

**Interfaces:** none (docs).

- [ ] **Step 1: Write the wiki page** `SMS Gate.md` with these sections, plain English, addressed to the owner: *What it is* (private SMS Gate server on this host; direct connection only, never the SMS Gate cloud); *What the installer sets up* (bare metal: three services, ports 3100–3102 on localhost, `/sms-gate/api/mobile/v1/` through nginx; Docker: three containers; database `sms_gate`; encryption at rest; 24-hour retention; `SMS_GATE_PROVISION=false` to opt out; remote database variables); *Before you start* (PORTAL_URL / PUBLIC_BASE_URL must be the portal's `https://` address — the phone refuses other webhook addresses); *Connect the phone* (install SMS Gate for Android; read `sudo cat /etc/sms-gate/phone-setup` or `/opt/myportal-docker/sms-gate-phone.txt`; in the app choose the private server, enter the server address and private token; set the notification channel to **SSE only**; enter the encryption passphrase in the app's encryption settings — never in the web dashboard; exempt the app from battery optimisation; note the username/password the app shows); *Connect MyPortal* (enter `SMS_GATE_USERNAME`/`SMS_GATE_PASSWORD` with the setup wizard, enable the SMS Gate and Receive SMS modules; check `GET /api/integration-modules/sms-gate/health` in the API docs); *Web dashboard* (local only: `ssh -L 3102:127.0.0.1:3102 <host>` then `http://127.0.0.1:3102/`; message text shows encrypted; live updates are not available because the dashboard is not published); *Moving off Tasker* (Tasker endpoint keeps working; switch the phone over, then retire the Tasker profile); *Switch off "send SMS on technician reply" automations* (they would send twice once stage 3 ships — say this plainly); *Backups* (the `sms_gate` database is deliberately not backed up: it holds only short-lived, encrypted data; losing it means re-registering the phone); *Upgrades* (each MyPortal upgrade moves SMS Gate to the pinned version and keeps data and settings); *Troubleshooting* (`journalctl -u sms-gate -u sms-gate-worker -u sms-gate-dashboard`, `myportal-docker logs sms-gate`, health endpoint problems list).
- [ ] **Step 2: Update** the two getting-started pages as listed.
- [ ] **Step 3: Change log:** `python3 .claude/skills/changelog-entry/new_entry.py Feature "MyPortal now installs and upgrades its own private SMS Gate server, so an Android phone can connect directly to the portal to send and receive SMS and MMS without any cloud relay."`
- [ ] **Step 4: Run** `pytest tests/test_change_log_service.py -q`, then the stage's set: `pytest tests/test_provision_sms_gate_script.py tests/test_provision_gitea_script.py tests/test_upgrade_script.py tests/test_myportal_docker_script.py tests/test_onboarding_wizard.py tests/test_env_flag_defaults.py tests/test_sms_gate_health.py tests/test_sms_gateway_feature_pack.py tests/test_sms_gate_client.py tests/test_sms_gate_registration.py tests/test_worker_startup.py -q` — all PASS; `bash -n` on every touched script.
- [ ] **Step 5: Commit** `git commit -m "Document SMS Gate provisioning and add change log entry"`.

---

## Rulings where the spec was silent or the source differed

- **Web dashboard exposure:** no sub-path support and it calls absolute `/api/v1/…` (collides with MyPortal's `/api/`), so it runs on `127.0.0.1:3102` only and is reached by SSH tunnel (Docker: loopback-published). Its webhook callback does not verify signatures, so it is never published; `WEBHOOKS__URL` is loopback, meaning no live updates in the dashboard.
- **nginx publishes only the phone API** (`/sms-gate/api/mobile/v1/`), not the 3rd-party API, docs or upstream routes; MyPortal reaches the 3rd-party API on localhost / the Compose network.
- **Private token is not written to MyPortal's env** (spec §1 listed it): MyPortal never uses it, so it lives with the server (`/etc/sms-gate/secrets.env`, `sms-gate.env`) and the root-only phone-setup file; `SMS_GATE_PRIVATE_TOKEN` in the env file is an optional operator override.
- **Secrets are never printed**, only their root-only file path (upgrade output is logged by cron). Matches Gitea's admin-credentials file.
- **MyPortal-side SMS keys are generated on every host**, even with `SMS_GATE_PROVISION=false`, because the Tasker path also writes the encrypted log; development installs run the script just for keys.
- **Server config** in `/etc/sms-gate/config.yml`, re-rendered every run from the env file plus `/etc/sms-gate/secrets.env`; migrations run by `ExecStartPre=… db:migrate up` (the server does not migrate on start; the official image's entrypoint does the same).
- **Retention:** messages and inbox max age 24 h, cleanup and hashing hourly.
- **MariaDB key file** is owned by `mysql` (0400) because mysqld reads it as that user; restart of MariaDB happens only when the encryption config changes, and is rolled back if MariaDB will not start.
- **Docker MariaDB encryption** uses a single-file mount into `/etc/mysql/conf.d/` that is comment-only when SMS Gate is not managed, so the db container never fails on a missing file. The first upgrade that adds the mounts recreates the db container once (brief interruption).
- **Push-token check** is done by the provision script against the `sms_gate` database (the device API does not expose push tokens), not by the MyPortal health check.
- **Health check UI** is deferred to stage 4's connection banner; stage 2 ships the service and a super-admin API endpoint.
- **No MyPortal migration** is needed; the `sms_gate` database is deliberately excluded from MyPortal backups.
