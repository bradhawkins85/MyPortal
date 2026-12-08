#!/usr/bin/env bash
# Idempotent SMS Gate setup for two-way SMS on Debian/Ubuntu install and
# upgrade paths (bare metal, VM or LXC).
#
# The self-hosted SMS Gate server (API, worker and dashboard) runs in direct
# connection mode only: the SMS Gate cloud is never contacted. The API listens
# on 127.0.0.1:3100 and nginx exposes only the phone endpoint under
# /sms-gate/api/mobile/v1/ on the portal's address. Settings MyPortal needs are
# written to its environment file only when missing; generated credentials
# live in root-only files and are never printed.
#
# This step generates the SMS encryption, fingerprint and webhook signing keys
# for MyPortal even when provisioning is off.
#
# Skipped when SMS_GATE_PROVISION=false or SMS_GATE_URL names another server.
#
# Usage: provision_sms_gate.sh ENV_FILE
set -euo pipefail

SMS_GATE_LOCAL_URL="http://127.0.0.1:3100"
SMS_GATE_PUBLIC_PATH="/sms-gate"
SMS_GATE_CONFIG_DIR="${MYPORTAL_SMS_GATE_CONFIG_DIR:-/etc/sms-gate}"
SMS_GATE_SECRETS="${MYPORTAL_SMS_GATE_SECRETS:-${SMS_GATE_CONFIG_DIR}/secrets.env}"
SMS_GATE_CONFIG="${SMS_GATE_CONFIG_DIR}/config.yml"
SMS_GATE_PHONE_SETUP="${MYPORTAL_SMS_GATE_PHONE_SETUP:-${SMS_GATE_CONFIG_DIR}/phone-setup}"
SMS_GATE_HOME="${MYPORTAL_SMS_GATE_HOME:-/var/lib/sms-gate}"
SMS_GATE_ACCOUNT="smsgate"
SMS_GATE_BIN="${MYPORTAL_SMS_GATE_BIN:-/usr/local/bin/sms-gateway}"
SMS_GATE_DASHBOARD_BIN="${MYPORTAL_SMS_GATE_DASHBOARD_BIN:-/usr/local/bin/sms-gate-dashboard}"
SMS_GATE_UNIT_DIR="${MYPORTAL_SMS_GATE_UNIT_DIR:-/etc/systemd/system}"
SMS_GATE_VERSION="${MYPORTAL_SMS_GATE_VERSION:-1.54.0}"
SMS_GATE_DASHBOARD_VERSION="${MYPORTAL_SMS_GATE_DASHBOARD_VERSION:-0.7.1}"
SMS_GATE_DOWNLOAD_URL="${MYPORTAL_SMS_GATE_DOWNLOAD_URL:-https://github.com/android-sms-gateway/server/releases/download}"
SMS_GATE_DASHBOARD_DOWNLOAD_URL="${MYPORTAL_SMS_GATE_DASHBOARD_DOWNLOAD_URL:-https://github.com/android-sms-gateway/web-dashboard/releases/download}"
# Needed only for a version that is not pinned below.
SMS_GATE_SHA256="${MYPORTAL_SMS_GATE_SHA256:-}"
SMS_GATE_DASHBOARD_SHA256="${MYPORTAL_SMS_GATE_DASHBOARD_SHA256:-}"
SMS_GATE_DB_NAME="sms_gate"
SMS_GATE_DB_USER="sms_gate"
SMS_GATE_ENCRYPTION_DIR="${MYPORTAL_SMS_GATE_ENCRYPTION_DIR:-/etc/mysql/encryption}"
SMS_GATE_ENCRYPTION_CONF="${MYPORTAL_SMS_GATE_ENCRYPTION_CONF:-/etc/mysql/mariadb.conf.d/60-myportal-encryption.cnf}"
# Present after MariaDB failed to start with encryption at rest; delete it to retry.
SMS_GATE_ENCRYPTION_DISABLED="${SMS_GATE_ENCRYPTION_DIR}/DISABLED-after-failed-restart"
# The SMS_GATE_PUBLIC_URL this script wrote last, so a later PORTAL_URL can replace it.
SMS_GATE_PUBLIC_URL_STATE="${MYPORTAL_SMS_GATE_PUBLIC_URL_STATE:-${SMS_GATE_CONFIG_DIR}/public-url}"
SMS_GATE_UNITS=(sms-gate.service sms-gate-worker.service sms-gate-dashboard.service)

# From the releases' checksums.txt files, keyed <version>/<arch>.
declare -A SMS_GATE_PINNED_SHA256=(
  ["1.54.0/x86_64"]="1168a698a8309f90e2cf04f0fda890fe73a27de61f3bc718d90f32cb9d34dcbb"
  ["1.54.0/arm64"]="c0537302384d640a4e555ca409514311152f3076f11b67432f4a162f69199bd2"
  ["0.7.1/x86_64"]="874f4035152f136d46628312fc9ecd6f0d9a4a693f1cb88c0d44e39841bcbb2f"
  ["0.7.1/arm64"]="779c13915894fb168e1ecb9746d847e6f7ca5c2c4c115385683fc0aea4c6f7dc"
)

info() { printf '%s\n' "$*" >&2; }
warn() { printf 'Warning: %s\n' "$*" >&2; }

# ---------------------------------------------------------------------------
# Environment file (parsed as data: values can contain shell metacharacters)
# ---------------------------------------------------------------------------
env_value() {
  python3 - "$ENV_FILE" "$1" <<'PY'
import sys
from pathlib import Path

value = ""
for raw in Path(sys.argv[1]).read_text(encoding="utf-8").splitlines():
    line = raw.strip().removeprefix("export ")
    if line.startswith("#") or "=" not in line:
        continue
    key, candidate = line.split("=", 1)
    if key.strip() != sys.argv[2]:
        continue
    candidate = candidate.strip()
    if candidate.startswith(("'", '"')):
        candidate = candidate[1:].split(candidate[0], 1)[0]
    else:
        candidate = candidate.split(" #", 1)[0].strip()
    value = candidate
print(value)
PY
}

env_default() {
  # env_default KEY VALUE [REPLACE]: set KEY only when it is missing, empty or
  # exactly REPLACE, keeping the file's other lines and permissions.
  python3 - "$ENV_FILE" "$1" "$2" "${3:-}" <<'PY'
import sys
from pathlib import Path

path, key, value, replace = Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4]
lines = path.read_text(encoding="utf-8").splitlines()
indices = []
for index, raw in enumerate(lines):
    line = raw.strip().removeprefix("export ")
    if line.startswith("#") or "=" not in line:
        continue
    name, current = line.split("=", 1)
    if name.strip() != key:
        continue
    current = current.strip()
    if current.startswith(("'", '"')):
        current = current[1:].split(current[0], 1)[0]
    else:
        current = current.split(" #", 1)[0].strip()
    if current and current != replace:
        raise SystemExit(0)
    indices.append(index)
for index in indices:
    lines[index] = f"{key}={value}"
if not indices:
    lines.append(f"{key}={value}")
path.write_text("\n".join(lines) + "\n", encoding="utf-8")
PY
}

secret_value() {
  # secret_value FILE KEY: the value of KEY in a KEY=value secrets file.
  [[ -f "$1" ]] || return 0
  python3 - "$1" "$2" <<'PY'
import sys
from pathlib import Path

value = ""
for line in Path(sys.argv[1]).read_text(encoding="utf-8").splitlines():
    if line.startswith("#") or "=" not in line:
        continue
    key, candidate = line.split("=", 1)
    if key.strip() == sys.argv[2]:
        value = candidate.strip()
print(value)
PY
}

secret_default() {
  # secret_default FILE KEY VALUE: set KEY only when it is missing or empty.
  # The file is created root-only (0600).
  local file="$1"
  mkdir -p "$(dirname "$file")"
  [[ -f "$file" ]] || (umask 077 && : >"$file")
  python3 - "$file" "$2" "$3" <<'PY'
import sys
from pathlib import Path

path, key, value = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
lines = path.read_text(encoding="utf-8").splitlines()
indices = []
for index, line in enumerate(lines):
    if line.startswith("#") or "=" not in line:
        continue
    name, current = line.split("=", 1)
    if name.strip() != key:
        continue
    if current.strip():
        raise SystemExit(0)
    indices.append(index)
for index in indices:
    lines[index] = f"{key}={value}"
if not indices:
    lines.append(f"{key}={value}")
path.write_text("\n".join(lines) + "\n", encoding="utf-8")
PY
}

phone_code() {
  # Six groups of five characters that are easy to type on a phone.
  python3 -c '
import secrets
alphabet = "abcdefghjkmnpqrstuvwxyz23456789"
print("-".join("".join(secrets.choice(alphabet) for _ in range(5)) for _ in range(6)))'
}

b64_key() {
  python3 -c 'import base64, secrets; print(base64.b64encode(secrets.token_bytes(32)).decode())'
}

urlsafe_secret() {
  python3 -c 'import secrets, sys; print(secrets.token_urlsafe(int(sys.argv[1])))' "$1"
}

managed_sms_gate() {
  # True when this host should run SMS Gate for MyPortal.
  local provision url
  provision=$(env_value SMS_GATE_PROVISION)
  case "${provision,,}" in false|0|no|off) return 1 ;; esac
  url=$(env_value SMS_GATE_URL)
  [[ -z "$url" || "${url%/}" == "$SMS_GATE_LOCAL_URL" ]]
}

ensure_myportal_sms_keys() {
  local keys active
  keys=$(env_value SMS_ENCRYPTION_KEYS)
  active=$(env_value SMS_ENCRYPTION_ACTIVE_KEY_ID)
  if [[ -z "$keys" && -z "$active" ]]; then
    env_default SMS_ENCRYPTION_KEYS "k1:$(b64_key)"
    env_default SMS_ENCRYPTION_ACTIVE_KEY_ID k1
  elif [[ -z "$keys" || -z "$active" ]]; then
    warn "only one of SMS_ENCRYPTION_KEYS and SMS_ENCRYPTION_ACTIVE_KEY_ID is set in ${ENV_FILE}; set both so SMS content can be encrypted."
  fi
  env_default SMS_FINGERPRINT_KEY "$(b64_key)"
  env_default SMS_GATE_WEBHOOK_SIGNING_KEY "$(urlsafe_secret 32)"
}

portal_origin() {
  # scheme://host[:port] of PORTAL_URL, else this host over plain http.
  local portal
  portal=$(env_value PORTAL_URL)
  if [[ "$portal" =~ ^https?://[^/]+ ]]; then
    printf '%s' "${BASH_REMATCH[0]}"
  else
    printf 'http://%s' "$(hostname -f 2>/dev/null || hostname)"
  fi
}

local_address() {
  # local_address URL: true when URL's host is this machine (localhost,
  # *.localhost, 127.0.0.1 or ::1).
  local host
  [[ "$1" =~ ^[A-Za-z][A-Za-z0-9+.-]*://([^/?#]*) ]] || return 1
  host=${BASH_REMATCH[1]##*@}
  if [[ "$host" == \[* ]]; then
    host=${host#[}
    host=${host%%]*}
  else
    host=${host%%:*}
  fi
  host=${host,,}
  [[ "$host" == localhost || "$host" == *.localhost || "$host" == 127.0.0.1 || "$host" == ::1 ]]
}

public_url() {
  # <PORTAL_URL scheme://host[:port]>/sms-gate; empty while PORTAL_URL is
  # empty or names this machine, because the phone could not reach it.
  local portal
  portal=$(env_value PORTAL_URL)
  [[ "$portal" =~ ^https?://[^/]+ ]] || return 0
  local_address "$portal" && return 0
  printf '%s%s' "${BASH_REMATCH[0]}" "$SMS_GATE_PUBLIC_PATH"
}

phone_server_address() {
  # From the stored SMS_GATE_PUBLIC_URL, as the health check reports it.
  local public
  public=$(env_value SMS_GATE_PUBLIC_URL)
  [[ -n "$public" ]] || return 0
  printf '%s/api/mobile/v1' "${public%/}"
}

ensure_public_url() {
  # SMS_GATE_PUBLIC_URL follows PORTAL_URL: it is written when empty, when it
  # names this machine, or when it still holds the value this script wrote
  # last. Any other value was set by the operator and is kept.
  local wanted current replace=""
  wanted=$(public_url)
  if [[ -z "$wanted" ]]; then
    warn "PORTAL_URL is empty or names this machine, so the SMS Gate phone cannot reach MyPortal yet and SMS_GATE_PUBLIC_URL was not set. Set PORTAL_URL to your public https address and upgrade again."
    return 0
  fi
  current=$(env_value SMS_GATE_PUBLIC_URL)
  if [[ -n "$current" ]] && { local_address "$current" \
      || [[ "$current" == "$(cat "$SMS_GATE_PUBLIC_URL_STATE" 2>/dev/null)" ]]; }; then
    replace="$current"
  fi
  env_default SMS_GATE_PUBLIC_URL "$wanted" "$replace"
  if [[ "$(env_value SMS_GATE_PUBLIC_URL)" == "$wanted" ]]; then
    mkdir -p "$(dirname "$SMS_GATE_PUBLIC_URL_STATE")"
    printf '%s\n' "$wanted" >"$SMS_GATE_PUBLIC_URL_STATE"
  fi
}

warn_unless_https() {
  local public
  public=$(public_url)
  [[ -z "$public" || "$public" == https://* ]] \
    || warn "PORTAL_URL is not an https:// address; the SMS Gate phone app only accepts https:// webhook URLs. Set PORTAL_URL to your public https address."
}

database_mode() {
  # supplied | sqlite | local | remote
  local host
  if [[ -n "$(env_value SMS_GATE_DATABASE_HOST)" ]]; then
    printf 'supplied'
    return
  fi
  host=$(env_value DB_HOST)
  if [[ -z "$host" && -z "$(env_value DB_USER)" && -z "$(env_value DB_NAME)" ]]; then
    printf 'sqlite'
  elif [[ -z "$host" || "$host" =~ ^(localhost|127\.0\.0\.1|::1)$ ]]; then
    printf 'local'
  else
    printf 'remote'
  fi
}

cache_url() {
  # SMS Gate's cache shares a local Redis (database 3), else stays in memory.
  python3 - "$(env_value REDIS_URL)" <<'PY'
import sys
from urllib.parse import urlsplit, urlunsplit

url = sys.argv[1]
try:
    parts = urlsplit(url)
    local = parts.hostname in ("127.0.0.1", "localhost")
except ValueError:
    local = False
print(urlunsplit(parts._replace(path="/3", query="", fragment="")) if url and local else "memory://")
PY
}

private_token() {
  local token
  token=$(env_value SMS_GATE_PRIVATE_TOKEN)
  [[ -n "$token" ]] || token=$(secret_value "$SMS_GATE_SECRETS" SMS_GATE_PRIVATE_TOKEN)
  printf '%s' "$token"
}

ensure_gateway_settings() {
  managed_sms_gate || return 0
  env_default SMS_GATE_URL "$SMS_GATE_LOCAL_URL"
  ensure_public_url
  env_default SMS_GATE_E2E_PASSPHRASE "$(phone_code)"
  if [[ -z "$(env_value SMS_GATE_PRIVATE_TOKEN)" ]]; then
    secret_default "$SMS_GATE_SECRETS" SMS_GATE_PRIVATE_TOKEN "$(phone_code)"
  fi
  secret_default "$SMS_GATE_SECRETS" SMS_GATE_JWT_SECRET "$(urlsafe_secret 48)"
  secret_default "$SMS_GATE_SECRETS" SMS_GATE_DB_PASSWORD "$(urlsafe_secret 32)"
}

# ---------------------------------------------------------------------------
# Binaries and account
# ---------------------------------------------------------------------------
sms_gate_arch() {
  case "$(uname -m)" in
    x86_64|amd64) printf 'x86_64' ;;
    aarch64|arm64) printf 'arm64' ;;
    *) return 1 ;;
  esac
}

pinned_version() {
  case "$1" in
    server) printf '%s' "$SMS_GATE_VERSION" ;;
    dashboard) printf '%s' "$SMS_GATE_DASHBOARD_VERSION" ;;
  esac
}

release_binary() {
  case "$1" in
    server) printf '%s' "$SMS_GATE_BIN" ;;
    dashboard) printf '%s' "$SMS_GATE_DASHBOARD_BIN" ;;
  esac
}

installed_version() {
  # installed_version NAME: empty when the release is not installed.
  local binary
  binary=$(release_binary "$1")
  [[ -n "$binary" && -x "$binary" && -f "${SMS_GATE_HOME}/$1.version" ]] || return 0
  tr -d '[:space:]' <"${SMS_GATE_HOME}/$1.version"
}

install_release() {
  # install_release server|dashboard: downloads the pinned release and installs
  # it only when its checksum matches; any failure leaves the target untouched.
  local name="$1" version base prefix target override arch asset url workdir expected actual
  case "$name" in
    server)
      version="$SMS_GATE_VERSION" base="$SMS_GATE_DOWNLOAD_URL" prefix=server
      target="$SMS_GATE_BIN" override="$SMS_GATE_SHA256" ;;
    dashboard)
      version="$SMS_GATE_DASHBOARD_VERSION" base="$SMS_GATE_DASHBOARD_DOWNLOAD_URL" prefix=web-dashboard
      target="$SMS_GATE_DASHBOARD_BIN" override="$SMS_GATE_DASHBOARD_SHA256" ;;
    *) warn "unknown SMS Gate release '${name}'."; return 1 ;;
  esac
  arch=$(sms_gate_arch) || { warn "SMS Gate has no build for $(uname -m)."; return 1; }
  expected="${override:-${SMS_GATE_PINNED_SHA256["${version}/${arch}"]:-}}"
  if [[ ! "$expected" =~ ^[0-9a-f]{64}$ ]]; then
    warn "no pinned checksum for SMS Gate ${name} ${version} (${arch}); not installing it."
    return 1
  fi
  asset="${prefix}_Linux_${arch}.tar.gz"
  url="${base}/v${version}/${asset}"
  workdir=$(mktemp -d) || return 1
  info "Downloading SMS Gate ${name} ${version}…"
  if ! curl -fsSL --retry 3 -o "${workdir}/${asset}" "$url"; then
    rm -rf "$workdir"
    warn "could not download SMS Gate ${name} ${version}."
    return 1
  fi
  actual=$(sha256sum "${workdir}/${asset}" | awk '{print $1}')
  if [[ "$expected" != "$actual" ]]; then
    rm -rf "$workdir"
    warn "the SMS Gate ${name} ${version} download failed its checksum; not installing it."
    return 1
  fi
  if ! tar -xzf "${workdir}/${asset}" -C "$workdir" --no-same-owner "$prefix" 2>/dev/null \
      || [[ ! -f "${workdir}/${prefix}" ]]; then
    rm -rf "$workdir"
    warn "the SMS Gate ${name} ${version} archive does not contain '${prefix}'."
    return 1
  fi
  if ! mkdir -p "$(dirname "$target")" "$SMS_GATE_HOME" \
      || ! install -m 0755 "${workdir}/${prefix}" "$target" \
      || ! printf '%s\n' "$version" >"${SMS_GATE_HOME}/${name}.version"; then
    rm -rf "$workdir"
    warn "could not install SMS Gate ${name} ${version}."
    return 1
  fi
  rm -rf "$workdir"
}

ensure_account() {
  id -u "$SMS_GATE_ACCOUNT" >/dev/null 2>&1 \
    || useradd --system --user-group --home-dir "$SMS_GATE_HOME" --shell /usr/sbin/nologin "$SMS_GATE_ACCOUNT"
  install -d -o "$SMS_GATE_ACCOUNT" -g "$SMS_GATE_ACCOUNT" -m 0750 "$SMS_GATE_HOME"
  install -d -o root -g "$SMS_GATE_ACCOUNT" -m 0750 "$SMS_GATE_CONFIG_DIR"
}

have_systemd() {
  command -v systemctl >/dev/null 2>&1 && [[ -d /run/systemd/system ]]
}

# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------
database_settings() {
  # database_settings MODE: prints "host port name user".
  local host port name user
  case "$1" in
    supplied)
      host=$(env_value SMS_GATE_DATABASE_HOST)
      port=$(env_value SMS_GATE_DATABASE_PORT)
      name=$(env_value SMS_GATE_DATABASE_NAME)
      user=$(env_value SMS_GATE_DATABASE_USER)
      ;;
    remote)
      host=$(env_value DB_HOST)
      port=$(env_value DB_PORT)
      ;;
    *)
      host=127.0.0.1
      port=$(env_value DB_PORT)
      ;;
  esac
  printf '%s %s %s %s\n' "$host" "${port:-3306}" "${name:-$SMS_GATE_DB_NAME}" "${user:-$SMS_GATE_DB_USER}"
}

database_password() {
  # database_password MODE: the SMS Gate database account's password.
  if [[ "$1" == supplied ]]; then
    env_value SMS_GATE_DATABASE_PASSWORD
  else
    secret_value "$SMS_GATE_SECRETS" SMS_GATE_DB_PASSWORD
  fi
}

temp_file() {
  # A 0600 temporary file; inside main it lives in a private directory that is
  # removed on exit or interruption, even if the run is killed part-way.
  mktemp "${SMS_GATE_TMP:-${TMPDIR:-/tmp}}/sms-gate.XXXXXX"
}

remove_private_tmp() {
  [[ -z "${SMS_GATE_TMP:-}" ]] || rm -rf "$SMS_GATE_TMP"
}

make_private_tmp() {
  SMS_GATE_TMP=$(mktemp -d) || return 1
  trap remove_private_tmp EXIT
  trap 'remove_private_tmp; exit 130' INT
  trap 'remove_private_tmp; exit 143' TERM
}

mariadb_bin() {
  command -v mariadb || command -v mysql
}

write_defaults() {
  # write_defaults HOST PORT USER PASSWORD [tcp]: writes a database login to a
  # 0600 option file and prints its path, so the password never appears in
  # process arguments. "tcp" forces a TCP connection, as SMS Gate makes.
  local file
  file=$(temp_file) || return 1
  if ! SMS_GATE_CLIENT_HOST="$1" SMS_GATE_CLIENT_PORT="$2" SMS_GATE_CLIENT_USER="$3" \
      SMS_GATE_CLIENT_PASSWORD="$4" SMS_GATE_CLIENT_PROTOCOL="${5:-}" \
      python3 - "$file" <<'PY'
import os
import sys
from pathlib import Path


def quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


lines = ["[client]"]
for option, name in (("host", "HOST"), ("port", "PORT"), ("user", "USER"), ("password", "PASSWORD"), ("protocol", "PROTOCOL")):
    value = os.environ[f"SMS_GATE_CLIENT_{name}"]
    if value:
        lines.append(f"{option}={quote(value)}")
if os.environ["SMS_GATE_CLIENT_PROTOCOL"]:
    lines.append("connect-timeout=10")
Path(sys.argv[1]).write_text("\n".join(lines) + "\n", encoding="utf-8")
PY
  then
    rm -f "$file"
    return 1
  fi
  printf '%s' "$file"
}

write_client_defaults() {
  # MyPortal's own database login, in a 0600 option file; prints its path.
  write_defaults "$(env_value DB_HOST)" "$(env_value DB_PORT)" "$(env_value DB_USER)" "$(env_value DB_PASSWORD)"
}

sql_errors() {
  # sql_errors FILE: prints only the client's "ERROR <code> (<state>): ..."
  # lines from FILE with every known password removed. The client also echoes
  # the failing statement, which can hold a password: that is never printed.
  SMS_GATE_REDACT_1=$(env_value DB_PASSWORD) SMS_GATE_REDACT_2=$(env_value SMS_GATE_DATABASE_PASSWORD) \
    SMS_GATE_REDACT_3=$(secret_value "$SMS_GATE_SECRETS" SMS_GATE_DB_PASSWORD) \
    python3 - "$1" <<'PY'
import os
import re
import sys
from pathlib import Path

secrets = [os.environ[f"SMS_GATE_REDACT_{n}"] for n in (1, 2, 3)]
variants = set()
for secret in filter(None, secrets):
    variants.update({secret, secret.replace("\\", "\\\\").replace("'", "''"), secret.replace("'", "\\'")})
for line in Path(sys.argv[1]).read_text(encoding="utf-8", errors="replace").splitlines():
    match = re.match(r"^ERROR \d+ \([0-9A-Z]{5}\)[^:]*: ", line)
    if not match:
        continue
    # Syntax errors quote the statement after "near"; drop it.
    line = re.sub(r" near '.*$", " near [statement hidden]", line)
    for secret in sorted(variants, key=len, reverse=True):
        line = line.replace(secret, "[redacted]")
    print(line[:300])
PY
}

run_sql() {
  # run_sql MODE: runs the SQL on stdin as a database administrator (local) or
  # as MyPortal's own database account (remote); prints rows without headers.
  # Errors are reported by code and message only (see sql_errors).
  local mode="$1" client defaults="" errors rc=0
  client=$(mariadb_bin) || { warn "no MariaDB or MySQL client found."; return 1; }
  errors=$(temp_file) || return 1
  case "$mode" in
    local)
      "$client" --protocol=socket --batch --skip-column-names 2>"$errors" || rc=$?
      ;;
    remote)
      if defaults=$(write_client_defaults); then
        "$client" "--defaults-extra-file=${defaults}" --batch --skip-column-names 2>"$errors" || rc=$?
      else
        rc=1
      fi
      ;;
    *) rc=1 ;;
  esac
  [[ -z "$defaults" ]] || rm -f "$defaults"
  ((rc == 0)) || sql_errors "$errors" >&2 || true
  rm -f "$errors"
  return "$rc"
}

database_sql() {
  # database_sql MODE HOST...: statements that create the database and the
  # account for each HOST. The password is quoted here; identifiers are fixed.
  local mode="$1"
  shift
  SMS_GATE_SQL_PASSWORD=$(database_password "$mode") python3 - "$@" <<'PY'
import os
import sys


def sql_string(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "''") + "'"


password = sql_string(os.environ["SMS_GATE_SQL_PASSWORD"])
user = sql_string("sms_gate")
print("CREATE DATABASE IF NOT EXISTS `sms_gate` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;")
for host in sys.argv[1:]:
    account = f"{user}@{sql_string(host)}"
    print(f"CREATE USER IF NOT EXISTS {account} IDENTIFIED BY {password};")
    print(f"ALTER USER {account} IDENTIFIED BY {password};")
    print(f"GRANT ALL PRIVILEGES ON `sms_gate`.* TO {account};")
print("FLUSH PRIVILEGES;")
PY
}

usable_database_name() {
  # usable_database_name NAME: 1-64 characters without quotes, backticks,
  # backslashes or whitespace (the settings are passed space-separated).
  [[ ${#1} -ge 1 && ${#1} -le 64 && "$1" != *[\`\'\"\\[:space:]]* ]]
}

sql_identifier() {
  # sql_identifier NAME: NAME as a backtick-quoted SQL identifier.
  printf '`%s`' "${1//\`/\`\`}"
}

sql_literal() {
  # sql_literal VALUE: VALUE as a single-quoted SQL string.
  local value="${1//\\/\\\\}"
  printf "'%s'" "${value//\'/\'\'}"
}

account_sql() {
  # account_sql MODE [DATABASE]: runs the SQL on stdin as SMS Gate's own
  # account, over TCP to the host and port SMS Gate uses. Errors go to the
  # file named by $SMS_GATE_SQL_ERRORS.
  local mode="$1" host port name user client defaults rc=0
  read -r host port name user <<<"$(database_settings "$mode")"
  client=$(mariadb_bin) || { echo "ERROR 0 (00000): no MariaDB or MySQL client found" >>"$SMS_GATE_SQL_ERRORS"; return 1; }
  defaults=$(write_defaults "$host" "$port" "$user" "$(database_password "$mode")" tcp) || return 1
  "$client" "--defaults-extra-file=${defaults}" --batch --skip-column-names ${2:+"--database=$2"} \
    2>>"$SMS_GATE_SQL_ERRORS" || rc=$?
  rm -f "$defaults"
  return "$rc"
}

verify_database() {
  # verify_database MODE: confirms SMS Gate can sign in to its database the
  # way SMS Gate will (its account, over TCP, at the configured host and port).
  # A database that is missing there is created with that account when its
  # privileges allow, as SMS Gate's migrations need it to exist.
  local mode="$1" host port name user count errors rc=0 hint
  read -r host port name user <<<"$(database_settings "$mode")"
  if ! usable_database_name "$name"; then
    warn "SMS Gate's database name '${name}' must be 1 to 64 characters without quotes, backticks, backslashes or spaces; SMS Gate was not started. Correct SMS_GATE_DATABASE_NAME in ${ENV_FILE}."
    return 1
  fi
  errors=$(temp_file) || return 1
  export SMS_GATE_SQL_ERRORS="$errors"
  count=$(account_sql "$mode" <<<"SELECT COUNT(*) FROM information_schema.SCHEMATA WHERE SCHEMA_NAME = $(sql_literal "$name");") || rc=$?
  if ((rc == 0)) && [[ "$count" == 0 ]]; then
    info "Creating SMS Gate's database '${name}' on ${host}:${port} as '${user}'…"
    account_sql "$mode" <<<"CREATE DATABASE IF NOT EXISTS $(sql_identifier "$name") CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;" >/dev/null || rc=$?
  fi
  if ((rc == 0)); then
    [[ "$(account_sql "$mode" "$name" <<<"SELECT DATABASE();")" == "$name" ]] || rc=1
  fi
  if ((rc != 0)); then
    case "$mode" in
      local) hint="Check that the database server MyPortal's installer reaches through its local socket is the one listening on ${host}:${port} (DB_PORT), then upgrade again." ;;
      remote) hint="Check that ${host}:${port} accepts the account from this host, then upgrade again." ;;
      *) hint="Create the database ('CREATE DATABASE $(sql_identifier "$name") CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;') and grant '${user}' all privileges on it, or correct SMS_GATE_DATABASE_* in ${ENV_FILE}, then upgrade again." ;;
    esac
    warn "SMS Gate cannot use its database '${name}' on ${host}:${port} as '${user}', so it was not started. ${hint}"
    sql_errors "$errors" | sed 's/^/  MySQL said: /' >&2 || true
    [[ -s "$errors" ]] || info "  MySQL reported no error, but '${name}' is still not usable there."
  fi
  rm -f "$errors"
  unset SMS_GATE_SQL_ERRORS
  return "$rc"
}

ensure_database() {
  # ensure_database MODE: prints "host port name user". Status 2 means the
  # database account MyPortal uses cannot create SMS Gate's database.
  local mode="$1" sql
  if [[ "$mode" != supplied ]]; then
    if [[ -z "$(database_password "$mode")" ]]; then
      warn "no SMS Gate database password in ${SMS_GATE_SECRETS}."
      return 1
    fi
    case "$mode" in
      local) sql=$(database_sql local localhost 127.0.0.1) || sql="" ;;
      remote) sql=$(database_sql remote '%') || sql="" ;;
      *) return 1 ;;
    esac
    if [[ "$sql" != *"CREATE DATABASE"* ]]; then
      warn "could not prepare the SMS Gate database statements."
      return 1
    fi
    case "$mode" in
      local)
        if ! run_sql local <<<"$sql"; then
          warn "could not create the SMS Gate database on the local MariaDB server."
          return 1
        fi
        ;;
      remote)
        if ! run_sql remote <<<"$sql"; then
          info "SMS Gate needs its own database on $(env_value DB_HOST); MyPortal's database account cannot create it. Create a database and an account for SMS Gate there, set SMS_GATE_DATABASE_HOST, SMS_GATE_DATABASE_PORT, SMS_GATE_DATABASE_NAME, SMS_GATE_DATABASE_USER and SMS_GATE_DATABASE_PASSWORD in ${ENV_FILE}, then upgrade again."
          return 2
        fi
        ;;
    esac
  fi
  verify_database "$mode" || return 1
  database_settings "$mode"
}

# ---------------------------------------------------------------------------
# Configuration and units
# ---------------------------------------------------------------------------
portal_host() {
  local origin
  origin=$(portal_origin)
  printf '%s' "${origin#*://}"
}

replace_if_changed() {
  # replace_if_changed TMP DEST MODE [OWNER]: installs TMP over DEST when they
  # differ and prints "changed"; TMP is always consumed.
  local tmp="$1" dest="$2" mode="$3" owner="${4:-}"
  if cmp -s "$tmp" "$dest" 2>/dev/null; then
    rm -f "$tmp"
    return 0
  fi
  chmod "$mode" "$tmp"
  [[ -z "$owner" ]] || chown "$owner" "$tmp"
  mv -f "$tmp" "$dest"
  printf 'changed'
}

render_config() {
  # render_config MODE: prints "changed" when config.yml was written.
  local mode="$1" host port name user token tmp
  read -r host port name user <<<"$(database_settings "$mode")"
  token=$(private_token)
  [[ -n "$token" ]] || { warn "no SMS Gate private token; not writing ${SMS_GATE_CONFIG}."; return 1; }
  mkdir -p "$SMS_GATE_CONFIG_DIR"
  tmp=$(umask 077 && mktemp "${SMS_GATE_CONFIG}.XXXXXX") || return 1
  if ! SMS_GATE_CFG_HOST="$host" SMS_GATE_CFG_PORT="$port" SMS_GATE_CFG_NAME="$name" SMS_GATE_CFG_USER="$user" \
      SMS_GATE_CFG_PASSWORD=$(database_password "$mode") SMS_GATE_CFG_TOKEN="$token" \
      SMS_GATE_CFG_JWT=$(secret_value "$SMS_GATE_SECRETS" SMS_GATE_JWT_SECRET) \
      SMS_GATE_CFG_CACHE=$(cache_url) SMS_GATE_CFG_PORTAL_HOST=$(portal_host) \
      python3 - "$tmp" <<'PY'
import json
import os
import sys
from pathlib import Path

env = os.environ


def q(value: str) -> str:
    return json.dumps(value)


port = env["SMS_GATE_CFG_PORT"]
lines = [
    "# Written by scripts/provision_sms_gate.sh; changes are replaced on upgrade.",
    "database:",
    f"  host: {q(env['SMS_GATE_CFG_HOST'])}",
    f"  port: {port if port.isdigit() else q(port)}",
    f"  user: {q(env['SMS_GATE_CFG_USER'])}",
    f"  password: {q(env['SMS_GATE_CFG_PASSWORD'])}",
    f"  database: {q(env['SMS_GATE_CFG_NAME'])}",
    f"  timezone: {q('UTC')}",
    "gateway:",
    f"  mode: {q('private')}",
    f"  private_token: {q(env['SMS_GATE_CFG_TOKEN'])}",
    f"  upstream_url: {q('http://127.0.0.1:9/upstream/v1')}",
    "http:",
    f"  listen: {q('127.0.0.1:3100')}",
    f"  proxies: [{q('127.0.0.1')}]",
    "  api:",
    f"    host: {q(env['SMS_GATE_CFG_PORTAL_HOST'])}",
    f"    path: {q('/sms-gate/api')}",
    "  openapi:",
    "    enabled: false",
    "jwt:",
    f"  secret: {q(env['SMS_GATE_CFG_JWT'])}",
    "cache:",
    f"  url: {q(env['SMS_GATE_CFG_CACHE'])}",
    "pubsub:",
    f"  url: {q(env['SMS_GATE_CFG_CACHE'])}",
    "tasks:",
    "  messages_cleanup:",
    f"    interval: {q('1h')}",
    f"    max_age: {q('24h')}",
    "  inbox_cleanup:",
    f"    interval: {q('1h')}",
    f"    max_age: {q('24h')}",
    "  messages_hashing:",
    f"    interval: {q('1h')}",
]
Path(sys.argv[1]).write_text("\n".join(lines) + "\n", encoding="utf-8")
PY
  then
    rm -f "$tmp"
    return 1
  fi
  replace_if_changed "$tmp" "$SMS_GATE_CONFIG" 0640 "root:${SMS_GATE_ACCOUNT}"
}

write_unit() {
  # write_unit FILE DESCRIPTION AFTER ENVIRONMENT PRE_START EXEC: prints "changed".
  local file="$1" description="$2" after="$3" environment="$4" pre_start="$5" exec_start="$6" tmp
  tmp=$(mktemp) || return 1
  {
    printf '[Unit]\nDescription=%s\nAfter=%s\n\n' "$description" "$after"
    printf '[Service]\nType=simple\nUser=%s\nGroup=%s\n' "$SMS_GATE_ACCOUNT" "$SMS_GATE_ACCOUNT"
    printf 'WorkingDirectory=%s\nEnvironment=%s\n' "$SMS_GATE_HOME" "$environment"
    [[ -z "$pre_start" ]] || printf 'ExecStartPre=%s\n' "$pre_start"
    printf 'ExecStart=%s\nRestart=always\nRestartSec=5\n' "$exec_start"
    printf 'NoNewPrivileges=true\nPrivateTmp=true\nProtectSystem=strict\nReadWritePaths=%s\n\n' "$SMS_GATE_HOME"
    printf '[Install]\nWantedBy=multi-user.target\n'
  } >"$tmp"
  replace_if_changed "$tmp" "${SMS_GATE_UNIT_DIR}/${file}" 0644
}

write_units() {
  local server_env="CONFIG_PATH=${SMS_GATE_CONFIG}"
  mkdir -p "$SMS_GATE_UNIT_DIR"
  write_unit sms-gate.service "SMS Gate server for MyPortal two-way SMS" "network.target mariadb.service mysql.service mysqld.service" \
    "$server_env" "${SMS_GATE_BIN} db:migrate up" "$SMS_GATE_BIN"
  write_unit sms-gate-worker.service "SMS Gate worker for MyPortal two-way SMS" "network.target sms-gate.service" \
    "${server_env} HTTP__LISTEN=127.0.0.1:3101" "" "${SMS_GATE_BIN} worker"
  write_unit sms-gate-dashboard.service "SMS Gate dashboard for MyPortal two-way SMS" "network.target sms-gate.service" \
    "HTTP__ADDRESS=127.0.0.1:3102 GATEWAY__URL=http://127.0.0.1:3100/api/3rdparty/v1 WEBHOOKS__URL=http://127.0.0.1:3102/api/webhooks/callback HTTP__OPENAPI__ENABLED=false CACHE__URL=memory://" \
    "" "$SMS_GATE_DASHBOARD_BIN"
}

wait_for_sms_gate() {
  local waited=0
  until curl -fsS --max-time 5 "${SMS_GATE_LOCAL_URL}/health/ready" >/dev/null 2>&1; do
    ((waited < 90)) || return 1
    sleep 2
    waited=$((waited + 2))
  done
}

# ---------------------------------------------------------------------------
# Encryption at rest (local MariaDB only)
# ---------------------------------------------------------------------------
database_is_mysql() {
  # database_is_mysql MODE: true only when the server is positively MySQL (or
  # Percona): its version comment says so, or its version does not mention
  # MariaDB and it has no Aria engine variable. Anything else, including a
  # server that cannot be asked, counts as MariaDB.
  local comment="" version="" errors
  IFS=$'\t' read -r comment version < <(run_sql "$1" <<<"SELECT @@version_comment, VERSION();" 2>/dev/null) || true
  [[ -n "$comment$version" ]] || return 1
  [[ "${comment,,}${version,,}" != *mariadb* ]] || return 1
  [[ ! "${comment,,}" =~ mysql|percona ]] || return 0
  errors=$(run_sql "$1" <<<"SELECT @@aria_block_size;" 2>&1 >/dev/null) && return 1
  [[ "$errors" == *"ERROR 1193 "* ]]
}

write_marker() {
  # write_marker FILE: creates FILE inside the read-only (0500) key directory.
  # Root ignores the directory mode, another user does not, so the owner's
  # write bit is added for the moment the file is created, then the
  # directory's mode is put back.
  local dir mode rc=0
  : >"$1" 2>/dev/null && return 0
  dir=$(dirname "$1")
  mode=$(stat -c %a "$dir" 2>/dev/null) || return 1
  chmod u+w "$dir" 2>/dev/null || return 1
  : >"$1" 2>/dev/null || rc=1
  chmod "$mode" "$dir" 2>/dev/null || rc=1
  return "$rc"
}

valid_keyfile() {
  # valid_keyfile FILE: a file_key_management key file holding key 1, with
  # every other line "<id>;<128, 192 or 256-bit hex key>" or a comment.
  [[ -s "$1" ]] || return 1
  grep -Eq '^1;' "$1" || return 1
  ! grep -Ev '^[[:space:]]*(#.*)?$' "$1" \
    | grep -Evq '^[0-9]+;([0-9a-fA-F]{32}|[0-9a-fA-F]{48}|[0-9a-fA-F]{64})[[:space:]]*$'
}

ensure_mariadb_encryption() {
  # Prints "changed" when MariaDB was reconfigured and restarted. Existing,
  # operator-managed key management is left alone.
  local keyfile="${SMS_GATE_ENCRYPTION_DIR}/keyfile" tmp backup="" key active
  if database_is_mysql local; then
    info "Encryption at rest for SMS Gate's tables was not set up: the local database server is MySQL, and this uses MariaDB's file key management. SMS Gate's end-to-end encryption and 24-hour retention still apply; see docs/wiki/integrations/SMS Gate.md."
    return 0
  fi
  if [[ -e "$SMS_GATE_ENCRYPTION_DISABLED" ]]; then
    warn "MariaDB encryption at rest stays off because MariaDB failed to start with it earlier (${SMS_GATE_ENCRYPTION_DISABLED}). Fix the cause, then delete that file to try again on the next upgrade."
    return 0
  fi
  if grep -qs 'file_key_management' "$SMS_GATE_ENCRYPTION_CONF" && [[ ! -f "$keyfile" ]]; then
    warn "MariaDB's encryption settings (${SMS_GATE_ENCRYPTION_CONF}) name ${keyfile}, which is missing. Restore it from your backup before MariaDB restarts: without it MariaDB cannot read its encrypted data. No new key was created."
    return 1
  fi
  if [[ ! -f "$SMS_GATE_ENCRYPTION_CONF" ]]; then
    active=$(run_sql local <<<"SELECT COUNT(*) FROM information_schema.PLUGINS WHERE PLUGIN_TYPE = 'ENCRYPTION' AND PLUGIN_STATUS = 'ACTIVE'" 2>/dev/null || true)
    if [[ "$active" =~ ^[0-9]+$ ]] && ((active > 0)); then
      info "MariaDB already has encryption key management; SMS Gate's tables will use it."
      return 0
    fi
  fi
  if [[ ! -f "$keyfile" ]]; then
    key=$(python3 -c 'import secrets; print(secrets.token_hex(32))') || key=""
    [[ "$key" =~ ^[0-9a-f]{64}$ ]] || { warn "could not generate a MariaDB encryption key."; return 1; }
    mkdir -p "$SMS_GATE_ENCRYPTION_DIR"
    # Write while the file is still 0600, then make it read-only: writing
    # to a file that is already 0400 works only for root.
    tmp=$(umask 077 && mktemp "${keyfile}.XXXXXX") || return 1
    if ! printf '1;%s\n' "$key" >"$tmp" || ! chmod 0400 "$tmp"; then
      rm -f "$tmp"
      warn "could not write ${keyfile}."
      return 1
    fi
    mv -f "$tmp" "$keyfile"
    chown mysql:mysql "$SMS_GATE_ENCRYPTION_DIR" "$keyfile"
    chmod 0500 "$SMS_GATE_ENCRYPTION_DIR"
    info "Back up ${keyfile}: without it MariaDB cannot read its encrypted data."
  elif ! valid_keyfile "$keyfile"; then
    warn "${keyfile} is empty or not a MariaDB key file; encryption at rest was not turned on."
    return 1
  fi
  tmp=$(mktemp) || return 1
  cat >"$tmp" <<CNF
[mariadb]
plugin_load_add = file_key_management
file_key_management_filename = ${keyfile}
innodb_encrypt_log = ON
innodb_encrypt_temporary_tables = ON
encrypt_tmp_files = ON
CNF
  if cmp -s "$tmp" "$SMS_GATE_ENCRYPTION_CONF" 2>/dev/null; then
    rm -f "$tmp"
    return 0
  fi
  mkdir -p "$(dirname "$SMS_GATE_ENCRYPTION_CONF")"
  if [[ -f "$SMS_GATE_ENCRYPTION_CONF" ]]; then
    backup=$(mktemp) || return 1
    cp -p "$SMS_GATE_ENCRYPTION_CONF" "$backup"
  fi
  chmod 0644 "$tmp"
  mv -f "$tmp" "$SMS_GATE_ENCRYPTION_CONF"
  if ! systemctl restart mariadb; then
    if [[ -n "$backup" ]]; then
      mv -f "$backup" "$SMS_GATE_ENCRYPTION_CONF"
    else
      rm -f "$SMS_GATE_ENCRYPTION_CONF"
    fi
    if systemctl restart mariadb; then
      warn "MariaDB did not start with encryption at rest; SMS Gate relies on end-to-end encryption and 24-hour retention."
    else
      warn "MariaDB is NOT running: it failed to restart with and without the new encryption settings (${SMS_GATE_ENCRYPTION_CONF}). Check 'journalctl -u mariadb' now."
    fi
    if write_marker "$SMS_GATE_ENCRYPTION_DISABLED"; then
      warn "Later upgrades will not try encryption at rest again while ${SMS_GATE_ENCRYPTION_DISABLED} exists; delete it to retry."
    else
      warn "could not write ${SMS_GATE_ENCRYPTION_DISABLED}; the next upgrade tries encryption at rest again."
    fi
    return 1
  fi
  rm -f "$backup"
  printf 'changed'
}

encrypt_sms_gate_tables() {
  # Encrypts SMS Gate's InnoDB tables, including any a new release adds.
  local mode active name
  local -a tables=() statements=()
  mode=$(database_mode)
  [[ "$mode" == local || "$mode" == remote ]] || return 0
  # MySQL has no ENCRYPTED=YES table option; see ensure_mariadb_encryption.
  ! database_is_mysql "$mode" || return 0
  active=$(run_sql "$mode" <<<"SELECT COUNT(*) FROM information_schema.PLUGINS WHERE PLUGIN_TYPE = 'ENCRYPTION' AND PLUGIN_STATUS = 'ACTIVE'") || true
  if ! [[ "$active" =~ ^[0-9]+$ ]] || ((active == 0)); then
    warn "MariaDB encryption at rest is not active; SMS Gate's tables were not encrypted."
    return 0
  fi
  mapfile -t tables < <(run_sql "$mode" <<<"SELECT TABLE_NAME FROM information_schema.TABLES WHERE TABLE_SCHEMA = 'sms_gate' AND ENGINE = 'InnoDB' AND CREATE_OPTIONS NOT LIKE '%ENCRYPTED%=YES%'" || true)
  for name in "${tables[@]}"; do
    [[ -n "$name" ]] || continue
    if [[ "$name" =~ ^[A-Za-z0-9_]+$ ]]; then
      statements+=("ALTER TABLE \`sms_gate\`.\`${name}\` ENCRYPTED=YES;")
    else
      warn "not encrypting SMS Gate table '${name}': unexpected name."
    fi
  done
  ((${#statements[@]})) || return 0
  printf '%s\n' "${statements[@]}" | run_sql "$mode" >/dev/null \
    || warn "could not encrypt every SMS Gate table; the next upgrade retries."
}

warn_if_push_relay_used() {
  local mode count
  mode=$(database_mode)
  [[ "$mode" == local || "$mode" == remote ]] || return 0
  count=$(run_sql "$mode" <<<"SELECT COUNT(*) FROM sms_gate.devices WHERE push_token IS NOT NULL" 2>/dev/null) || return 0
  if [[ "$count" =~ ^[0-9]+$ ]] && ((count > 0)); then
    warn 'A phone registered a push token; set its notification channel to "SSE only" so SMS Gate never uses the cloud relay.'
  fi
}

write_phone_setup() {
  # The phone app's settings, in a root-only file; never printed.
  local tmp address
  address=$(phone_server_address)
  mkdir -p "$SMS_GATE_CONFIG_DIR"
  tmp=$(umask 077 && mktemp "${SMS_GATE_PHONE_SETUP}.XXXXXX") || return 1
  {
    printf 'server_address=%s\n' "${address:-not known yet: set PORTAL_URL to the public https address of MyPortal, then upgrade again}"
    printf 'private_token=%s\n' "$(private_token)"
    printf 'encryption_passphrase=%s\n' "$(env_value SMS_GATE_E2E_PASSPHRASE)"
    printf 'webhook_signing_key=%s\n' "$(env_value SMS_GATE_WEBHOOK_SIGNING_KEY)"
    printf 'dashboard=ssh -L 3102:127.0.0.1:3102 %s, then open http://127.0.0.1:3102/\n' "$(hostname -f 2>/dev/null || hostname)"
  } >"$tmp"
  chmod 0600 "$tmp"
  mv -f "$tmp" "$SMS_GATE_PHONE_SETUP"
  info "Phone setup details for SMS Gate: ${SMS_GATE_PHONE_SETUP} (root only)."
}

main() {
  ENV_FILE="${1:?Usage: provision_sms_gate.sh ENV_FILE}"
  make_private_tmp
  ensure_myportal_sms_keys
  if ! managed_sms_gate; then
    info "SMS Gate provisioning skipped: SMS_GATE_PROVISION is disabled or SMS_GATE_URL points to another server."
    exit 0
  fi
  local mode
  mode=$(database_mode)
  if [[ "$mode" == sqlite ]]; then
    info "SMS Gate needs MySQL or MariaDB; MyPortal uses SQLite, so SMS Gate was not installed."
    exit 0
  fi
  if ! have_systemd; then
    warn "SMS Gate needs systemd; skipping it. Set SMS_GATE_* in ${ENV_FILE} to use another SMS Gate server."
    exit 1
  fi
  ensure_gateway_settings
  warn_unless_https

  local changed="" name current pinned status=0
  for name in server dashboard; do
    pinned=$(pinned_version "$name")
    current=$(installed_version "$name")
    [[ "$current" != "$pinned" ]] || continue
    if install_release "$name"; then
      changed=yes
    elif [[ -z "$current" ]]; then
      exit 1
    else
      warn "keeping SMS Gate ${name} ${current}."
    fi
  done
  ensure_account
  ensure_database "$mode" >/dev/null || status=$?
  if ((status == 2)); then
    exit 0
  elif ((status != 0)); then
    exit 1
  fi
  if [[ "$mode" == local ]]; then
    changed+=$(ensure_mariadb_encryption || true)
  fi
  changed+=$(render_config "$mode")
  changed+=$(write_units)

  systemctl daemon-reload
  if [[ -n "$changed" ]]; then
    systemctl enable "${SMS_GATE_UNITS[@]}" >/dev/null 2>&1
    systemctl restart "${SMS_GATE_UNITS[@]}"
  else
    systemctl enable --now "${SMS_GATE_UNITS[@]}" >/dev/null 2>&1
  fi
  wait_for_sms_gate || { warn "SMS Gate did not start; see 'journalctl -u sms-gate'."; exit 1; }
  encrypt_sms_gate_tables
  warn_if_push_relay_used
  write_phone_setup
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  main "$@"
fi
