# Configuration Reference

MyPortal loads configuration from environment variables declared in a `.env`
file. The template at `.env.example` lists every supported key alongside
recommended defaults. Copy the template to `.env` (or point your process manager
at a dedicated path) and edit values as required for the deployment target.

The [Onboarding Wizard](Onboarding%20Wizard.md) (`scripts/onboarding_wizard.py`,
or `myportal-docker setup` on Docker) prompts for these values feature by
feature, and `--check` verifies an existing file.

For integration-specific guidance refer to the dedicated documentation under
`docs/`. For example, [docs/xero.md](xero.md) outlines the callback URL and
credential requirements for the Xero module.

## Changing settings without a restart

On bare metal, every MyPortal worker watches `/etc/myportal.env` (and its
slot's `/etc/myportal.blue.env` or `/etc/myportal.green.env`). Save the file
and both blue/green slots apply the change within about 10 seconds, with no
restart and no dropped requests. For example, adding a log to
`EVENT_LOG_DEFAULT_LOGS` (or `EVENT_LOG_DEFAULT_LOGS_LINUX`) or changing the `SMTP_*` settings takes effect for the
next agent check-in or email.

- A change is applied once the file has been unchanged for one check (5
  seconds), so a save in progress is never half applied.
- The whole file must still be valid. If it is not (for example
  `SMTP_PORT=abc`), the change is ignored, the error is logged, and the portal
  keeps its current settings until the file is fixed.
- Settings read only at startup are not applied live: database and Redis
  connections (`DB_*`, `EVENT_LOG_DB_*` and `STATS_DB_*` connection settings,
  `REDIS_*`), secrets and encryption keys, `ENVIRONMENT`, `ALLOWED_ORIGINS`,
  the IP allow list, rate limits, `MCP_ENABLED`, `MATRIX_ENABLED`, feature
  packs and plugins, logging, `CRON_TIMEZONE`, and the worker and port
  settings. They take effect at the next deployment or restart.

Check that every worker has the current file, and see which saved settings
still need a restart (run from the MyPortal checkout, usually `/opt/myportal`):

```bash
sudo scripts/myportal-baremetal.sh reload
```

It lists each worker as `current`, `pending` (not loaded yet) or `rejected`
(the file did not validate), and exits non-zero unless every worker is
current. Only key names are reported, never values. A per-slot file must be
readable by the service account (`root:myportal`, mode `0640`, like
`/etc/myportal.env`); if a worker cannot read it, live reload stays off for
that worker and a warning is logged. Set `MYPORTAL_ENV_RELOAD_SECONDS=0` to turn
live reload off.

Docker installations do not reread `myportal.env` while running; apply changes
there with `myportal-docker restart`, which already swaps slots without
downtime.

## Application workers

Production systemd services and Docker containers start four Uvicorn workers
by default. Configure the number per service or container with:

```dotenv
WEB_CONCURRENCY=4
```

For systemd, set this in `/etc/myportal.env` or the per-slot environment file.
Install the updated service template through the normal upgrade process; older
units that hardcode `--workers 2` do not honor this setting. Restart or roll
the services after changing the worker count; reloading an existing parent
process does not reread its environment file. Docker installations use
`WEB_CONCURRENCY` in their application environment file and apply it with
`myportal-docker restart`. Existing explicit settings, such as
`WEB_CONCURRENCY=2`, continue to override the default.

Both blue/green services may remain running, so four workers per service means
eight application processes on the host. See
[Application Worker Scaling](../administration/Application%20Worker%20Scaling.md)
for database connection budgets and background-work considerations.

## MySQL connection pools

Each application worker has a query pool and a separate advisory lock pool.
Scheduled jobs hold advisory locks while running queries and external API calls;
separating these connections prevents the jobs from occupying every query slot.

```dotenv
DB_POOL_MIN_SIZE=1
DB_POOL_MAX_SIZE=100
DB_LOCK_POOL_MAX_SIZE=10
DB_POOL_WAIT_TIMEOUT=10
```

These are the defaults, including for existing `.env` files without these keys.
Pool sizes are bounded positive integers (minimum query size can be zero), and
the query minimum must not exceed its maximum. Restart or roll the application
workers after changing them. An existing explicit `DB_POOL_MAX_SIZE=50` continues
to override the default; change it to `100` in the service's environment file to
use the larger pool. For the templated systemd service, check `/etc/myportal.env`
and any `/etc/myportal.blue.env` or `/etc/myportal.green.env` overrides. SQLite
does not use these pools.

MariaDB's `max_connections` is a server-wide ceiling, independent of these
per-worker limits. For example, the four-worker systemd service with the defaults
can use up to 440 main-database connections, or 880 while both blue/green slots
are running, plus any configured event-log and stats pools.
Allow additional capacity for other clients and overlapping workers during
blue/green upgrades. A 16 GB host with `max_connections=2500` does not need
2,500 connections in each application pool; memory usage also depends on
MariaDB's buffer pool, per-query buffers, and the other services on that host.

If acquisition timeouts persist, the application warning reports pool size,
free slots, and maximum size. At the time of the error, inspect MariaDB:

```sql
SHOW GLOBAL STATUS WHERE Variable_name IN
  ('Threads_connected', 'Threads_running', 'Max_used_connections');
SHOW FULL PROCESSLIST;
SHOW ENGINE INNODB STATUS;
```

Look for slow queries and blocked transactions before increasing pool sizes.
`DB_POOL_WAIT_TIMEOUT` bounds the wait for a pool connection; increasing it
does not fix exhausted connections or query bottlenecks. The named lock's own
timeout remains separate from its pool acquisition timeout.

## Outbound email sender

Set `COMPANY_NAME` in `.env` to the name recipients should see on outbound
emails, including client onboarding invitations. For example:

```dotenv
COMPANY_NAME="My Company"
SMTP_FROM=support@mydomain.com
```

The default sender becomes `My Company <support@mydomain.com>`. The address
comes from `SMTP_FROM`, falling back to `SMTP_USER`; authentication still uses
`SMTP_USER`. This applies to SMTP relay and SMTP2Go API delivery. An explicit
sender override takes precedence. Leave `COMPANY_NAME` blank to keep the
existing sender format. Restart the application after updating `.env`.

Use `{{env.company.name}}` in message templates to include this organisation
name. `{{company.name}}` continues to refer to the client company.

## UI Auto Refresh

`ENABLE_AUTO_REFRESH` controls whether browser clients automatically poll the
server for new data. When set to `true`, list and dashboard views schedule
background refreshes so agents see near real-time updates without reloading the
page. Leave the flag at its default value of `false` if you prefer to refresh
manually or want to reduce background traffic for constrained environments.

The deployment helpers (`scripts/install_production.sh`,
`scripts/install_development.sh`, `scripts/upgrade.sh`, and
`scripts/restart.sh`) seed the flag into `.env` if the file was created before
the option existed. Override the value directly in `.env` or through your
process manager's secret store.

## Asset types

`ASSET_TYPE_MODE` controls the type picker on **Create asset** (`/assets/new`)
and when editing a manually created asset:

- `auto` (default) – choose from the built-in IT catalogue (routers, switches,
  laptops, printers and so on). Each type has its own icon and network map row.
- `custom` – the built-in catalogue plus any type typed into the box. Typing a
  catalogue name (for example "router") still uses the catalogue type.
- `manual` – no built-in types. Use this when MyPortal is not tracking IT
  equipment.

In `custom` and `manual` modes the box suggests the types already entered for
the company, and a typed type that differs only in case or spacing reuses the
existing spelling, so duplicates such as "Forklift" and "forklift " are not
created. Typed-in types are drawn with the generic "Other" icon on the network
map and appear under **Custom** in its type filter. Assets synchronised from
integrations always use the built-in catalogue.

## Component availability

All bundled components are available by default. Operators who need a reduced
deployment can exclude components with `DISABLED_FEATURE_PACKS` and
`DISABLED_MODULES`. See [Component Deactivation](Component%20Deactivation.md)
for valid slugs, dependency and precedence rules, examples, and the deployment
verification checklist.
