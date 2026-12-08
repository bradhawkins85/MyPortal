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

public_url() { printf '%s%s' "$(portal_origin)" "$SMS_GATE_PUBLIC_PATH"; }

phone_server_address() { printf '%s/api/mobile/v1' "$(public_url)"; }

warn_unless_https() {
  [[ "$(portal_origin)" == https://* ]] \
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
  env_default SMS_GATE_PUBLIC_URL "$(public_url)"
  env_default SMS_GATE_E2E_PASSPHRASE "$(phone_code)"
  if [[ -z "$(env_value SMS_GATE_PRIVATE_TOKEN)" ]]; then
    secret_default "$SMS_GATE_SECRETS" SMS_GATE_PRIVATE_TOKEN "$(phone_code)"
  fi
  secret_default "$SMS_GATE_SECRETS" SMS_GATE_JWT_SECRET "$(urlsafe_secret 48)"
  secret_default "$SMS_GATE_SECRETS" SMS_GATE_DB_PASSWORD "$(urlsafe_secret 32)"
}

main() {
  ENV_FILE="${1:?Usage: provision_sms_gate.sh ENV_FILE}"
  ensure_myportal_sms_keys
  if ! managed_sms_gate; then
    info "SMS Gate provisioning skipped: SMS_GATE_PROVISION is disabled or SMS_GATE_URL points to another server."
    exit 0
  fi
  if [[ "$(database_mode)" == sqlite ]]; then
    info "SMS Gate needs MySQL or MariaDB; MyPortal uses SQLite, so SMS Gate was not installed."
    exit 0
  fi
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  main "$@"
fi
