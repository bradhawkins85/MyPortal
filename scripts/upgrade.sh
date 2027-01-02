#!/usr/bin/env bash
# Atomic blue/green release deployment.  The checkout containing this script is
# a control repository only: serving processes never execute from it.
set -Eeuo pipefail
umask 027

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
PROJECT_ROOT=${MYPORTAL_CONTROL_ROOT:-$(cd "${SCRIPT_DIR}/.." && pwd)}
SERVICE_USER="myportal"
# shellcheck source=lib/python_runtime.sh
source "${SCRIPT_DIR}/lib/python_runtime.sh"

# The coordinator runs as root, while the control checkout is frequently owned
# by the administrator who cloned it. Git refuses to operate on repositories
# owned by another user unless they are listed in safe.directory; the
# GIT_CONFIG_* variables add that setting for this process only.
export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=safe.directory GIT_CONFIG_VALUE_0="$PROJECT_ROOT"

# The application writes update requests below its release's var/state, which
# every immutable release links to the shared state directory. Checkouts that
# predate the immutable-release layout keep the flag inside the checkout.
if [[ -d "${MYPORTAL_SHARED_ROOT:-/opt/myportal/shared}/state" ]]; then
  SYSTEM_UPDATE_FLAG_FILE="${MYPORTAL_SHARED_ROOT:-/opt/myportal/shared}/state/system_update.flag"
else
  SYSTEM_UPDATE_FLAG_FILE="${PROJECT_ROOT}/var/state/system_update.flag"
fi

# The flag pauses mail import while an update is waiting to be applied.  A
# failed coordinator run is terminal for that request, so never leave the flag
# behind and indefinitely block IMAP or Microsoft 365 imports.  The cron
# wrapper also clears consumed flags, but this trap covers direct invocations
# and failures that abort before control returns to the wrapper.
clear_update_flag_on_failure() {
  local status=$?
  trap - EXIT
  if ((status != 0)) && [[ "${MIGRATION_MAINTENANCE_ACTIVE:-false}" == true ]]; then
    write_migration_maintenance_state failed true \
      "Upgrade failed during maintenance. Workers remain paused; repair the error and retry the upgrade." || true
  fi
  if ((status != 0)) && [[ -e "$SYSTEM_UPDATE_FLAG_FILE" || -L "$SYSTEM_UPDATE_FLAG_FILE" ]]; then
    rm -f -- "$SYSTEM_UPDATE_FLAG_FILE"
    echo "Upgrade aborted with status ${status}; cleared pending update flag ${SYSTEM_UPDATE_FLAG_FILE}." >&2
  fi
  exit "$status"
}

trap clear_update_flag_on_failure EXIT

resolve_environment_file() {
  local system_env="${1:-/etc/myportal.env}" selected
  if [[ -n "${MYPORTAL_ENV_FILE:-}" ]]; then
    selected="$MYPORTAL_ENV_FILE"
  elif [[ -f "$system_env" ]]; then
    # This is the EnvironmentFile used by deploy/systemd/myportal@.service.
    # Migrations must use the same credentials as the serving application.
    selected="$system_env"
  else
    # Backward compatibility for installations created by the legacy installer.
    selected="${PROJECT_ROOT}/.env"
  fi

  # Resolve symlink chains as well as relative paths. Otherwise invoking this
  # script through /opt/myportal/current can chain one release's .env to the
  # previous release instead of the persistent deployment configuration.
  python3 -c 'from pathlib import Path; import sys; print(Path(sys.argv[1]).resolve())' "$selected"
}

VENV_DIR="${PROJECT_ROOT}/.venv" # retained only to find the coordinator Python
ENV_FILE=$(resolve_environment_file)
RELEASE_ROOT="${MYPORTAL_RELEASE_ROOT:-/opt/myportal/releases}"
SHARED_ROOT="${MYPORTAL_SHARED_ROOT:-/opt/myportal/shared}"
INSTANCE_ROOT="${MYPORTAL_INSTANCE_ROOT:-/opt/myportal/instances}"
CURRENT_LINK="${MYPORTAL_CURRENT_LINK:-/opt/myportal/current}"
UPSTREAM_FILE="${MYPORTAL_NGINX_UPSTREAM_FILE:-/etc/nginx/conf.d/myportal-active.inc}"
READY_TIMEOUT="${MYPORTAL_READY_TIMEOUT:-60}"
READY_REQUEST_TIMEOUT="${MYPORTAL_READY_REQUEST_TIMEOUT:-10}"
DRAIN_SECONDS="${MYPORTAL_DRAIN_SECONDS:-15}"
SMOKE_PATH="${MYPORTAL_SMOKE_PATH:-/healthz}"
SYSTEM_UPDATE_STATUS_FILE="${SHARED_ROOT}/state/system_update.status"
PUBLISHED_REVISION_FILE="${SHARED_ROOT}/state/published_revision"
# shared/state is writable by the service account (root:myportal 0770), which
# can create, rename or symlink any entry in it. Root-only artifacts (the
# deployment plan, the lock, staged status files) therefore live in this
# root-owned 0700 directory, and files the application must read are
# published into shared/state with install(1), which replaces a planted
# symlink instead of writing through it.
UPDATER_STATE_DIR="${MYPORTAL_UPDATER_STATE_DIR:-/var/lib/myportal-updater}"
UPDATE_CRON_FILE="${MYPORTAL_UPDATE_CRON_FILE:-/etc/cron.d/myportal-update}"
REQUESTED_UPGRADE_MODE="rolling"
RESTART_MODE="rolling"
UPGRADE_READY_WAIT_SECONDS=0
DEPLOYMENT_PLAN='{}'
DEPLOYMENT_PLAN_FILE=""
DEPLOYMENT_ACTION="staged-cutover"
DEPLOYMENT_REASON="planner_not_run"
STEP_REPORT=""
TRAY_ARTIFACT_ROOT="${MYPORTAL_TRAY_ARTIFACT_ROOT:-${SHARED_ROOT}/artifacts/tray}"
TRAY_ARTIFACTS_AVAILABLE=false
FEATURE_PACK_RELOAD_TIMEOUT="${MYPORTAL_FEATURE_PACK_RELOAD_TIMEOUT:-60}"
MIGRATION_MAINTENANCE_ACTIVE=false

usage() {
  cat <<'EOF'
Usage: upgrade.sh [--rolling] [--graceful | --restart] [--auto-fallback]

All update modes use the safe immutable blue/green release procedure. Legacy
mode flags remain accepted for callers, but never update a live checkout.
EOF
}

# Kept for re-running the updated script once the control checkout moves.
UPGRADE_ARGS=("$@")
while (($#)); do
  case "$1" in
    --rolling|--graceful|--restart) REQUESTED_UPGRADE_MODE="${1#--}" ;;
    --auto-fallback) : ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done

resolve_requested_upgrade_mode() { printf '%s' "${APP_UPGRADE_MODE:-$REQUESTED_UPGRADE_MODE}"; }
resolve_effective_upgrade_mode() { printf '%s' rolling; }

ensure_updater_state_dir() {
  if [[ -L "$UPDATER_STATE_DIR" ]]; then
    echo "Refusing to use symlinked updater state directory ${UPDATER_STATE_DIR}." >&2
    return 1
  fi
  [[ -d "$UPDATER_STATE_DIR" ]] || install -d -m 0700 "$UPDATER_STATE_DIR"
  if [[ $EUID -eq 0 ]]; then
    chown root:root "$UPDATER_STATE_DIR"
  fi
  chmod 0700 "$UPDATER_STATE_DIR"
}

# Copy a root-staged file into the service-writable state directory. install
# unlinks an existing destination (including a planted symlink) and creates
# the file exclusively; the final rename replaces the directory entry and
# never follows a symlink either.
publish_state_file() {
  local source="$1" destination="$2" staging owner=()
  staging="$(dirname "$destination")/.$(basename "$destination").$$.tmp"
  if [[ $EUID -eq 0 ]] && getent group "$SERVICE_USER" >/dev/null 2>&1; then
    owner=(-o root -g "$SERVICE_USER")
  fi
  install -m 0640 ${owner[@]+"${owner[@]}"} "$source" "$staging" && mv -Tf "$staging" "$destination"
}

# Values interpolated into the key=value status file must stay on one line.
single_line() { printf '%s' "${1//[$'\r\n']/ }"; }

write_upgrade_status() {
  local status="$1" message reason
  message=$(single_line "$2")
  reason=$(single_line "${3:-immutable_release}")
  mkdir -p "$(dirname "$SYSTEM_UPDATE_STATUS_FILE")"
  ensure_updater_state_dir
  local tmp="${UPDATER_STATE_DIR}/system_update.status.$$"
  cat >"$tmp" <<EOF
started_at=${UPGRADE_STARTED_AT}
finished_at=$(date --iso-8601=seconds)
status=${status}
mode=${RESTART_MODE}
requested_mode=${REQUESTED_UPGRADE_MODE}
reason=${reason}
deployment_plan=$(single_line "$DEPLOYMENT_PLAN")
steps=${STEP_REPORT}
message=${message}
ready_wait_seconds=${UPGRADE_READY_WAIT_SECONDS}
EOF
  chmod 600 "$tmp"
  # Reporting is best-effort: a status file the application tampered with
  # must not abort (or roll back) an otherwise healthy deployment.
  if ! publish_state_file "$tmp" "$SYSTEM_UPDATE_STATUS_FILE"; then
    echo "WARNING: could not publish upgrade status to ${SYSTEM_UPDATE_STATUS_FILE}." >&2
  fi
  rm -f -- "$tmp"
}

record_published_revision() {
  # Publishing templates or static files, reloading feature packs, applying an
  # additive migration or a no-op leaves the serving workers running from an
  # older release, whose version.txt still names that older revision. Record
  # which releases' running workers now carry the target so the System updates
  # page stops offering it again. The list is kept in the root-only state
  # directory (the service account can rewrite shared/state) and accumulates
  # until a cutover restarts the workers on a release of their own.
  local target="$1" record="${UPDATER_STATE_DIR}/published_revision" release revision tmp
  local bases=()
  ensure_updater_state_dir
  if [[ -f "$record" ]]; then
    read -r -a bases < <(sed -n 's/^bases=//p' "$record") || true
  fi
  for release in "$PREVIOUS_RELEASE" "$(readlink -f "$INSTANCE_ROOT/$(read_active)" 2>/dev/null || true)"; do
    revision="${release##*/}"
    [[ "$revision" =~ ^[0-9a-f]{40}$ ]] && bases+=("$revision")
  done
  ((${#bases[@]})) || return 0
  tmp="${record}.$$"
  printf 'revision=%s\nbases=%s\n' "$target" "$(printf '%s\n' "${bases[@]}" | sort -u | tr '\n' ' ' | sed 's/ $//')" >"$tmp"
  chmod 600 "$tmp"
  mv -f "$tmp" "$record"
  publish_state_file "$record" "$PUBLISHED_REVISION_FILE" \
    || echo "WARNING: could not publish the deployed revision to ${PUBLISHED_REVISION_FILE}." >&2
}

clear_published_revision() {
  # A cutover starts the workers on the target's own release.
  rm -f -- "${UPDATER_STATE_DIR}/published_revision" "$PUBLISHED_REVISION_FILE"
}

record_step() {
  local name="$1" outcome="$2" reason="$3" duration="${4:-0}"
  local entry="${name}:${outcome}:${reason}:${duration}s"
  [[ -z "$STEP_REPORT" ]] && STEP_REPORT="$entry" || STEP_REPORT="${STEP_REPORT};${entry}"
  echo "Upgrade step ${name}: ${outcome} (${reason}, ${duration}s)." >&2
}

cleanup_old_releases() {
  # Cleanup is deliberately best-effort: an inability to reclaim disk space
  # must not turn an otherwise verified deployment into a reported failure.
  # Feature-pack and migration-only deployments move links without restarting
  # workers, so the script also keeps every slot's target and any release a
  # running process still works from.
  if ! python3 "${SCRIPT_DIR}/cleanup_releases.py" "$RELEASE_ROOT" "$CURRENT_LINK" --retain 3 \
      --protect "$INSTANCE_ROOT/blue" --protect "$INSTANCE_ROOT/green"; then
    echo "WARNING: post-deployment release cleanup failed; deployment remains successful." >&2
  fi
}

# The plan lists every changed path. A first deployment diffs from the empty
# tree, which makes the JSON far larger than the kernel's 128 KiB limit for a
# single argument, so helpers read it from a file rather than from argv.
plan_field() {
  python3 -c 'import json,sys; print(json.load(open(sys.argv[1], encoding="utf-8"))[sys.argv[2]])' \
    "$DEPLOYMENT_PLAN_FILE" "$1"
}

generate_deployment_plan() {
  local base="$1" target="$2"
  # Root re-reads the plan (including changed_paths used to publish files), so
  # it must never live where the service account could replace it.
  ensure_updater_state_dir
  DEPLOYMENT_PLAN_FILE="${UPDATER_STATE_DIR}/deployment_plan.json"
  rm -f -- "${SHARED_ROOT}/state/deployment_plan.json"  # legacy location
  python3 "${SCRIPT_DIR}/../app/services/deployment_plan.py" "$base" "$target" >"$DEPLOYMENT_PLAN_FILE"
  DEPLOYMENT_PLAN=$(<"$DEPLOYMENT_PLAN_FILE")
  DEPLOYMENT_ACTION=$(plan_field action)
  DEPLOYMENT_REASON=$(plan_field reason)
  case "$DEPLOYMENT_ACTION" in
    no-op|static-publish|template-reload|feature-pack-reload|tray-publish|migration-only|staged-cutover) ;;
    *) echo "Deployment planner returned an unknown action: ${DEPLOYMENT_ACTION}" >&2; return 1 ;;
  esac
  if [[ ! "$DEPLOYMENT_REASON" =~ ^[A-Za-z0-9_.-]{1,128}$ ]]; then
    echo "Deployment planner returned an invalid reason." >&2
    return 1
  fi
}

force_staged_cutover() {
  DEPLOYMENT_ACTION="staged-cutover"
  DEPLOYMENT_REASON="$1"
  python3 - "$DEPLOYMENT_PLAN_FILE" "$DEPLOYMENT_REASON" <<'PY'
import json
import sys
from pathlib import Path

path = Path(sys.argv[1])
plan = json.loads(path.read_text())
plan.update(action="staged-cutover", reason=sys.argv[2], requires_worker_reload=True)
path.write_text(json.dumps(plan))
PY
  DEPLOYMENT_PLAN=$(<"$DEPLOYMENT_PLAN_FILE")
}

serving_worker_count() {
  # Read from the live service's command line, because the environment file may
  # have changed since it started. Prints nothing when it cannot be determined.
  local pid
  pid=$(systemctl show --property=MainPID --value "myportal@$(read_active).service" 2>/dev/null) || return 0
  [[ "$pid" =~ ^[1-9][0-9]*$ && -r "${PROC_ROOT:-/proc}/${pid}/cmdline" ]] || return 0
  tr '\0' '\n' <"${PROC_ROOT:-/proc}/${pid}/cmdline" | awk 'previous == "--workers" { print; exit } { previous = $0 }' || true
}

# changed_paths come from git, but they become filesystem paths below root-
# owned trees, so refuse anything that could leave the destination.
validate_relative_path() {
  local path="$1"
  case "$path" in
    ""|/*|*$'\n'*|*$'\r'*) return 1 ;;
  esac
  case "/${path}/" in
    */../*|*/./*|*//*) return 1 ;;
  esac
}

resolve_plan_base() {
  local release="$1" revision="${1##*/}"

  # The control checkout is not evidence of what is serving. In particular,
  # package upgrades can advance that checkout before the immutable-release
  # layout has created /opt/myportal/current. Comparing origin/main with HEAD
  # in that state incorrectly produces a no-op and leaves the old service in
  # place. Use a deployed release only when its directory name is a real commit;
  # otherwise diff from Git's empty tree so the first immutable deployment is
  # deliberately planned as a full, fail-closed cutover.
  if [[ -n "$release" && "$revision" =~ ^[0-9a-f]{40}$ ]] && \
     git cat-file -e "${revision}^{commit}" 2>/dev/null; then
    printf '%s' "$revision"
    return
  fi

  git hash-object -t tree /dev/null
}

publish_paths_without_worker_reload() {
  local revision="$1" category="$2" destination release path
  destination="${SHARED_ROOT}/published/${category}/${revision}"
  rm -rf "$destination"
  mkdir -p "$destination"
  while IFS= read -r path; do
    [[ -n "$path" ]] || continue
    if ! validate_relative_path "$path"; then
      echo "Refusing to publish unsafe path from the deployment plan: ${path}" >&2
      return 1
    fi
    mkdir -p "$destination/$(dirname "$path")"
    git show "${revision}:${path}" >"$destination/$path"
    for release in "$(readlink -f "$INSTANCE_ROOT/blue" 2>/dev/null || true)" \
                   "$(readlink -f "$INSTANCE_ROOT/green" 2>/dev/null || true)"; do
      [[ -n "$release" && -d "$release" ]] || continue
      mkdir -p "$release/$(dirname "$path")"
      chmod u+w "$release" "$release/$(dirname "$path")" 2>/dev/null || true
      install -m 0644 "$destination/$path" "$release/$path"
    done
  done < <(python3 -c 'import json,sys; p=json.load(open(sys.argv[1], encoding="utf-8")); c=sys.argv[2]; prefixes={"static":"app/static/","template":"app/templates/","feature_pack":"app/features/","tray":"tray/"}; print("\n".join(x for x in p["changed_paths"] if x.startswith(prefixes[c])))' "$DEPLOYMENT_PLAN_FILE" "$category")
  ln -sfn "$destination" "${SHARED_ROOT}/published/${category}/current"
}

validate_origin_remote() {
  local url="$1"
  case "$url" in
    https://github.com/*|git@github.com:*|ssh://git@github.com/*) ;;
    *) echo "Refusing automatic update from untrusted origin: $url" >&2; return 1 ;;
  esac
  if [[ "$url" =~ ^https://[^/@]+:[^/@]+@ ]]; then
    echo "Refusing credential-bearing HTTPS remotes" >&2; return 1
  fi
}

validate_required_configuration() {
  local missing
  missing=$(ENV_CONFIG_FILE="$ENV_FILE" python3 - <<'PY'
import os
from pathlib import Path

required = ("SESSION_SECRET", "TOTP_ENCRYPTION_KEY")
values = dict(os.environ)
env_file = Path(os.environ["ENV_CONFIG_FILE"])

if env_file.is_file():
    for raw_line in env_file.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.removeprefix("export ").split("=", 1)
        name, value = name.strip(), value.strip()
        if name not in values:
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            values[name] = value

print(" ".join(name for name in required if not values.get(name)))
PY
  )
  if [[ -n "$missing" ]]; then
    echo "Missing required application configuration: ${missing}." >&2
    echo "Set the values in ${ENV_FILE} (or export them) before running the upgrade." >&2
    return 1
  fi
}

atomic_link() {
  local target="$1" link="$2" tmp
  tmp="${link}.new.$$"
  mkdir -p "$(dirname "$link")"
  ln -s "$target" "$tmp"
  mv -Tf "$tmp" "$link"
}

instance_port() { [[ "$1" == blue ]] && printf 8001 || printf 8002; }

write_upstream_file() {
  local active="$1" inactive="$2" tmp="${UPSTREAM_FILE}.new.$$"
  mkdir -p "$(dirname "$UPSTREAM_FILE")"
  # max_fails=0: the other slot is down, so there is nothing to fail over to.
  # Counting failures would turn one failed request (a worker restarting, a
  # slow report) into seconds of 502s for every request, including the health
  # checks of a load balancer in front, which then drops the whole portal.
  printf 'server 127.0.0.1:%s max_fails=0;\nserver 127.0.0.1:%s down;\n' \
    "$(instance_port "$active")" "$(instance_port "$inactive")" >"$tmp"
  chmod 644 "$tmp"
  mv -f "$tmp" "$UPSTREAM_FILE"
}

write_upstream() {
  write_upstream_file "$1" "$2"
  nginx -t
  nginx -s reload
}

read_active() {
  if [[ -f "$UPSTREAM_FILE" ]] && grep -q "127.0.0.1:8002 max_fails" "$UPSTREAM_FILE"; then
    printf green
  else
    printf blue
  fi
}

wait_for_version() {
  local port="$1" expected="$2" elapsed=0 body="" reported="<unavailable>" last_body="no response" failure="no_response"
  local endpoint="http://127.0.0.1:${port}/readyz"
  while ((elapsed < READY_TIMEOUT)); do
    # Startup can make the readiness handler slower than its steady-state
    # response time (notably while database pools and feature packs settle).
    # Allow an individual request enough time to finish while retaining the
    # outer retry window for connection-refused and not-ready responses.
    body=$(curl -fsS --max-time "$READY_REQUEST_TIMEOUT" "$endpoint" 2>/dev/null || true)
    if [[ -n "$body" ]]; then
      last_body="$body"
      failure="bad_release_metadata"
    fi
    reported=$(python3 -c 'import json,sys
try:
    payload=json.loads(sys.argv[1])
except (json.JSONDecodeError, TypeError):
    print("<invalid-or-empty-response>")
else:
    print(payload.get("version", "<missing>") if isinstance(payload, dict) else "<invalid-response>")
' "$body")
    if [[ "$reported" != "<invalid-or-empty-response>" && "$reported" != "<invalid-response>" && "$reported" != "<missing>" ]]; then
      failure="stale_version"
    fi
    if python3 -c 'import json,sys
try:
    payload=json.loads(sys.argv[1])
except (json.JSONDecodeError, TypeError):
    raise SystemExit(1)
if not isinstance(payload, dict):
    raise SystemExit(1)
raise SystemExit(not (payload.get("status") == "ok" and payload.get("version") == sys.argv[2]))
' "$body" "$expected"; then
      return 0
    fi
    sleep 1; ((elapsed+=1))
  done
  echo "Instance version verification failed: cause=${failure} endpoint=${endpoint} expected=${expected} reported=${reported}" >&2
  echo "last readiness response: ${last_body}" >&2
  echo "Verification command: curl -fsS --max-time ${READY_REQUEST_TIMEOUT} ${endpoint}" >&2
  return 1
}

restart_instance_on_release() {
  local instance="$1" release="$2" port assigned pid process_release attempts=0
  port=$(instance_port "$instance")
  assigned=$(readlink -f "$INSTANCE_ROOT/$instance" 2>/dev/null || true)
  if [[ "$assigned" != "$release" ]]; then
    echo "Instance restart failed: cause=wrong_instance_target instance=${instance} expected=${release} assigned=${assigned:-<missing>}" >&2
    return 1
  fi

  # A plain restart can overlap with orphaned or asynchronously stopping
  # workers. Stop first and prove that the slot's port is no longer served;
  # otherwise an old worker can satisfy readiness with a stale revision.
  if ! systemctl stop "myportal@${instance}.service"; then
    echo "Instance restart failed: cause=failed_restart phase=stop instance=${instance}" >&2
    return 1
  fi
  if curl -fsS --max-time 2 "http://127.0.0.1:${port}/healthz" >/dev/null 2>&1; then
    echo "Instance restart failed: cause=stale_listener instance=${instance} port=${port}; an unmanaged process is still serving the slot" >&2
    return 1
  fi
  if ! systemctl start "myportal@${instance}.service"; then
    echo "Instance restart failed: cause=failed_restart phase=start instance=${instance}" >&2
    systemctl status --no-pager "myportal@${instance}.service" >&2 || true
    return 1
  fi
  if ! systemctl is-active --quiet "myportal@${instance}.service"; then
    echo "Instance restart failed: cause=failed_restart phase=inactive_after_start instance=${instance}" >&2
    systemctl status --no-pager "myportal@${instance}.service" >&2 || true
    return 1
  fi

  while ((attempts < 5)); do
    pid=$(systemctl show --property MainPID --value "myportal@${instance}.service")
    process_release=$(readlink -f "/proc/${pid}/cwd" 2>/dev/null || true)
    [[ -n "$pid" && "$pid" != 0 && "$process_release" == "$release" ]] && break
    sleep 1
    ((attempts+=1))
  done
  if [[ -z "$pid" || "$pid" == 0 || "$process_release" != "$release" ]]; then
    echo "Instance restart failed: cause=wrong_instance_target instance=${instance} expected=${release} pid=${pid:-<missing>} process_release=${process_release:-<unavailable>}" >&2
    return 1
  fi
  echo "Started ${instance} from ${process_release} (pid=${pid}, port=${port})." >&2
}

smoke_test() {
  local port="$1" expected="$2" headers body
  headers=$(mktemp); body=$(mktemp)
  curl -fsS --max-time 10 -D "$headers" -o "$body" "http://127.0.0.1:${port}${SMOKE_PATH}"
  rm -f "$headers" "$body"
  wait_for_version "$port" "$expected"
}

make_dependency_layer_service_readable() {
  local layer="$1"
  [[ -d "$layer" ]] || return 1
  # The upgrade runs as root under umask 027, while systemd runs the release as
  # myportal. The release's .venv is a symlink into this shared layer, so
  # hardening only the release tree does not make its interpreter executable.
  # Preserve owner write access so the root-owned cache can still be refreshed or
  # replaced while locking the service user to read-only traversal.
  chmod u+rwx,go+rx "${SHARED_ROOT}/dependency-layers" "$layer"
  find "$layer" -type d -exec chmod u+rwx,go+rx {} +
  find "$layer" -type f -exec chmod u+rw,go+rX {} +
  # The service account only needs traversal and execution; the metastore file
  # used to recognise a verified layer must remain writable by the owner that
  # refreshes or removes the cache.
  chmod u+rw,go+r "${layer}/.verified" 2>/dev/null || true
}

install_dependencies() {
  local release="$1" key layer staging start=$SECONDS
  local lock="${release}/requirements.lock"
  [[ -s "$lock" ]] || { echo "Required dependency lock is missing: ${lock}" >&2; return 1; }
  key=$(cat "${release}/pyproject.toml" "$lock"; "${RUNTIME_PYTHON:-python3}" -c 'import sys; print(sys.implementation.name, *sys.version_info[:2])')
  key=$(printf '%s' "$key" | sha256sum | awk '{print $1}')
  layer="${SHARED_ROOT}/dependency-layers/${key}"
  mkdir -p "${SHARED_ROOT}/dependency-layers"
  # Repair cached layers created by older upgrades before testing or reusing
  # them. Root being able to execute Python did not prove the service user
  # could traverse and execute the symlink target.
  [[ ! -d "$layer" ]] || make_dependency_layer_service_readable "$layer"
  if [[ -x "${layer}/bin/python" && -f "${layer}/.verified" ]] && \
     (cd "$release" && "${layer}/bin/python" -m pip check >/dev/null && "${layer}/bin/python" -c 'import uvicorn'); then
    ln -s "$layer" "${release}/.venv"
    record_step dependency_layer hit "verified_${key}" "$((SECONDS-start))"
    return 0
  fi
  rm -rf "$layer"
  staging="${layer}.staging.$$"
  rm -rf "$staging"
  "${RUNTIME_PYTHON:-python3}" -m venv "$staging"
  # Use the venv's bundled pip. Packaging tools are never upgraded as part of
  # deployment, and every runtime dependency comes from the committed lock.
  "$staging/bin/python" -m pip install --disable-pip-version-check --requirement "$lock"
  (cd "$release" && "$staging/bin/python" -m pip check && "$staging/bin/python" -c 'import uvicorn')
  printf '%s\n' "$key" >"$staging/.verified"
  mv "$staging" "$layer"
  make_dependency_layer_service_readable "$layer"
  ln -s "$layer" "${release}/.venv"
  record_step dependency_layer miss "lock_or_interpreter_${key}" "$((SECONDS-start))"
}

validate_tray_artifacts() {
  local revision="$1" source start=$SECONDS artifact
  source="${TRAY_ARTIFACT_ROOT}/${revision}"
  [[ -f "${source}/SHA256SUMS" ]] || { echo "Tray checksum manifest missing for ${revision}" >&2; return 1; }
  [[ -f "${source}/REVISION" && "$(tr -d '\r\n' <"${source}/REVISION")" == "$revision" ]] || {
    echo "Tray artifacts are stale or do not identify revision ${revision}" >&2; return 1;
  }
  for artifact in myportal-tray.msi myportal-tray.pkg; do
    [[ -s "${source}/${artifact}" ]] || { echo "Required tray artifact missing: ${artifact}" >&2; return 1; }
    grep -Eq "(^|[[:space:]])${artifact}$" "${source}/SHA256SUMS" || {
      echo "Tray checksum manifest does not contain ${artifact}" >&2; return 1;
    }
  done
  grep -Eq '(^|[[:space:]])REVISION$' "${source}/SHA256SUMS" || {
    echo "Tray checksum manifest does not contain REVISION" >&2; return 1;
  }
  (cd "$source" && sha256sum --check --strict SHA256SUMS)
  record_step tray_artifacts verified "tray_inputs_changed_${revision}" "$((SECONDS-start))"
}

prepare_tray_artifacts() {
  local revision="$1" source
  source="${TRAY_ARTIFACT_ROOT}/${revision}"

  # The supported release workflows publish installers directly to GitHub
  # Releases. A deployment host therefore normally has no revision-specific CI
  # bundle to validate. Preserve validation for installations that explicitly
  # stage such a bundle, but do not make an absent optional bundle block the
  # application upgrade.
  if [[ ! -e "$source" ]]; then
    TRAY_ARTIFACTS_AVAILABLE=false
    record_step tray_artifacts skipped "github_release_delivery_${revision}" 0
    return 0
  fi

  validate_tray_artifacts "$revision"
  TRAY_ARTIFACTS_AVAILABLE=true
}

publish_tray_artifacts() {
  local revision="$1" destination
  destination="${SHARED_ROOT}/published/tray/${revision}"
  rm -rf "$destination"
  mkdir -p "$destination"
  cp -a "${TRAY_ARTIFACT_ROOT}/${revision}/." "$destination/"
  ln -sfn "$destination" "${SHARED_ROOT}/published/tray/current"
}

install_blue_green_service_unit() {
  local release="$1"
  local source_unit="${release}/deploy/systemd/myportal@.service"
  local installed_unit="/etc/systemd/system/myportal@.service"

  if [[ ! -r "$source_unit" ]]; then
    echo "Blue/green systemd unit is missing from release: ${source_unit}" >&2
    return 1
  fi
  if [[ "${EUID:-$(id -u)}" != 0 ]]; then
    echo "Blue/green service setup requires root. Re-run the upgrade with sudo." >&2
    return 1
  fi

  # Older installations have only myportal.service. Install (or update) the
  # instance template before attempting to start either deployment slot.
  install -m 0644 "$source_unit" "$installed_unit"
  systemctl daemon-reload
  # A duplicated unit suffix creates the template instance "blue.service" or
  # "green.service". The unit intentionally rejects that invalid instance with
  # EX_USAGE (64), so remove any stale malformed units before enabling the
  # canonical blue/green names.
  systemctl disable --now myportal@blue.service.service myportal@green.service.service >/dev/null 2>&1 || true
  systemctl reset-failed myportal@blue.service.service myportal@green.service.service >/dev/null 2>&1 || true
  systemctl enable myportal@blue.service myportal@green.service >/dev/null
  if ! systemctl cat myportal@.service >/dev/null; then
    echo "Unable to register myportal@.service; check systemd and ${installed_unit}." >&2
    return 1
  fi
}

install_nginx_site() {
  local source_config="$1" installed_config="$2"
  if [[ -e /proc/net/if_inet6 ]]; then
    install -m 0644 "$source_config" "$installed_config"
  else
    # nginx refuses to start when asked to listen on [::] and the kernel has
    # IPv6 disabled, which is common for LXC containers and hardened VMs.
    sed '/listen[[:space:]]*\[::\]/d' "$source_config" >"${installed_config}.new.$$"
    chmod 0644 "${installed_config}.new.$$"
    mv -f "${installed_config}.new.$$" "$installed_config"
    echo "IPv6 is unavailable; installed ${installed_config} with IPv4 listeners only." >&2
  fi
}

install_blue_green_nginx_config() {
  local release="$1" active="$2" inactive="$3"
  local source_config="${release}/deploy/nginx/myportal-bluegreen.conf"
  local available_dir="/etc/nginx/sites-available"
  local enabled_dir="/etc/nginx/sites-enabled"
  local installed_config

  if [[ ! -r "$source_config" ]]; then
    echo "Blue/green nginx configuration is missing from release: ${source_config}" >&2
    return 1
  fi
  if [[ "${EUID:-$(id -u)}" != 0 ]]; then
    echo "Blue/green nginx setup requires root. Re-run the upgrade with sudo." >&2
    return 1
  fi

  # Debian-family packages use sites-available/sites-enabled, while other
  # nginx packages load conf.d directly. Install into the layout nginx already
  # provides instead of requiring a manual proxy setup after the workers start.
  if [[ -d "$available_dir" && -d "$enabled_dir" ]]; then
    installed_config="${available_dir}/myportal.conf"
    install_nginx_site "$source_config" "$installed_config"
    ln -sfn "$installed_config" "${enabled_dir}/myportal.conf"
    # The packaged "Welcome to nginx" site is the default_server for port 80
    # and would answer every request instead of MyPortal. Disable only the
    # unmodified package link; a customised default site is left alone.
    if [[ -L "${enabled_dir}/default" && "$(readlink -f "${enabled_dir}/default")" == "${available_dir}/default" ]]; then
      rm -f "${enabled_dir}/default"
      echo "Disabled the packaged nginx default site so MyPortal serves port 80." >&2
    fi
  else
    installed_config="/etc/nginx/conf.d/myportal.conf"
    install -d -m 0755 "$(dirname "$installed_config")"
    install_nginx_site "$source_config" "$installed_config"
  fi

  # The include is mandatory for nginx -t. Point it at the already validated
  # candidate so a first-time nginx start cannot expose a dead legacy backend.
  write_upstream_file "$active" "$inactive"
  nginx -t
  systemctl enable --now nginx
}

make_release_service_readable() {
  local release="$1"
  # Releases are commonly prepared by root with umask 027. The service runs as
  # the unprivileged myportal user, so every directory must be traversable and
  # regular files must be readable. Do not follow symlinks: in particular, the
  # protected environment file must retain its existing permissions.
  find "$release" -type d -exec chmod a+rx,a-w {} +
  find "$release" -type f -exec chmod a+rX,a-w {} +
}

prepare_shared_uploads() {
  local shared legacy name
  # tray-installers holds the tray MSI/pkg/DMG the app caches from GitHub
  # Releases into app/static/tray. Releases are read-only, so the cache must
  # live in shared storage like uploads or the download can never be saved.
  for name in private_uploads uploads tray-installers; do
    shared="${SHARED_ROOT}/${name}"
    case "$name" in
      private_uploads) legacy="${PROJECT_ROOT}/private_uploads" ;;
      uploads) legacy="${PROJECT_ROOT}/app/static/uploads" ;;
      tray-installers) legacy="${PROJECT_ROOT}/app/static/tray" ;;
    esac
    if [[ ! -d "$shared" ]]; then
      install -d -m 0750 -o myportal -g myportal "$shared"
      # Seed persistent storage for installations upgrading from the original
      # single-checkout layout. Never remove or replace the legacy data.
      if [[ -d "$legacy" ]]; then
        cp -a "$legacy"/. "$shared"/
      fi
    fi
    # Repair both ownership and owner permissions left by immutable-release
    # preparation or interrupted legacy deployments. chown alone does not make
    # a root-created 0555 directory writable by its new owner.
    chown -R myportal:myportal "$shared"
    find "$shared" -type d -exec chmod u+rwx {} +
  done
}

link_shared_uploads() {
  local release="$1"
  mkdir -p "${release}/app/static"
  rm -rf "${release}/private_uploads" "${release}/app/static/uploads" "${release}/app/static/tray"
  ln -s "${SHARED_ROOT}/private_uploads" "${release}/private_uploads"
  ln -s "${SHARED_ROOT}/uploads" "${release}/app/static/uploads"
  ln -s "${SHARED_ROOT}/tray-installers" "${release}/app/static/tray"
  # The target is the writable data store, but keep the link metadata owned by
  # the service account as well so ownership checks do not report these paths
  # as root-owned. -h prevents chown from dereferencing the links.
  chown -h myportal:myportal "${release}/private_uploads" "${release}/app/static/uploads" \
    "${release}/app/static/tray"
}

validate_release_uploads() {
  local release="$1" path expected
  while IFS='|' read -r path expected; do
    if [[ ! -L "$path" || "$(readlink -f "$path" 2>/dev/null || true)" != "$expected" ]]; then
      echo "Release upload path is not linked to persistent storage: ${path}" >&2
      return 1
    fi
    if ! runuser --user myportal -- test -w "$path"; then
      echo "Release upload path is not writable by the myportal service account: ${path}" >&2
      return 1
    fi
  done <<EOF
${release}/private_uploads|${SHARED_ROOT}/private_uploads
${release}/app/static/uploads|${SHARED_ROOT}/uploads
${release}/app/static/tray|${SHARED_ROOT}/tray-installers
EOF
}

repair_assigned_release_uploads() {
  local instance release path expected
  for instance in blue green; do
    release=$(readlink -f "${INSTANCE_ROOT}/${instance}" 2>/dev/null || true)
    [[ -n "$release" && -d "$release" && "$release" != "$RELEASE_DIR" ]] || continue

    chmod u+w "$release" "${release}/app" "${release}/app/static"
    while IFS='|' read -r path expected; do
      if [[ -d "$path" && ! -L "$path" ]]; then
        # Releases made by the older updater stored uploads locally. Preserve
        # files that are not already in shared storage before replacing the
        # directory; -n prevents an old slot overwriting newer shared files.
        cp -a -n "$path"/. "$expected"/
      fi
      rm -rf "$path"
      ln -s "$expected" "$path"
      chown -h myportal:myportal "$path"
    done <<EOF
${release}/private_uploads|${SHARED_ROOT}/private_uploads
${release}/app/static/uploads|${SHARED_ROOT}/uploads
${release}/app/static/tray|${SHARED_ROOT}/tray-installers
EOF
    chown -R myportal:myportal "${SHARED_ROOT}/private_uploads" "${SHARED_ROOT}/uploads" \
      "${SHARED_ROOT}/tray-installers"
    find "${SHARED_ROOT}/private_uploads" "${SHARED_ROOT}/uploads" "${SHARED_ROOT}/tray-installers" \
      -type d -exec chmod u+rwx {} +
    make_release_service_readable "$release"
    validate_release_uploads "$release"
  done
}

release_runtime_ready() {
  local release="$1"
  [[ -x "${release}/.venv/bin/python" ]] || return 1
  # Validate as the same unprivileged account used by systemd. A root-only
  # dependency layer passes an ordinary -x/import check but fails ExecStart
  # with status 126 (permission denied).
  runuser --user myportal -- "${release}/.venv/bin/python" -c 'import uvicorn' >/dev/null 2>&1
}

validate_release_metadata() {
  local revision="$1" release="$2" recorded
  recorded=$(tr -d '\r\n' <"$release/version.txt" 2>/dev/null || true)
  if [[ ! "$revision" =~ ^[0-9a-f]{40}$ || "${release##*/}" != "$revision" || "$recorded" != "$revision" ]]; then
    echo "Release preparation failed: cause=bad_release_metadata release=${release} expected=${revision} recorded=${recorded:-<missing>}" >&2
    return 1
  fi
}

prepare_release() {
  local revision="$1" release="$2" staging
  staging="${release}.staging.$$"
  mkdir -p "$RELEASE_ROOT" "$INSTANCE_ROOT" "$SHARED_ROOT/state" "$SHARED_ROOT/data"
  # The service needs to traverse deployment-owned parents to reach both the
  # instance symlink and its immutable release target.
  chmod a+rx "$RELEASE_ROOT" "$INSTANCE_ROOT" "$SHARED_ROOT"
  # Releases link var/ to the shared tree. The application records update
  # requests and feature-pack reload results in var/state and keeps runtime
  # data in var/data, so the service account must be able to write both.
  chgrp "$SERVICE_USER" "$SHARED_ROOT/state" "$SHARED_ROOT/data"
  chmod 0770 "$SHARED_ROOT/state" "$SHARED_ROOT/data"
  prepare_shared_uploads
  if [[ -e "$release" ]]; then
    # A previous attempt may have prepared this revision with missing or stale
    # configuration. Refresh only the symlink; never copy or regenerate secrets.
    if [[ -f "$ENV_FILE" && "$(readlink "$release/.env" 2>/dev/null || true)" != "$ENV_FILE" ]]; then
      ln -sfn "$ENV_FILE" "$release/.env"
    fi
    # A release may already exist after an interrupted attempt, and older
    # preparations retained the repository's timestamp-style version.txt.
    # Readiness verification compares against the Git revision, so repair the
    # generated release metadata before restarting either instance.
    chmod u+w "$release" "$release/version.txt" 2>/dev/null || true
    printf '%s\n' "$revision" >"$release/version.txt"
    chmod u+w "$release" "${release}/app" "${release}/app/static"
    link_shared_uploads "$release"
    # Older scripts moved a completed virtualenv from a temporary directory,
    # leaving console-script shebangs pointed at a path that no longer exists.
    # Rebuild only an unusable runtime; never mutate a healthy active release.
    if ! release_runtime_ready "$release"; then
      chmod -R u+w "$release"
      rm -rf "${release}/.venv"
      if ! install_dependencies "$release"; then
        make_release_service_readable "$release"
        return 1
      fi
    fi
    # Repair releases prepared with root-only traversal permissions before
    # retrying their service startup.
    make_release_service_readable "$release"
    validate_release_uploads "$release"
    validate_release_metadata "$revision" "$release"
    if ! release_runtime_ready "$release"; then
      echo "Release preparation failed: cause=runtime_not_executable_by_service_user release=${release} interpreter=${release}/.venv/bin/python" >&2
      return 1
    fi
    return 0
  fi
  rm -rf "$staging"; mkdir -p "$staging"
  git archive "$revision" | tar -x -C "$staging"
  printf '%s\n' "$revision" >"$staging/version.txt"
  # Settings resolves .env relative to the immutable release. Reuse the
  # installation's protected configuration rather than copying its secrets.
  if [[ -f "$ENV_FILE" ]]; then
    ln -s "$ENV_FILE" "$staging/.env"
  fi
  # Mutable state is shared, while code, templates, assets, and dependencies are
  # private to this revision.
  rm -rf "$staging/var"
  ln -s "$SHARED_ROOT" "$staging/var"
  link_shared_uploads "$staging"
  # Publish the code path before creating its virtualenv. Entry-point scripts
  # embed an absolute interpreter path and break if the venv is subsequently
  # renamed from the staging path to the release path.
  mv "$staging" "$release"
  if ! install_dependencies "$release"; then
    rm -rf "$release"
    return 1
  fi
  make_release_service_readable "$release"
  validate_release_uploads "$release"
  validate_release_metadata "$revision" "$release"
  if ! release_runtime_ready "$release"; then
    echo "Release preparation failed: cause=runtime_not_executable_by_service_user release=${release} interpreter=${release}/.venv/bin/python" >&2
    return 1
  fi
}

run_release_manage() {
  local release="$1"
  shift
  # Do not source .env in a shell: characters such as $, #, !, spaces, and
  # quotes must reach the application without expansion.  Disable dotenv
  # interpolation and make the protected file authoritative over any stale
  # DB_* values inherited by the upgrade process.
  ENV_CONFIG_FILE="$ENV_FILE" "${release}/.venv/bin/python" - \
    "${release}/manage.py" "$@" <<'PY'
import os
import sys

from dotenv import dotenv_values

env_file = os.environ["ENV_CONFIG_FILE"]
try:
    configured = dotenv_values(env_file, interpolate=False)
except (OSError, UnicodeError, ValueError) as exc:
    raise SystemExit(f"Unable to read application environment file {env_file}: {exc}") from None

for name, value in configured.items():
    if value is not None:
        os.environ[name] = value

os.execv(sys.executable, [sys.executable, *sys.argv[1:]])
PY
}

rollback() {
  local old_active="$1" new_instance="$2" old_instance_release="$3" upstream_switched="$4"
  echo "Deployment failed; restoring ${old_active}." >&2
  if [[ "${MIGRATION_MAINTENANCE_ACTIVE:-false}" == true ]]; then
    # Do not restart an older worker against a partially changed schema.
    systemctl stop "myportal@${new_instance}.service" >/dev/null 2>&1 || true
  elif [[ -n "$old_instance_release" && -d "$old_instance_release" ]]; then
    atomic_link "$old_instance_release" "$INSTANCE_ROOT/$new_instance"
    systemctl restart "myportal@${new_instance}.service" >/dev/null 2>&1 || true
  fi
  # A startup failure happens before nginx is changed. Do not replace a legacy
  # installation's working upstream with a blue slot that has never existed.
  [[ "$upstream_switched" == true ]] && write_upstream "$old_active" "$new_instance" || true
  [[ -n "$PREVIOUS_RELEASE" && -d "$PREVIOUS_RELEASE" ]] && atomic_link "$PREVIOUS_RELEASE" "$CURRENT_LINK"
  write_upgrade_status failed "Cutover failed; previous release and upstream restored."
}

run_rolling_restart() {
  local revision="$1" release="$2" active inactive old_inactive upstream_switched=false start=$SECONDS
  active=$(read_active); [[ "$active" == blue ]] && inactive=green || inactive=blue
  old_inactive=$(readlink -f "$INSTANCE_ROOT/$inactive" 2>/dev/null || true)
  # Bind the slot names now. The trap body runs in the scope of whichever
  # function failed, and helpers such as write_upstream_file declare their own
  # "active"/"inactive" locals that would otherwise swap the rollback target.
  # shellcheck disable=SC2064 # expanding the slot names now is the point
  trap "rollback $(printf '%q ' "$active" "$inactive" "$old_inactive")\"\$upstream_switched\"" ERR

  # Only the non-serving slot changes during preparation and validation.
  atomic_link "$release" "$INSTANCE_ROOT/$inactive"
  restart_instance_on_release "$inactive" "$release"
  wait_for_version "$(instance_port "$inactive")" "$revision"
  smoke_test "$(instance_port "$inactive")" "$revision"

  # Install and start the public listener only after its first backend has
  # passed readiness and smoke checks. This also promotes legacy deployments
  # whose workers existed but whose blue/green nginx site was never enabled.
  install_blue_green_nginx_config "$release" "$inactive" "$active"

  # nginx accepts no new work on the old slot after this validated reload.
  write_upstream "$inactive" "$active"
  upstream_switched=true
  sleep "$DRAIN_SECONDS"
  atomic_link "$release" "$CURRENT_LINK"
  UPGRADE_READY_WAIT_SECONDS=$((SECONDS-start))
  trap - ERR
}

write_migration_maintenance_state() {
  local phase="$1" enabled="$2" message="$3" staged
  ensure_updater_state_dir || return 1
  staged="${UPDATER_STATE_DIR}/migration-maintenance.$$"
  python3 - "$phase" "$enabled" "$message" "$TARGET_REVISION" "$UPGRADE_STARTED_AT" >"$staged" <<'PY' || return 1
import datetime, json, sys
phase, enabled, message, revision, started = sys.argv[1:]
now = datetime.datetime.now(datetime.timezone.utc).isoformat()
print(json.dumps({
    "schema_version": 1, "upgrade_id": "migration-" + revision,
    "target_revision": revision, "phase": phase, "mode": "rolling",
    "maintenance": enabled == "true", "message": message,
    "started_at": started, "updated_at": now,
    "finished_at": now if phase in {"failed", "succeeded"} else None,
    "outcome": phase if phase in {"failed", "succeeded"} else None,
}))
PY
  publish_state_file "$staged" "${SHARED_ROOT}/state/upgrade-state.json" || return 1
  rm -f -- "$staged"
}

enter_migration_maintenance() {
  local unit
  ensure_updater_state_dir || return 1
  # Persist across retries, including a successful schema phase followed by
  # a failed cutover (when no maintenance-only migrations remain pending).
  touch "${UPDATER_STATE_DIR}/migration-maintenance.active" || return 1
  MIGRATION_MAINTENANCE_ACTIVE=true
  write_migration_maintenance_state draining true "Pausing application workers for required database maintenance." || return 1
  # Stop both slots and the legacy service: HTTP gating alone does not stop
  # schedulers, WebSockets, or in-flight agent collection from writing.
  for unit in myportal@blue.service myportal@green.service myportal.service; do
    if systemctl is-active --quiet "$unit"; then
      systemctl stop "$unit" || return 1
    fi
  done
  write_migration_maintenance_state migrating true "Applying required database maintenance; event collection is paused."
}

leave_migration_maintenance() {
  [[ "$MIGRATION_MAINTENANCE_ACTIVE" == true ]] || return 0
  write_migration_maintenance_state succeeded false "Database maintenance completed; the new release is serving."
  rm -f -- "${UPDATER_STATE_DIR}/migration-maintenance.active"
  MIGRATION_MAINTENANCE_ACTIVE=false
}

run_migration_phase() {
  local release="$1" serving="$2" target="$3" required args=()
  if ! required=$(run_release_manage "$release" migration-maintenance-required); then
    write_upgrade_status failed "Could not inspect pending migrations; no schema changes were applied."
    return 1
  fi
  case "$required" in
    true|false) ;;
    *) echo "Invalid migration maintenance preflight result: ${required}" >&2; return 1 ;;
  esac
  if [[ "$required" == true || "${UPG01_MAINTENANCE_MODE:-false}" == true \
    || -f "${UPDATER_STATE_DIR}/migration-maintenance.active" ]]; then
    enter_migration_maintenance || return 1
    args+=(--maintenance)
  fi
  write_upgrade_status migrating "Applying and validating schema changes before cutover."
  if ! run_release_manage "$release" migrate \
    --serving-release "${serving:-none}" --target-release "$target" "${args[@]}"; then
    write_upgrade_status failed "Database migration failed; release was not activated. Review the migration error above; if it is a connection error, verify DB_HOST, DB_PORT, DB_USER, DB_PASSWORD, and DB_NAME in ${ENV_FILE}."
    echo "Database migration failed; release was not activated. Review the migration error above; if it is a connection error, verify DB_HOST, DB_PORT, DB_USER, DB_PASSWORD, and DB_NAME in ${ENV_FILE}." >&2
    return 1
  fi
}

is_additive_migration_only_release() {
  local old_revision="$1" target_revision="$2" status path extra metadata
  [[ -n "$old_revision" ]] || return 1
  git cat-file -e "${old_revision}^{commit}" 2>/dev/null || return 1
  git cat-file -e "${target_revision}^{commit}" 2>/dev/null || return 1
  git diff --quiet "$old_revision" "$target_revision" && return 1

  while IFS=$'\t' read -r status path extra; do
    # Deletions, renames, copies, and type changes are never additive. Checking
    # the status also prevents git-show attempts for paths absent from target.
    [[ "$status" == A || "$status" == M ]] || return 1
    [[ -z "$extra" ]] || return 1
    [[ "$path" == migrations/*.sql || "$path" == changes/*.json ]] || return 1
    if [[ "$path" == migrations/*.sql ]]; then
      metadata=$(git show "${target_revision}:${path}" 2>/dev/null) || return 1
      grep -Eiq '^--[[:space:]]*phase:[[:space:]]*expand[[:space:]]*$' <<<"$metadata" || return 1
      grep -Eiq '^--[[:space:]]*compatible-from:[[:space:]]*\*[[:space:]]*$' <<<"$metadata" || return 1
      grep -Eiq '^--[[:space:]]*compatible-to:[[:space:]]*\*[[:space:]]*$' <<<"$metadata" || return 1
    fi
  done < <(git diff --name-status "$old_revision" "$target_revision")
  return 0
}

require_host_prerequisites() {
  local tool missing=()
  for tool in git curl nginx systemctl flock runuser python3; do
    command -v "$tool" >/dev/null 2>&1 || missing+=("$tool")
  done
  if ((${#missing[@]})); then
    echo "Missing required commands: ${missing[*]}. Run scripts/install_production.sh to prepare this host." >&2
    return 1
  fi
  if ! id -u "$SERVICE_USER" >/dev/null 2>&1; then
    echo "Service account '${SERVICE_USER}' does not exist. Run scripts/install_production.sh to prepare this host." >&2
    return 1
  fi
  if [[ ! -f "$ENV_FILE" ]]; then
    echo "Environment file ${ENV_FILE} does not exist. Run scripts/install_production.sh to create it." >&2
    return 1
  fi
}

record_control_checkout() {
  # Installations made before MYPORTAL_CONTROL_CHECKOUT existed lack it (or
  # carry a stale path), which stops the portal's System updates page from
  # finding the checkout. Record this checkout; the file is rewritten in place
  # so its root:myportal ownership and 0640 mode are kept.
  [[ -f "$ENV_FILE" ]] || return 0
  CONTROL_ENV_FILE="$ENV_FILE" CONTROL_CHECKOUT="$PROJECT_ROOT" python3 - <<'PY'
import os
from pathlib import Path

path = Path(os.environ["CONTROL_ENV_FILE"])
checkout = os.environ["CONTROL_CHECKOUT"]
key = "MYPORTAL_CONTROL_CHECKOUT"
lines = path.read_text(encoding="utf-8").splitlines()
for index, line in enumerate(lines):
    if line.strip().startswith("#") or "=" not in line or line.split("=", 1)[0].strip() != key:
        continue
    current = line.split("=", 1)[1].strip().strip("'\"")
    if current and (Path(current) / ".git").exists():
        raise SystemExit(0)
    lines[index] = f"{key}={checkout}"
    break
else:
    lines.append(f"{key}={checkout}")
with path.open("r+", encoding="utf-8") as handle:
    handle.write("\n".join(lines) + "\n")
    handle.truncate()
print(f"Recorded {key}={checkout} in {path}.")
PY
}

repair_control_checkout_permissions() {
  local owner="$1" repo_root="${PROJECT_ROOT}"
  local git_dir="${repo_root}/.git"
  [[ -d "$git_dir" ]] || return 0

  # A checkout is frequently owned by an administrative user, but the Git object
  # database is created by root while the release workflow runs under root too.
  # If the checkout owner cannot traverse or read .git/objects, fast-forwarding
  # the control checkout fails with loose-object permission errors before Git can
  # report the real history status.
  owner=$(stat -c %U "$repo_root")
  [[ "$owner" != root && "$owner" != UNKNOWN ]] || return 0

  # Keep the checkout's group: "$owner:$owner" fails outright, changing
  # nothing, when the owner's primary group has another name.
  chown -R "$owner:$(stat -c %G "$repo_root")" "$repo_root" 2>/dev/null || true
  find "$git_dir" -type d -exec chmod u+rwx,go+rx {} + 2>/dev/null || true
  find "$git_dir" -type f -exec chmod u+rw,go+r {} + 2>/dev/null || true
  find "$repo_root" -type d -exec chmod u+rwx,go+rx {} + 2>/dev/null || true
  find "$repo_root" -type f -exec chmod u+rw,go+r {} + 2>/dev/null || true
}

update_control_checkout() {
  # Only the release is built from origin/main; this script, the provisioning
  # helpers it runs and the cron updater all run from the control checkout.
  # Fast-forward the checkout so a release's new upgrade steps (such as
  # setting up Gitea) run without updating the checkout by hand. Returns 0
  # only when the checkout moved. A checkout on another branch, with local
  # commits or with local changes is left as it is.
  local target="$1" owner branch
  [[ "$(git rev-parse HEAD)" != "$target" ]] || return 1
  branch=$(git symbolic-ref --quiet --short HEAD || true)
  if [[ "$branch" != main ]]; then
    echo "Warning: the control checkout at ${PROJECT_ROOT} is not on main; its upgrade scripts were not updated." >&2
    return 1
  fi
  if ! git merge-base --is-ancestor HEAD "$target"; then
    echo "Warning: the control checkout at ${PROJECT_ROOT} has commits that are not on origin/main; its upgrade scripts were not updated." >&2
    return 1
  fi
  if ! git diff --quiet HEAD --; then
    echo "Warning: the control checkout at ${PROJECT_ROOT} has local changes; its upgrade scripts were not updated. Commit or discard them so later upgrades can update it." >&2
    return 1
  fi
  # Keep the checkout's files owned by whoever cloned it, and repair the Git
  # object database if it was created by another account or left unreadable.
  owner=$(stat -c %U "$PROJECT_ROOT")
  if command -v repair_control_checkout_permissions >/dev/null 2>&1; then
    repair_control_checkout_permissions "$owner"
  fi
  if [[ "$owner" == root || "$owner" == UNKNOWN ]]; then
    git merge --ff-only --quiet "$target"
  elif [[ "$(id -u)" -eq 0 ]] && command -v runuser >/dev/null 2>&1; then
    runuser -u "$owner" -- git merge --ff-only --quiet "$target"
  else
    git merge --ff-only --quiet "$target"
  fi || {
    echo "Warning: could not update the control checkout at ${PROJECT_ROOT}; update it by hand." >&2
    return 1
  }
  echo "Updated the control checkout at ${PROJECT_ROOT} to ${target}." >&2
}

run_target_upgrade_coordinator() {
  # Serving code and deployment logic must come from the same fetched commit,
  # even when local edits/branches prevent fast-forwarding the control tree.
  local revision="$1" staged
  [[ "$revision" =~ ^[0-9a-f]{40}$ ]] || return 1
  staged=$(mktemp -d "${UPDATER_STATE_DIR}/coordinator-${revision}.XXXXXX") || return 1
  if ! git archive "$revision" scripts app/services/deployment_plan.py | tar -x -C "$staged"; then
    rm -rf -- "$staged"
    return 1
  fi
  echo "Executing fetched upgrade coordinator ${revision}; control checkout: ${PROJECT_ROOT}." >&2
  # Release the old coordinator's lock before replacing it. The new process
  # reacquires it and fetches again, repeating the handoff if origin advanced.
  exec 9>&-
  MYPORTAL_CONTROL_ROOT="$PROJECT_ROOT" MYPORTAL_ENV_FILE="$ENV_FILE" \
    MYPORTAL_UPGRADE_REEXEC="$revision" exec bash "$staged/scripts/upgrade.sh" "${UPGRADE_ARGS[@]}"
}

provision_gitea_for_revision() {
  # The control checkout may be pinned or locally edited. Use the same
  # fetched revision as the application, without modifying those local files.
  local revision="$1" helper status=0
  helper=$(mktemp "${UPDATER_STATE_DIR}/provision-gitea.XXXXXX") || return 1
  if ! git show "${revision}:scripts/provision_gitea.sh" >"$helper"; then
    rm -f "$helper"
    return 1
  fi
  bash "$helper" "$ENV_FILE" || status=$?
  rm -f "$helper"
  return "$status"
}

provision_sms_gate_for_revision() {
  # The control checkout may be pinned or locally edited. Use the same
  # fetched revision as the application, without modifying those local files.
  local revision="$1" helper status=0
  helper=$(mktemp "${UPDATER_STATE_DIR}/provision-sms-gate.XXXXXX") || return 1
  if ! git show "${revision}:scripts/provision_sms_gate.sh" >"$helper"; then
    rm -f "$helper"
    return 1
  fi
  bash "$helper" "$ENV_FILE" || status=$?
  rm -f "$helper"
  return "$status"
}

configure_mariadb_for_revision() {
  # Apply the target release's tuning even if the control checkout is pinned.
  local revision="$1" helper status=0
  helper=$(mktemp "${UPDATER_STATE_DIR}/configure-mariadb.XXXXXX") || return 1
  if ! git show "${revision}:scripts/configure_mariadb.py" >"$helper"; then
    rm -f "$helper"
    return 1
  fi
  python3 "$helper" "$ENV_FILE" || status=$?
  rm -f "$helper"
  return "$status"
}

verify_release_sources() {
  # Refuse a release whose Python does not even parse (for example a stray
  # "continue" outside a loop) before migrations run or any slot restarts.
  # Compiles in memory only: the release directory is read-only.
  local release="$1" interpreter="${1}/.venv/bin/python"
  [[ -x "$interpreter" ]] || interpreter=python3
  if ! "$interpreter" - "$release" <<'PY'
import sys
from pathlib import Path

release = Path(sys.argv[1])
errors = []
for top in ("app", "migrations", "scripts", "manage.py"):
    root = release / top
    paths = [root] if root.is_file() else sorted(root.rglob("*.py")) if root.is_dir() else []
    for path in paths:
        try:
            compile(path.read_bytes(), str(path.relative_to(release)), "exec", dont_inherit=True)
        except SyntaxError as exc:
            errors.append(f"{exc.filename}:{exc.lineno}: {exc.msg}")
if errors:
    print("Python syntax errors in this release:", *errors, sep="\n  ", file=sys.stderr)
    sys.exit(1)
PY
  then
    echo "Release ${release##*/} does not compile; the serving release was left unchanged." >&2
    return 1
  fi
}

install_upgrade_command() {
  # Give administrators a stable command, because the control checkout can
  # live anywhere (/opt/myportal/control is only the documented default).
  # Refreshed on every run so it follows the checkout if it moves.
  local command_path="${MYPORTAL_UPGRADE_COMMAND:-/usr/local/sbin/myportal-upgrade}" staging
  install -d -m 0755 "$(dirname "$command_path")" 2>/dev/null || return 0
  staging=$(mktemp "${command_path}.XXXXXX") || return 0
  {
    printf '#!/usr/bin/env bash\n'
    printf '# Installed by scripts/upgrade.sh: deploy the latest origin/main from the\n'
    printf '# MyPortal control checkout at %s.\n' "$PROJECT_ROOT"
    printf 'export MYPORTAL_CONTROL_ROOT=%q\n' "$PROJECT_ROOT"
    printf 'export MYPORTAL_ENV_FILE=%q\n' "$ENV_FILE"
    printf 'exec %q "$@"\n' "${SCRIPT_DIR}/upgrade.sh"
  } >"$staging"
  chmod 0755 "$staging"
  mv -f "$staging" "$command_path"
}

install_backup_command() {
  # Install a stable myportal-backup command so the systemd timer and
  # administrators do not need to know the control checkout path.
  local command_path="${MYPORTAL_BACKUP_COMMAND:-/usr/local/sbin/myportal-backup}" staging
  install -d -m 0755 "$(dirname "$command_path")" 2>/dev/null || return 0
  staging=$(mktemp "${command_path}.XXXXXX") || return 0
  {
    printf '#!/usr/bin/env bash\n'
    printf '# Installed by scripts/upgrade.sh: run the MyPortal backup script from\n'
    printf '# the current release.\n'
    printf 'release="$(readlink -f %q 2>/dev/null || true)"\n' "$CURRENT_LINK"
    printf '[[ -n "$release" && -x "$release/scripts/backup.sh" ]] || {\n'
    printf '  echo "Error: cannot resolve the current MyPortal release for backup." >&2\n'
    printf '  exit 1\n'
    printf '}\n'
    printf 'exec "$release/scripts/backup.sh" "$@"\n'
  } >"$staging"
  chmod 0755 "$staging"
  mv -f "$staging" "$command_path"
}

install_backup_timer() {
  # Install (or refresh) the myportal-backup.service/.timer units from the
  # release's deploy/systemd/ directory and enable the timer. Safe to call
  # on every upgrade: it is idempotent.
  local release_dir="$1"
  local unit_dir="/etc/systemd/system"
  local service_src="${release_dir}/deploy/systemd/myportal-backup.service"
  local timer_src="${release_dir}/deploy/systemd/myportal-backup.timer"
  if [[ ! -f "$service_src" || ! -f "$timer_src" ]]; then
    echo "Warning: backup systemd units not found in release; skipping timer install." >&2
    return 0
  fi
  install -m 0644 "$service_src" "${unit_dir}/myportal-backup.service"
  install -m 0644 "$timer_src" "${unit_dir}/myportal-backup.timer"
  systemctl daemon-reload
  systemctl enable myportal-backup.timer 2>/dev/null || true
  systemctl restart myportal-backup.timer 2>/dev/null || true
  echo "Backup timer installed and enabled (daily by default)." >&2
}

install_fail2ban_snapshot_timer() {
  # Install (or refresh) the root timer that writes the read-only Fail2ban
  # snapshot shown on /admin/fail2ban. Idempotent; safe on every upgrade.
  # Hosts without Fail2ban still get it so the page can say so.
  local release_dir="$1"
  local unit_dir="/etc/systemd/system"
  local service_src="${release_dir}/deploy/systemd/myportal-fail2ban-snapshot.service"
  local timer_src="${release_dir}/deploy/systemd/myportal-fail2ban-snapshot.timer"
  if [[ ! -f "$service_src" || ! -f "$timer_src" ]]; then
    echo "Warning: Fail2ban snapshot units not found in release; skipping timer install." >&2
    return 0
  fi
  install -m 0644 "$service_src" "${unit_dir}/myportal-fail2ban-snapshot.service"
  install -m 0644 "$timer_src" "${unit_dir}/myportal-fail2ban-snapshot.timer"
  systemctl daemon-reload
  systemctl enable myportal-fail2ban-snapshot.timer 2>/dev/null || true
  systemctl restart myportal-fail2ban-snapshot.timer 2>/dev/null || true
  echo "Fail2ban status snapshot timer installed and enabled (every minute)." >&2
}

run_pre_upgrade_backup() {
  # Take a pre-upgrade database backup before migrations run. Aborts the
  # upgrade on failure unless SKIP_PRE_UPGRADE_BACKUP=true. Releases with no
  # pending migrations (UI or code-only changes) leave the database untouched,
  # so the backup is skipped; if the check itself fails the backup still runs.
  local release="${1:-}" pending=""
  if [[ "${SKIP_PRE_UPGRADE_BACKUP:-false}" == "true" ]]; then
    return 0
  fi
  if [[ -n "$release" ]]; then
    pending=$(run_release_manage "$release" migrations-pending 2>/dev/null | tail -n 1) || pending=""
  fi
  if [[ "$pending" == false ]]; then
    echo "No database migrations pending for revision ${TARGET_REVISION:0:12}; skipping pre-upgrade backup." >&2
    record_step pre_upgrade_backup skipped "no_pending_migrations" 0
    return 0
  fi
  local backup_script="${SCRIPT_DIR}/backup.sh"
  if [[ ! -f "$backup_script" ]]; then
    echo "Warning: backup script not found at ${backup_script}; skipping pre-upgrade backup." >&2
    return 0
  fi
  echo "Taking pre-upgrade backup before revision ${TARGET_REVISION:0:12}…" >&2
  if ! MYPORTAL_ENV_FILE="$ENV_FILE" \
       BACKUP_DIR="${BACKUP_DIR:-${SHARED_ROOT}/backups}" \
       MYPORTAL_BACKUPS_TO_KEEP="${MYPORTAL_BACKUPS_TO_KEEP:-10}" \
       MYPORTAL_SHARED_ROOT="$SHARED_ROOT" \
       bash "$backup_script" --db-only --label "before-${TARGET_REVISION:0:12}"; then
    echo "Error: Pre-upgrade backup failed. The upgrade has been aborted." >&2
    echo "Set SKIP_PRE_UPGRADE_BACKUP=true in ${ENV_FILE} to skip this check." >&2
    write_upgrade_status failed "Pre-upgrade backup failed; release was not activated."
    return 1
  fi
}

migrate_update_cron_log() {
  # Older installers appended this root job's output to a file inside
  # /var/log/myportal, which the service account owns and could replace with
  # a symlink. Point existing cron entries at a root-owned log instead.
  local legacy="/var/log/myportal/process_update_flag.log" staging
  [[ -f "$UPDATE_CRON_FILE" && ! -L "$UPDATE_CRON_FILE" ]] || return 0
  grep -qF "$legacy" "$UPDATE_CRON_FILE" || return 0
  staging="${UPDATE_CRON_FILE}.new.$$"
  sed "s|${legacy}|/var/log/myportal-updater.log|g" "$UPDATE_CRON_FILE" >"$staging"
  chmod 0644 "$staging"
  mv -f "$staging" "$UPDATE_CRON_FILE"
  echo "Moved the update cron log to /var/log/myportal-updater.log." >&2
}

retire_legacy_service() {
  # Installations made by the original installer ran a single-checkout
  # myportal.service on port 8000. Once a blue/green slot is serving, that
  # unit would run every scheduled job a second time against the same
  # database, so stop and remove it.
  local unit="/etc/systemd/system/myportal.service"
  [[ -f "$unit" ]] || return 0
  systemctl disable --now myportal.service >/dev/null 2>&1 || true
  rm -f "$unit"
  systemctl daemon-reload
  echo "Retired the legacy single-checkout myportal.service unit." >&2
}

require_host_prerequisites
cd "$PROJECT_ROOT"
# Create missing deployment parents explicitly: under umask 027, mkdir -p
# would make /opt/myportal untraversable for the unprivileged service account.
for deployment_dir in "$RELEASE_ROOT" "$SHARED_ROOT" "$INSTANCE_ROOT" "$(dirname "$CURRENT_LINK")"; do
  deployment_parent=$(dirname "$deployment_dir")
  [[ -d "$deployment_parent" ]] || install -d -m 0755 "$deployment_parent"
done
if [[ ! "$FEATURE_PACK_RELOAD_TIMEOUT" =~ ^[1-9][0-9]*$ ]]; then
  echo "MYPORTAL_FEATURE_PACK_RELOAD_TIMEOUT must be a positive integer." >&2
  exit 2
fi
mkdir -p "$SHARED_ROOT/state"
ensure_updater_state_dir
# The lock lives in the root-only directory: opening it in shared/state would
# truncate whatever file a planted symlink pointed at.
exec 9>"$UPDATER_STATE_DIR/upgrade.lock"
flock 9
migrate_update_cron_log || echo "Warning: could not move the update cron log out of /var/log/myportal." >&2
install_upgrade_command || echo "Warning: could not install the myportal-upgrade command." >&2
install_backup_command || echo "Warning: could not install the myportal-backup command." >&2
record_control_checkout || echo "Warning: could not record MYPORTAL_CONTROL_CHECKOUT in ${ENV_FILE}." >&2
validate_origin_remote "$(git config --get remote.origin.url)"
validate_required_configuration
git fetch --quiet origin main
TARGET_REVISION=$(git rev-parse 'origin/main^{commit}')
if [[ "${MYPORTAL_UPGRADE_REEXEC:-}" != "$TARGET_REVISION" ]]; then
  update_control_checkout "$TARGET_REVISION" || true
  run_target_upgrade_coordinator "$TARGET_REVISION"
  # exec must succeed: never continue with stale deployment logic.
  exit 1
fi
# Releases run on MYPORTAL_PYTHON_VERSION, not whatever python3 the host has.
# Hosts installed on an older Python are moved over here; the interpreter
# version is part of the dependency layer key, so the next release gets a
# fresh virtual environment. Without it the running release stays in place.
RUNTIME_PYTHON=$(ensure_runtime_python "${SHARED_ROOT}/python") || {
  echo "Upgrade stopped: Python ${MYPORTAL_PYTHON_VERSION} is required to build the release." >&2
  exit 1
}
echo "Release runtime: ${RUNTIME_PYTHON} ($("$RUNTIME_PYTHON" -V 2>&1))." >&2
configure_mariadb_for_revision "$TARGET_REVISION" \
  || echo "Warning: optional MariaDB buffer pool tuning failed; continuing upgrade with existing settings. Review the MariaDB diagnostic above." >&2
redis_env_before=$(sha256sum "$ENV_FILE")
bash "${SCRIPT_DIR}/provision_redis.sh" "$ENV_FILE"
# Gitea for the RMM script library is optional: a failure is reported and
# retried by the next upgrade, never blocks this one.
provision_gitea_for_revision "$TARGET_REVISION" \
  || echo "Warning: Gitea for RMM scripts was not set up or upgraded; the next upgrade retries." >&2
# The self-hosted SMS Gate server is optional in the same way.
provision_sms_gate_for_revision "$TARGET_REVISION" \
  || echo "Warning: SMS Gate was not set up or upgraded; the next upgrade retries." >&2
redis_env_after=$(sha256sum "$ENV_FILE")
UPGRADE_STARTED_AT=$(date --iso-8601=seconds)
PREVIOUS_RELEASE=$(readlink -f "$CURRENT_LINK" 2>/dev/null || true)
RELEASE_DIR="${RELEASE_ROOT}/${TARGET_REVISION}"
PLAN_BASE=$(resolve_plan_base "$PREVIOUS_RELEASE")
generate_deployment_plan "$PLAN_BASE" "$TARGET_REVISION"
if [[ "$redis_env_before" != "$redis_env_after" ]]; then
  # Applying connection defaults also requires refreshing the workers, even
  # when this revision would otherwise only publish static files or be a no-op.
  force_staged_cutover redis_connection_defaults
elif [[ "$DEPLOYMENT_ACTION" == feature-pack-reload && "$(serving_worker_count)" != 1 ]]; then
  # Only the worker that picks up the reload request loads the new code, so
  # the others would keep serving the old pages. Replace every worker instead.
  force_staged_cutover feature_pack_reload_needs_single_worker
fi

# The plan and every subsequent decision are recorded before preparation or
# live-release changes begin.
write_upgrade_status preparing "Deployment plan ${DEPLOYMENT_ACTION} for ${TARGET_REVISION}." "$DEPLOYMENT_REASON"

# Artifact validation is preparation, not cutover. A staged bundle must be
# complete and valid before any release, instance, or active link moves. The
# normal GitHub Release delivery path does not stage a server-side bundle.
if [[ "$(plan_field validate_tray_artifacts)" == True ]]; then
  if ! prepare_tray_artifacts "$TARGET_REVISION"; then
    record_step tray_artifacts failed "missing_stale_or_invalid_${TARGET_REVISION}" 0
    write_upgrade_status failed "Required tray artifacts failed validation; the active release was not touched." "$DEPLOYMENT_REASON"
    exit 1
  fi
else
  record_step tray_artifacts skipped "tray_inputs_unchanged" 0
fi
case "$DEPLOYMENT_ACTION" in
  migration-only|staged-cutover) ;;
  *) record_step dependency_layer skipped "no_python_release_required" 0 ;;
esac

case "$DEPLOYMENT_ACTION" in
  no-op)
    record_published_revision "$TARGET_REVISION"
    write_upgrade_status succeeded "No production changes were required for ${TARGET_REVISION}." "$DEPLOYMENT_REASON"
    cleanup_old_releases
    exit 0
    ;;
  static-publish)
    publish_paths_without_worker_reload "$TARGET_REVISION" static
    record_published_revision "$TARGET_REVISION"
    write_upgrade_status succeeded "Versioned static assets ${TARGET_REVISION} published without reloading workers." "$DEPLOYMENT_REASON"
    cleanup_old_releases
    exit 0
    ;;
  template-reload)
    publish_paths_without_worker_reload "$TARGET_REVISION" static
    publish_paths_without_worker_reload "$TARGET_REVISION" template
    record_published_revision "$TARGET_REVISION"
    write_upgrade_status succeeded "Templates published and caches invalidated without reloading workers." "$DEPLOYMENT_REASON"
    cleanup_old_releases
    exit 0
    ;;
  feature-pack-reload)
    # Candidate code is imported from the same immutable release used by a
    # normal cutover.  The active link and control checkout remain untouched.
    prepare_release "$TARGET_REVISION" "$RELEASE_DIR"
    if ! verify_release_sources "$RELEASE_DIR"; then
      write_upgrade_status failed "Release ${TARGET_REVISION} has Python syntax errors; it was not deployed." "$DEPLOYMENT_REASON"
      exit 1
    fi
    request_id="${TARGET_REVISION}-$$-$(date +%s)"
    reload_flag="${SHARED_ROOT}/state/feature_pack_reload.flag"
    reload_result="${SHARED_ROOT}/state/feature_pack_reload.${request_id}.result"
    rm -f "$reload_result"
    reload_staging="${UPDATER_STATE_DIR}/feature_pack_reload.flag.$$"
    python3 - "$DEPLOYMENT_PLAN_FILE" "$request_id" "$TARGET_REVISION" "$RELEASE_DIR" "$reload_staging" <<'PY'
import json, os, sys
plan_file, request_id, revision, release_path, output = sys.argv[1:]
with open(plan_file, encoding="utf-8") as handle:
    plan = handle.read()
payload = {
    "request_id": request_id,
    "revision": revision,
    "release_path": release_path,
    "packs": json.loads(plan)["feature_packs"],
}
with open(output, "w", encoding="utf-8") as handle:
    json.dump(payload, handle, sort_keys=True)
    handle.flush()
    os.fsync(handle.fileno())
PY
    publish_state_file "$reload_staging" "$reload_flag"
    rm -f -- "$reload_staging"
    write_upgrade_status reloading "Waiting for feature-pack activation acknowledgement for ${TARGET_REVISION}." "$DEPLOYMENT_REASON"
    reload_deadline=$((SECONDS + FEATURE_PACK_RELOAD_TIMEOUT))
    reload_acknowledged=false
    while ((SECONDS < reload_deadline)); do
      if [[ -f "$reload_result" ]] && python3 - "$reload_result" "$request_id" "$TARGET_REVISION" "$DEPLOYMENT_PLAN_FILE" <<'PY'
import json, os, stat, sys
# Written by the service account: never follow a symlink or block on a FIFO.
fd = os.open(sys.argv[1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
with os.fdopen(fd, encoding="utf-8") as handle:
    if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
        raise SystemExit(1)
    result = json.loads(handle.read(1 << 20))
expected = sorted(json.load(open(sys.argv[4], encoding="utf-8"))["feature_packs"])
ok = result.get("request_id") == sys.argv[2] and result.get("revision") == sys.argv[3]
ok = ok and result.get("status") == "succeeded"
ok = ok and sorted(result.get("loaded", {})) == expected
ok = ok and all(result["loaded"].get(pack) == sys.argv[3] for pack in expected)
raise SystemExit(0 if ok else 1)
PY
      then
        reload_acknowledged=true
        break
      fi
      sleep 1
    done
    rm -f "$reload_result"
    if [[ "$reload_acknowledged" == true ]]; then
      # Only now may deployment metadata advance.  Point the serving slot and
      # canonical release link at the acknowledged immutable candidate so a
      # later service restart cannot silently roll the packs back.
      active_instance=$(read_active)
      atomic_link "$RELEASE_DIR" "$INSTANCE_ROOT/$active_instance"
      atomic_link "$RELEASE_DIR" "$CURRENT_LINK"
      record_published_revision "$TARGET_REVISION"
      write_upgrade_status succeeded "Feature packs loaded and acknowledged at ${TARGET_REVISION}." "$DEPLOYMENT_REASON"
      cleanup_old_releases
      exit 0
    fi
    # Do not infer success from Git metadata.  A negative result or timeout
    # always continues into the verified immutable-release cutover below.
    rm -f "$reload_flag"
    DEPLOYMENT_ACTION="staged-cutover"
    DEPLOYMENT_REASON="feature_pack_reload_unacknowledged"
    record_step feature_pack_reload failed "acknowledgement_timeout_or_activation_failure" "$FEATURE_PACK_RELOAD_TIMEOUT"
    ;;
  tray-publish)
    if [[ "$TRAY_ARTIFACTS_AVAILABLE" == true ]]; then
      publish_tray_artifacts "$TARGET_REVISION"
      tray_message="Verified CI tray artifacts ${TARGET_REVISION} published without reloading workers."
    else
      tray_message="Tray source ${TARGET_REVISION} is delivered through GitHub Releases; no server-side CI bundle was staged."
    fi
    record_published_revision "$TARGET_REVISION"
    write_upgrade_status succeeded "$tray_message" "$DEPLOYMENT_REASON"
    cleanup_old_releases
    exit 0
    ;;
  migration-only|staged-cutover) ;;
  *) echo "Unknown deployment action: ${DEPLOYMENT_ACTION}" >&2; exit 1 ;;
esac

write_upgrade_status preparing "Preparing immutable release ${TARGET_REVISION}." "$DEPLOYMENT_REASON"
prepare_release "$TARGET_REVISION" "$RELEASE_DIR"
if ! verify_release_sources "$RELEASE_DIR"; then
  write_upgrade_status failed "Release ${TARGET_REVISION} has Python syntax errors; it was not deployed." "$DEPLOYMENT_REASON"
  exit 1
fi
# The inactive slot may still point at a release produced before persistent
# upload links were introduced. Repair both assigned releases before systemd
# can start or roll back either one; otherwise an old worker loops while trying
# to create private_uploads inside its read-only release directory.
repair_assigned_release_uploads
run_pre_upgrade_backup "$RELEASE_DIR" || exit 1
run_migration_phase "$RELEASE_DIR" "${PREVIOUS_RELEASE##*/}" "$TARGET_REVISION"
if [[ "$MIGRATION_MAINTENANCE_ACTIVE" != true && "$redis_env_before" == "$redis_env_after" ]] && is_additive_migration_only_release "${PREVIOUS_RELEASE##*/}" "$TARGET_REVISION"; then
  # Schema-only expands need no worker signal: the serving revision was
  # explicitly declared compatible and the database lock applied them once.
  atomic_link "$RELEASE_DIR" "$CURRENT_LINK"
  RESTART_MODE="migration-only"
  record_published_revision "$TARGET_REVISION"
  write_upgrade_status succeeded "Additive migration release ${TARGET_REVISION} applied; application workers were not reloaded." "$DEPLOYMENT_REASON"
  echo "Successfully applied migration-only release ${TARGET_REVISION}."
  cleanup_old_releases
  exit 0
fi
install_blue_green_service_unit "$RELEASE_DIR"
install_backup_timer "$RELEASE_DIR"
install_fail2ban_snapshot_timer "$RELEASE_DIR"
run_rolling_restart "$TARGET_REVISION" "$RELEASE_DIR"
clear_published_revision
retire_legacy_service
leave_migration_maintenance
write_upgrade_status succeeded "Release ${TARGET_REVISION} is serving; previous release retained."
echo "Successfully deployed ${TARGET_REVISION} from ${RELEASE_DIR}."
cleanup_old_releases
