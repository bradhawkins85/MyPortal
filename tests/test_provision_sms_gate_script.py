"""Tests for scripts/provision_sms_gate.sh (self-hosted SMS Gate, bare metal).

Host mutations are stubbed or not reached; these tests cover the decisions and
the files the script writes.
"""

from __future__ import annotations

import base64
import hashlib
import io
import os
import re
import shlex
import subprocess
import tarfile
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/provision_sms_gate.sh"
PHONE_CODE = re.compile(r"^[a-hjkmnp-z2-9]{5}(-[a-hjkmnp-z2-9]{5}){5}$")


def run(snippet: str, env_file: Path, *, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    program = f"source {shlex.quote(str(SCRIPT))}\nENV_FILE={shlex.quote(str(env_file))}\n{snippet}"
    return subprocess.run(
        ["bash", "-c", program], text=True, capture_output=True, env={**os.environ, **(env or {})}, check=False
    )


def env_file(tmp_path: Path, contents: str) -> Path:
    path = tmp_path / "myportal.env"
    path.write_text(contents, encoding="utf-8")
    path.chmod(0o640)
    return path


def values(path: Path) -> dict[str, str]:
    result = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            result[key] = value
    return result


@pytest.mark.parametrize(
    ("contents", "managed"),
    [
        ("", True),
        ("SMS_GATE_URL=\n", True),
        ("SMS_GATE_URL=http://127.0.0.1:3100/\n", True),
        ("SMS_GATE_PROVISION=false\n", False),
        ('export SMS_GATE_PROVISION="off"\n', False),
        ("SMS_GATE_URL=https://sms.example.com\n", False),
    ],
)
def test_only_a_local_or_unset_sms_gate_is_managed(tmp_path, contents, managed):
    result = run("managed_sms_gate", env_file(tmp_path, contents))
    assert (result.returncode == 0) is managed, result.stderr


def test_myportal_keys_are_generated_once(tmp_path):
    path = env_file(tmp_path, "")
    assert run("ensure_myportal_sms_keys", path).returncode == 0
    found = values(path)
    assert found["SMS_ENCRYPTION_KEYS"].startswith("k1:")
    assert len(base64.b64decode(found["SMS_ENCRYPTION_KEYS"][3:])) == 32
    assert found["SMS_ENCRYPTION_ACTIVE_KEY_ID"] == "k1"
    assert len(base64.b64decode(found["SMS_FINGERPRINT_KEY"])) == 32
    assert found["SMS_GATE_WEBHOOK_SIGNING_KEY"]
    before = path.read_bytes()
    assert run("ensure_myportal_sms_keys", path).returncode == 0
    assert path.read_bytes() == before
    assert path.stat().st_mode & 0o777 == 0o640


def test_existing_keys_are_never_overwritten(tmp_path):
    contents = 'SMS_ENCRYPTION_KEYS="old:AAAA"\nSMS_ENCRYPTION_ACTIVE_KEY_ID=\n'
    path = env_file(tmp_path, contents)
    result = run("ensure_myportal_sms_keys", path)
    assert result.returncode == 0, result.stderr
    lines = path.read_text(encoding="utf-8").splitlines()
    assert lines[:2] == ['SMS_ENCRYPTION_KEYS="old:AAAA"', "SMS_ENCRYPTION_ACTIVE_KEY_ID="]
    assert "SMS_ENCRYPTION_ACTIVE_KEY_ID" in result.stderr


def test_keys_are_generated_even_when_provisioning_is_off(tmp_path):
    path = env_file(tmp_path, "SMS_GATE_PROVISION=false\n")
    result = subprocess.run(["bash", str(SCRIPT), str(path)], text=True, capture_output=True, check=False)
    assert result.returncode == 0, result.stderr
    assert "SMS Gate provisioning skipped" in result.stderr
    found = values(path)
    assert found["SMS_FINGERPRINT_KEY"]
    assert "SMS_GATE_URL" not in found


def test_phone_code_format(tmp_path):
    result = run("for i in $(seq 10); do phone_code; done", env_file(tmp_path, ""))
    codes = result.stdout.split()
    assert len(codes) == 10 and len(set(codes)) == 10
    assert all(PHONE_CODE.match(code) for code in codes)


def test_public_url_follows_the_portal_address(tmp_path):
    cases = [
        ("https://portal.example.com/app", "https://portal.example.com/sms-gate"),
        ('"https://p.example.com:8443/"', "https://p.example.com:8443/sms-gate"),
        ("", ""),
        ("https://localhost:8000", ""),
        ("https://LOCALHOST", ""),
        ("http://127.0.0.1:8000/", ""),
        ("https://[::1]:8443", ""),
        ("https://portal.localhost", ""),
        ("https://localhost.example.com", "https://localhost.example.com/sms-gate"),
    ]
    for portal, expected in cases:
        result = run("hostname() { echo myhost; }\npublic_url", env_file(tmp_path, f"PORTAL_URL={portal}\n"))
        assert result.stdout == expected, (portal, result.stderr)


def test_phone_server_address_reads_the_stored_public_url(tmp_path):
    path = env_file(tmp_path, "PORTAL_URL=https://new.example.com\nSMS_GATE_PUBLIC_URL=https://sms.example.com/gw/\n")
    assert run("phone_server_address", path).stdout == "https://sms.example.com/gw/api/mobile/v1"
    assert run("phone_server_address", env_file(tmp_path, "PORTAL_URL=https://new.example.com\n")).stdout == ""


def _public_url(tmp_path: Path, contents: str) -> tuple[subprocess.CompletedProcess[str], Path]:
    path = env_file(tmp_path, contents)
    state = tmp_path / "public-url"
    result = run("ensure_public_url", path, env={"MYPORTAL_SMS_GATE_PUBLIC_URL_STATE": str(state)})
    return result, path


@pytest.mark.parametrize("portal", ["", "https://localhost:8000", "http://127.0.0.1", "https://[::1]"])
def test_placeholder_portal_url_stores_no_public_url(tmp_path, portal):
    result, path = _public_url(tmp_path, f"PORTAL_URL={portal}\n")
    assert result.returncode == 0, result.stderr
    assert "SMS_GATE_PUBLIC_URL" not in values(path)
    assert "PORTAL_URL is empty or names this machine" in result.stderr


def test_public_url_moves_with_portal_url_but_keeps_an_operator_value(tmp_path):
    result, path = _public_url(tmp_path, "PORTAL_URL=https://old.example.com\n")
    assert result.returncode == 0, result.stderr
    assert values(path)["SMS_GATE_PUBLIC_URL"] == "https://old.example.com/sms-gate"
    text = path.read_text().replace("https://old.example.com\n", "https://new.example.com\n")
    result, path = _public_url(tmp_path, text)
    assert values(path)["SMS_GATE_PUBLIC_URL"] == "https://new.example.com/sms-gate"
    operator = "PORTAL_URL=https://newer.example.com\nSMS_GATE_PUBLIC_URL=https://sms.example.com/sms-gate\n"
    result, path = _public_url(tmp_path, operator)
    assert values(path)["SMS_GATE_PUBLIC_URL"] == "https://sms.example.com/sms-gate"


def test_localhost_public_url_is_replaced_once_portal_url_is_real(tmp_path):
    contents = "PORTAL_URL=https://portal.example.com\nSMS_GATE_PUBLIC_URL=https://localhost:8000/sms-gate\n"
    result, path = _public_url(tmp_path, contents)
    assert result.returncode == 0, result.stderr
    assert values(path)["SMS_GATE_PUBLIC_URL"] == "https://portal.example.com/sms-gate"


def test_http_portal_url_is_warned_about(tmp_path):
    assert "https" in run("warn_unless_https", env_file(tmp_path, "PORTAL_URL=http://portal\n")).stderr
    assert run("warn_unless_https", env_file(tmp_path, "PORTAL_URL=https://portal\n")).stderr == ""


@pytest.mark.parametrize(
    ("contents", "mode"),
    [
        ("SMS_GATE_DATABASE_HOST=db2\n", "supplied"),
        ("", "sqlite"),
        ("DB_HOST=localhost\nDB_USER=u\nDB_NAME=n\n", "local"),
        ("DB_HOST=10.0.0.5\nDB_USER=u\nDB_NAME=n\n", "remote"),
    ],
)
def test_database_mode(tmp_path, contents, mode):
    assert run("database_mode", env_file(tmp_path, contents)).stdout == mode


def test_sqlite_host_skips_with_a_message(tmp_path):
    path = env_file(tmp_path, "")
    result = subprocess.run(["bash", str(SCRIPT), str(path)], text=True, capture_output=True, check=False)
    assert result.returncode == 0
    assert "needs MySQL or MariaDB" in result.stderr


@pytest.mark.parametrize(
    ("redis", "expected"),
    [
        ("redis://127.0.0.1:6379/0", "redis://127.0.0.1:6379/3"),
        ("redis://:pw@localhost:6380", "redis://:pw@localhost:6380/3"),
        ("redis://cache.example:6379/0", "memory://"),
        ("", "memory://"),
    ],
)
def test_cache_url(tmp_path, redis, expected):
    assert run("cache_url", env_file(tmp_path, f"REDIS_URL={redis}\n")).stdout.strip() == expected


def test_gateway_settings_fill_only_missing_values(tmp_path):
    path = env_file(tmp_path, "PORTAL_URL=https://portal.example.com\nSMS_GATE_E2E_PASSPHRASE=keep\n")
    secrets = tmp_path / "sms-gate" / "secrets.env"
    snippet = f"SMS_GATE_SECRETS={shlex.quote(str(secrets))}\nensure_gateway_settings\n"
    env = {"MYPORTAL_SMS_GATE_CONFIG_DIR": str(tmp_path / "sms-gate")}
    result = run(snippet, path, env=env)
    assert result.returncode == 0, result.stderr
    found = values(path)
    assert found["SMS_GATE_URL"] == "http://127.0.0.1:3100"
    assert found["SMS_GATE_PUBLIC_URL"] == "https://portal.example.com/sms-gate"
    assert found["SMS_GATE_E2E_PASSPHRASE"] == "keep"
    assert "SMS_GATE_PRIVATE_TOKEN" not in found
    assert secrets.stat().st_mode & 0o777 == 0o600
    stored = values(secrets)
    assert PHONE_CODE.match(stored["SMS_GATE_PRIVATE_TOKEN"])
    assert stored["SMS_GATE_JWT_SECRET"] and stored["SMS_GATE_DB_PASSWORD"]
    env_before, secrets_before = path.read_bytes(), secrets.read_bytes()
    second = run(snippet, path, env=env)
    assert path.read_bytes() == env_before and secrets.read_bytes() == secrets_before
    for output in (result.stdout + result.stderr, second.stdout + second.stderr):
        assert not any(value in output for value in stored.values())


def test_operator_private_token_is_used(tmp_path):
    path = env_file(tmp_path, "SMS_GATE_PRIVATE_TOKEN=mine\n")
    secrets = tmp_path / "secrets.env"
    snippet = f"SMS_GATE_SECRETS={shlex.quote(str(secrets))}\nensure_gateway_settings\nprivate_token\n"
    result = run(snippet, path, env={"MYPORTAL_SMS_GATE_CONFIG_DIR": str(tmp_path / "sms-gate")})
    assert result.stdout == "mine", result.stderr
    assert "SMS_GATE_PRIVATE_TOKEN" not in values(secrets)


# ---------------------------------------------------------------------------
# Install, database, encryption and units (host commands are stubbed)
# ---------------------------------------------------------------------------
TOKEN = "abcde-fghjk-mnpqr-stuvw-xyz23-45678"
PASSPHRASE = "bcdef-ghjkm-npqrs-tuvwx-yz234-56789"
SIGNING = "signing-key-for-the-phone-0123456789"
GATE_ENV = "DB_HOST=localhost\nDB_USER=myportal\nDB_PASSWORD=dbpass\nDB_NAME=myportal\nPORTAL_URL=https://portal.example.com\n"


def archive(member: str, payload: bytes) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        info = tarfile.TarInfo(member)
        info.size = len(payload)
        info.mode = 0o755
        tar.addfile(info, io.BytesIO(payload))
    return buffer.getvalue()


def stub_bin(tmp_path: Path, **scripts: str) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name, body in scripts.items():
        (bin_dir / name).write_text("#!/usr/bin/env bash\n" + body)
        (bin_dir / name).chmod(0o755)
    return {"PATH": f"{bin_dir}:{os.environ['PATH']}"}


# Records argv, stdin, any option file (content and mode) and the call number;
# answers from answers/<n> when present, else as a server where SMS Gate's
# database exists. errors/<n> is written to stderr and makes that call fail.
# The server says it is MariaDB unless a "version" file says otherwise.
MARIADB_STUB = (
    'dir="${STUB_DIR:?}"; stdin=$(cat)\n'
    # The server-type query is answered from "version" and not numbered.
    'if [[ "$stdin" == *"@@version_comment"* ]]; then echo "$*" >> "$dir/version-calls"\n'
    '  cat "$dir/version" 2>/dev/null || printf "mariadb.org binary distribution\\t10.11.14-MariaDB\\n"; exit 0; fi\n'
    # So is the Aria probe: "no-aria" makes it fail as MySQL does.
    'if [[ "$stdin" == *"@@aria_block_size"* ]]; then echo "$*" >> "$dir/version-calls"\n'
    '  if [[ -f "$dir/no-aria" ]]; then cat "$dir/no-aria" >&2; exit 1; fi; echo 8192; exit 0; fi\n'
    'n=$(($(cat "$dir/n" 2>/dev/null || echo 0) + 1)); echo "$n" > "$dir/n"\n'
    'echo "$*" > "$dir/argv.$n"; printf "%s\\n" "$stdin" > "$dir/stdin.$n"\n'
    'for arg in "$@"; do case "$arg" in --defaults-extra-file=*) f="${arg#*=}"\n'
    '  cp "$f" "$dir/defaults.$n"; stat -c %a "$f" > "$dir/defaults-mode.$n"; echo "$f" > "$dir/defaults-path.$n" ;; esac; done\n'
    'if [[ -f "$dir/answers/$n" ]]; then cat "$dir/answers/$n"\n'
    'elif grep -q "information_schema.SCHEMATA" "$dir/stdin.$n"; then echo 1\n'
    'elif grep -q "SELECT DATABASE()" "$dir/stdin.$n"; then last="${!#}"; echo "${last#--database=}"; fi\n'
    'if [[ -f "$dir/errors/$n" ]]; then cat "$dir/errors/$n" >&2; exit 1; fi\n'
    '[[ ! -f "$dir/fail" ]] || exit 1\n'
    "exit 0\n"
)


def mariadb_env(
    tmp_path: Path, answers: list[str] | None = None, fail: bool = False, errors: dict[int, str] | None = None
) -> dict[str, str]:
    stub_dir = tmp_path / "mariadb"
    (stub_dir / "answers").mkdir(parents=True)
    (stub_dir / "errors").mkdir()
    for number, answer in enumerate(answers or [], start=1):
        (stub_dir / "answers" / str(number)).write_text(answer)
    for number, error in (errors or {}).items():
        (stub_dir / "errors" / str(number)).write_text(error)
    if fail:
        (stub_dir / "fail").write_text("")
    return stub_bin(tmp_path, mariadb=MARIADB_STUB) | {"STUB_DIR": str(stub_dir)}


def gate_env(tmp_path: Path) -> dict[str, str]:
    config_dir = tmp_path / "etc-sms-gate"
    config_dir.mkdir(exist_ok=True)
    secrets = config_dir / "secrets.env"
    secrets.write_text(
        f"SMS_GATE_PRIVATE_TOKEN={TOKEN}\nSMS_GATE_JWT_SECRET=jwt-secret\nSMS_GATE_DB_PASSWORD=pa'ss\\word\n"
    )
    secrets.chmod(0o600)
    return {
        "MYPORTAL_SMS_GATE_CONFIG_DIR": str(config_dir),
        "MYPORTAL_SMS_GATE_HOME": str(tmp_path / "home"),
        "MYPORTAL_SMS_GATE_BIN": str(tmp_path / "usr/sms-gateway"),
        "MYPORTAL_SMS_GATE_DASHBOARD_BIN": str(tmp_path / "usr/sms-gate-dashboard"),
        "MYPORTAL_SMS_GATE_UNIT_DIR": str(tmp_path / "units"),
        "MYPORTAL_SMS_GATE_ENCRYPTION_DIR": str(tmp_path / "encryption"),
        "MYPORTAL_SMS_GATE_ENCRYPTION_CONF": str(tmp_path / "conf.d/60-encryption.cnf"),
    }


def curl_serving(tmp_path: Path, payload: bytes | None) -> dict[str, str]:
    served = tmp_path / "served.tar.gz"
    if payload is not None:
        served.write_bytes(payload)
    body = (
        'out=""; url=""\n'
        'while (($#)); do case "$1" in -o) out="$2"; shift 2 ;; -*) shift ;; *) url="$1"; shift ;; esac; done\n'
        'echo "$url" >> "$CALLS"\n'
    ) + (f'cp {shlex.quote(str(served))} "$out"\n' if payload is not None else "exit 22\n")
    return stub_bin(tmp_path, curl=body) | {"CALLS": str(tmp_path / "curl-calls")}


def test_release_is_installed_when_its_checksum_matches(tmp_path):
    payload = archive("server", b"#!/bin/sh\necho server\n")
    env = gate_env(tmp_path) | curl_serving(tmp_path, payload) | {
        "MYPORTAL_SMS_GATE_VERSION": "9.9.9",
        "MYPORTAL_SMS_GATE_SHA256": hashlib.sha256(payload).hexdigest(),
    }
    result = run("uname() { echo x86_64; }\ninstall_release server && installed_version server", env_file(tmp_path, ""), env=env)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "9.9.9"
    target = Path(env["MYPORTAL_SMS_GATE_BIN"])
    assert target.read_bytes() == b"#!/bin/sh\necho server\n" and os.access(target, os.X_OK)
    assert (tmp_path / "curl-calls").read_text().strip().endswith("/v9.9.9/server_Linux_x86_64.tar.gz")


def test_pinned_checksums_cover_both_architectures(tmp_path):
    result = run('for k in "${!SMS_GATE_PINNED_SHA256[@]}"; do echo "$k ${SMS_GATE_PINNED_SHA256[$k]}"; done', env_file(tmp_path, ""))
    assert dict(line.split() for line in result.stdout.splitlines()) == {
        "1.54.0/x86_64": "1168a698a8309f90e2cf04f0fda890fe73a27de61f3bc718d90f32cb9d34dcbb",
        "1.54.0/arm64": "c0537302384d640a4e555ca409514311152f3076f11b67432f4a162f69199bd2",
        "0.7.1/x86_64": "874f4035152f136d46628312fc9ecd6f0d9a4a693f1cb88c0d44e39841bcbb2f",
        "0.7.1/arm64": "779c13915894fb168e1ecb9746d847e6f7ca5c2c4c115385683fc0aea4c6f7dc",
    }


def test_checksum_mismatch_keeps_the_installed_binary(tmp_path):
    env = gate_env(tmp_path) | curl_serving(tmp_path, archive("server", b"new")) | {
        "MYPORTAL_SMS_GATE_VERSION": "9.9.9",
        "MYPORTAL_SMS_GATE_SHA256": "0" * 64,
    }
    target, marker = Path(env["MYPORTAL_SMS_GATE_BIN"]), Path(env["MYPORTAL_SMS_GATE_HOME"]) / "server.version"
    target.parent.mkdir()
    marker.parent.mkdir()
    target.write_text("old")
    target.chmod(0o755)
    marker.write_text("1.0.0\n")
    result = run("uname() { echo x86_64; }\ninstall_release server", env_file(tmp_path, ""), env=env)
    assert result.returncode != 0
    assert target.read_text() == "old" and marker.read_text() == "1.0.0\n"
    assert "checksum" in result.stderr


def test_unpinned_version_without_checksum_is_refused(tmp_path):
    env = gate_env(tmp_path) | curl_serving(tmp_path, archive("server", b"x")) | {"MYPORTAL_SMS_GATE_VERSION": "9.9.9"}
    result = run("uname() { echo x86_64; }\ninstall_release server", env_file(tmp_path, ""), env=env)
    assert result.returncode != 0
    assert not (tmp_path / "curl-calls").exists()
    assert "no pinned checksum" in result.stderr


MAIN_STUBS = """\
have_systemd() { return 0; }
ensure_account() { :; }
systemctl() { echo "$*" >> "$SYSTEMCTL_LOG"; }
wait_for_sms_gate() { return 0; }
encrypt_sms_gate_tables() { :; }
warn_if_push_relay_used() { :; }
write_phone_setup() { :; }
chown() { :; }
uname() { echo x86_64; }
"""


def test_failed_upgrade_download_leaves_services_running(tmp_path):
    env = gate_env(tmp_path) | mariadb_env(tmp_path) | curl_serving(tmp_path, None)
    env |= {"SYSTEMCTL_LOG": str(tmp_path / "systemctl-log")}
    home = Path(env["MYPORTAL_SMS_GATE_HOME"])
    home.mkdir()
    for name, binary in (("server", "MYPORTAL_SMS_GATE_BIN"), ("dashboard", "MYPORTAL_SMS_GATE_DASHBOARD_BIN")):
        Path(env[binary]).parent.mkdir(exist_ok=True)
        Path(env[binary]).write_text("old")
        Path(env[binary]).chmod(0o755)
        (home / f"{name}.version").write_text("0.0.1\n")
    path = env_file(tmp_path, GATE_ENV)
    result = run(MAIN_STUBS + "ensure_mariadb_encryption() { :; }\n" + f"main {shlex.quote(str(path))}", path, env=env)
    assert result.returncode == 0, result.stderr
    assert "keeping SMS Gate" in result.stderr, result.stderr
    log = (tmp_path / "systemctl-log").read_text()
    assert "stop" not in log and "disable" not in log
    assert Path(env["MYPORTAL_SMS_GATE_BIN"]).read_text() == "old"
    assert Path(env["MYPORTAL_SMS_GATE_DASHBOARD_BIN"]).read_text() == "old"


def test_local_database_sql_goes_on_stdin(tmp_path):
    env = gate_env(tmp_path) | mariadb_env(tmp_path)
    result = run("ensure_database local", env_file(tmp_path, GATE_ENV), env=env)
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["127.0.0.1", "3306", "sms_gate", "sms_gate"]
    argv = (tmp_path / "mariadb/argv.1").read_text()
    assert "--protocol=socket" in argv and "pa" not in argv and "dbpass" not in argv
    sql = (tmp_path / "mariadb/stdin.1").read_text()
    assert "CREATE DATABASE IF NOT EXISTS `sms_gate`" in sql
    assert "'sms_gate'@'localhost'" in sql and "'sms_gate'@'127.0.0.1'" in sql
    assert "IDENTIFIED BY 'pa''ss\\\\word'" in sql


def test_remote_database_without_privileges_skips_cleanly(tmp_path):
    env = gate_env(tmp_path) | mariadb_env(tmp_path, fail=True) | {"SYSTEMCTL_LOG": str(tmp_path / "systemctl-log")}
    path = env_file(tmp_path, GATE_ENV.replace("DB_HOST=localhost", "DB_HOST=10.0.0.5"))
    stubs = MAIN_STUBS.replace("ensure_account() { :; }\n", "ensure_account() { :; }\ninstall_release() { :; }\n")
    result = run(stubs + f"main {shlex.quote(str(path))}", path, env=env)
    assert result.returncode == 0, result.stderr
    for variable in ("HOST", "PORT", "NAME", "USER", "PASSWORD"):
        assert f"SMS_GATE_DATABASE_{variable}" in result.stderr
    assert "10.0.0.5" in result.stderr
    assert not (tmp_path / "etc-sms-gate/config.yml").exists()
    assert not (tmp_path / "units").exists()
    assert "dbpass" not in (tmp_path / "mariadb/argv.1").read_text()


def test_config_disables_the_cloud_relay_and_sets_retention(tmp_path):
    env = gate_env(tmp_path)
    path = env_file(tmp_path, GATE_ENV + "REDIS_URL=redis://127.0.0.1:6379/0\n")
    first = run("chown() { :; }\nrender_config local", path, env=env)
    assert first.returncode == 0, first.stderr
    assert first.stdout == "changed"
    config = Path(env["MYPORTAL_SMS_GATE_CONFIG_DIR"]) / "config.yml"
    text = config.read_text()
    for expected in (
        '"private"', '"http://127.0.0.1:9/upstream/v1"', '"127.0.0.1:3100"', '"/sms-gate/api"',
        '"portal.example.com"', '"redis://127.0.0.1:6379/3"', f'"{TOKEN}"', '"jwt-secret"', '"pa\'ss\\\\word"',
    ):
        assert expected in text
    for section in ("messages_cleanup", "inbox_cleanup"):
        assert f'  {section}:\n    interval: "1h"\n    max_age: "24h"\n' in text
    assert config.stat().st_mode & 0o777 == 0o640
    assert TOKEN not in first.stdout + first.stderr
    second = run("chown() { :; }\nrender_config local", path, env=env)
    assert second.stdout == "" and second.returncode == 0
    for folder in ("scripts", "deploy"):
        for file in (ROOT / folder).rglob("*"):
            if file.is_file() and file.stat().st_size < 2_000_000:
                assert "api.sms-gate.app" not in file.read_text(errors="ignore"), file


def test_units_run_the_api_worker_and_dashboard_on_localhost(tmp_path):
    env = gate_env(tmp_path)
    path = env_file(tmp_path, GATE_ENV)
    first = run("write_units", path, env=env)
    assert first.returncode == 0, first.stderr
    assert first.stdout == "changed" * 3
    units = tmp_path / "units"
    api, worker, dashboard = (
        (units / name).read_text() for name in ("sms-gate.service", "sms-gate-worker.service", "sms-gate-dashboard.service")
    )
    assert f"ExecStartPre={env['MYPORTAL_SMS_GATE_BIN']} db:migrate up" in api
    assert "HTTP__LISTEN=127.0.0.1:3101" in worker and f"ExecStart={env['MYPORTAL_SMS_GATE_BIN']} worker" in worker
    assert "HTTP__ADDRESS=127.0.0.1:3102" in dashboard
    assert "GATEWAY__URL=http://127.0.0.1:3100/api/3rdparty/v1" in dashboard
    for text in (api, worker, dashboard):
        for line in ("User=smsgate", "Restart=always", "NoNewPrivileges=true", "PrivateTmp=true", "ProtectSystem=strict"):
            assert line in text.splitlines()
        assert f"ReadWritePaths={env['MYPORTAL_SMS_GATE_HOME']}" in text.splitlines()
        assert "api.sms-gate.app" not in text
    assert run("write_units", path, env=env).stdout == ""


def _encryption_snippet(tmp_path: Path, failures: int) -> str:
    return (
        "chown() { :; }\n"
        f'systemctl() {{ echo "$*" >> "{tmp_path}/systemctl-log"; '
        f'if [[ "$*" == "restart mariadb" ]] && (($(grep -c "^restart mariadb" "{tmp_path}/systemctl-log") <= {failures})); then return 1; fi; }}\n'
        "ensure_mariadb_encryption"
    )


def test_encryption_config_rolls_back_when_mariadb_will_not_start(tmp_path):
    env = gate_env(tmp_path)
    result = run(_encryption_snippet(tmp_path, 1), env_file(tmp_path, GATE_ENV), env=env)
    assert result.returncode == 1
    assert "end-to-end encryption" in result.stderr
    assert not Path(env["MYPORTAL_SMS_GATE_ENCRYPTION_CONF"]).exists()
    assert (tmp_path / "systemctl-log").read_text().splitlines() == ["restart mariadb", "restart mariadb"]
    keyfile = Path(env["MYPORTAL_SMS_GATE_ENCRYPTION_DIR"]) / "keyfile"
    assert keyfile.stat().st_mode & 0o777 == 0o400
    assert re.fullmatch(r"1;[0-9a-f]{64}\n", keyfile.read_text())
    keyfile.parent.chmod(0o700)


def test_encryption_config_unchanged_means_no_restart(tmp_path):
    env = gate_env(tmp_path)
    path = env_file(tmp_path, GATE_ENV)
    first = run(_encryption_snippet(tmp_path, 0), path, env=env)
    assert first.returncode == 0 and first.stdout == "changed", first.stderr
    conf = Path(env["MYPORTAL_SMS_GATE_ENCRYPTION_CONF"]).read_text().splitlines()
    for line in ("[mariadb]", "plugin_load_add = file_key_management", "innodb_encrypt_log = ON",
                 "innodb_encrypt_temporary_tables = ON", "encrypt_tmp_files = ON"):
        assert line in conf
    (tmp_path / "systemctl-log").unlink()
    again = run(_encryption_snippet(tmp_path, 0), path, env=env)
    assert again.returncode == 0 and again.stdout == ""
    assert not (tmp_path / "systemctl-log").exists()
    (Path(env["MYPORTAL_SMS_GATE_ENCRYPTION_DIR"])).chmod(0o700)


def test_tables_are_encrypted_by_name_only(tmp_path):
    env = gate_env(tmp_path) | mariadb_env(tmp_path, ["1\n", "devices\nmessages\nbad-name\n"])
    result = run("encrypt_sms_gate_tables", env_file(tmp_path, GATE_ENV), env=env)
    assert result.returncode == 0, result.stderr
    sql = (tmp_path / "mariadb/stdin.3").read_text()
    assert "ALTER TABLE `sms_gate`.`devices` ENCRYPTED=YES" in sql
    assert "ALTER TABLE `sms_gate`.`messages` ENCRYPTED=YES" in sql
    assert "bad-name" not in sql
    assert "bad-name" in result.stderr
    # Any active encryption plugin counts, not only file_key_management.
    check = (tmp_path / "mariadb/stdin.1").read_text()
    assert "PLUGIN_TYPE = 'ENCRYPTION'" in check and "PLUGIN_STATUS = 'ACTIVE'" in check
    assert "file_key_management" not in check


def test_tables_are_left_alone_when_encryption_is_not_active(tmp_path):
    env = gate_env(tmp_path) | mariadb_env(tmp_path, [""])
    result = run("encrypt_sms_gate_tables", env_file(tmp_path, GATE_ENV), env=env)
    assert result.returncode == 0 and "not active" in result.stderr
    assert not (tmp_path / "mariadb/stdin.2").exists()


def test_phone_setup_without_a_public_url_says_what_to_set(tmp_path):
    env = gate_env(tmp_path)
    path = env_file(tmp_path, "PORTAL_URL=https://localhost:8000\n")
    result = run("hostname() { echo myhost; }\nwrite_phone_setup", path, env=env)
    assert result.returncode == 0, result.stderr
    setup = (Path(env["MYPORTAL_SMS_GATE_CONFIG_DIR"]) / "phone-setup").read_text().splitlines()
    assert "server_address=not known yet: set PORTAL_URL to the public https address of MyPortal, then upgrade again" in setup


def test_phone_setup_is_root_only_and_never_printed(tmp_path):
    env = gate_env(tmp_path)
    path = env_file(
        tmp_path,
        GATE_ENV
        + f"SMS_GATE_E2E_PASSPHRASE={PASSPHRASE}\nSMS_GATE_WEBHOOK_SIGNING_KEY={SIGNING}\n"
        + "SMS_GATE_PUBLIC_URL=https://portal.example.com/sms-gate\n",
    )
    result = run("hostname() { echo myhost; }\nwrite_phone_setup", path, env=env)
    assert result.returncode == 0, result.stderr
    setup = Path(env["MYPORTAL_SMS_GATE_CONFIG_DIR"]) / "phone-setup"
    assert setup.stat().st_mode & 0o777 == 0o600
    lines = setup.read_text().splitlines()
    assert "server_address=https://portal.example.com/sms-gate/api/mobile/v1" in lines
    assert f"private_token={TOKEN}" in lines and f"encryption_passphrase={PASSPHRASE}" in lines
    assert f"webhook_signing_key={SIGNING}" in lines
    assert "dashboard=ssh -L 3102:127.0.0.1:3102 myhost, then open http://127.0.0.1:3102/" in lines
    output = result.stdout + result.stderr
    assert str(setup) in output and TOKEN not in output and PASSPHRASE not in output and SIGNING not in output


@pytest.mark.parametrize(("count", "warned"), [("1\n", True), ("0\n", False)])
def test_push_token_warning(tmp_path, count, warned):
    env = gate_env(tmp_path) | mariadb_env(tmp_path, [count])
    result = run("warn_if_push_relay_used", env_file(tmp_path, GATE_ENV), env=env)
    assert result.returncode == 0
    assert ("SSE only" in result.stderr) is warned


def test_failed_restart_restores_the_previous_encryption_config(tmp_path):
    env = gate_env(tmp_path)
    conf = Path(env["MYPORTAL_SMS_GATE_ENCRYPTION_CONF"])
    conf.parent.mkdir()
    conf.write_text("[mariadb]\n# earlier version\n")
    result = run(_encryption_snippet(tmp_path, 1), env_file(tmp_path, GATE_ENV), env=env)
    assert result.returncode == 1
    assert conf.read_text() == "[mariadb]\n# earlier version\n"
    assert (tmp_path / "systemctl-log").read_text().splitlines() == ["restart mariadb"] * 2
    assert "journalctl" not in result.stderr and "end-to-end encryption" in result.stderr
    Path(env["MYPORTAL_SMS_GATE_ENCRYPTION_DIR"]).chmod(0o700)


def test_mariadb_that_stays_down_is_reported_loudly(tmp_path):
    env = gate_env(tmp_path)
    result = run(_encryption_snippet(tmp_path, 2), env_file(tmp_path, GATE_ENV), env=env)
    assert result.returncode == 1
    assert "NOT running" in result.stderr and "journalctl -u mariadb" in result.stderr
    Path(env["MYPORTAL_SMS_GATE_ENCRYPTION_DIR"]).chmod(0o700)


def test_existing_key_management_is_left_alone(tmp_path):
    env = gate_env(tmp_path) | mariadb_env(tmp_path, ["1\n"])
    result = run(_encryption_snippet(tmp_path, 0), env_file(tmp_path, GATE_ENV), env=env)
    assert result.returncode == 0 and result.stdout == ""
    assert "already has encryption key management" in result.stderr
    assert not Path(env["MYPORTAL_SMS_GATE_ENCRYPTION_CONF"]).exists()
    assert not (tmp_path / "encryption").exists()
    assert not (tmp_path / "systemctl-log").exists()


def test_keyfile_location_is_reminded_without_its_content(tmp_path):
    env = gate_env(tmp_path)
    result = run(_encryption_snippet(tmp_path, 0), env_file(tmp_path, GATE_ENV), env=env)
    keyfile = Path(env["MYPORTAL_SMS_GATE_ENCRYPTION_DIR"]) / "keyfile"
    assert f"Back up {keyfile}" in result.stderr
    assert keyfile.read_text().strip()[2:] not in result.stdout + result.stderr
    keyfile.parent.chmod(0o700)


def test_baremetal_upgrade_provisions_sms_gate_without_blocking_and_nginx_serves_only_the_phone_api():
    upgrade = (ROOT / "scripts/upgrade.sh").read_text()
    call = upgrade.index(
        'provision_sms_gate_for_revision "$TARGET_REVISION" \\\n'
        '  || echo "Warning: SMS Gate was not set up or upgraded; the next upgrade retries." >&2'
    )
    assert upgrade.index('provision_gitea_for_revision "$TARGET_REVISION"') < call < upgrade.index("redis_env_after=")
    nginx = (ROOT / "deploy/nginx/myportal-bluegreen.conf").read_text()
    start = nginx.index("location ^~ /sms-gate/api/mobile/v1/ {")
    phone = nginx[start : nginx.index("}", start)]
    for line in ("proxy_buffering off;", "proxy_read_timeout 3600s;", "proxy_pass http://127.0.0.1:3100/api/mobile/v1/;"):
        assert line in phone
    start = nginx.index("location ^~ /sms-gate/ {")
    assert "return 404;" in nginx[start : nginx.index("}", start)]
    assert "3rdparty" not in nginx


def test_second_run_after_a_failed_restart_does_not_restart_mariadb(tmp_path):
    env = gate_env(tmp_path)
    path = env_file(tmp_path, GATE_ENV)
    first = run(_encryption_snippet(tmp_path, 1), path, env=env)
    assert first.returncode == 1
    marker = Path(env["MYPORTAL_SMS_GATE_ENCRYPTION_DIR"]) / "DISABLED-after-failed-restart"
    assert marker.exists()
    assert str(marker) in first.stderr and "delete it to retry" in first.stderr
    (tmp_path / "systemctl-log").unlink()
    second = run(_encryption_snippet(tmp_path, 0), path, env=env)
    assert second.returncode == 0 and second.stdout == ""
    assert not (tmp_path / "systemctl-log").exists()
    assert not Path(env["MYPORTAL_SMS_GATE_ENCRYPTION_CONF"]).exists()
    assert str(marker) in second.stderr and "delete that file" in second.stderr
    # The key directory stays read-only (0500); root, the operator, can delete
    # the marker regardless, so the test opens it only for that step.
    assert marker.parent.stat().st_mode & 0o777 == 0o500
    marker.parent.chmod(0o700)
    marker.unlink()
    marker.parent.chmod(0o500)
    third = run(_encryption_snippet(tmp_path, 0), path, env=env)
    assert third.returncode == 0 and third.stdout == "changed", third.stderr
    marker.parent.chmod(0o700)


def test_missing_keyfile_with_existing_conf_is_not_replaced(tmp_path):
    env = gate_env(tmp_path)
    conf = Path(env["MYPORTAL_SMS_GATE_ENCRYPTION_CONF"])
    conf.parent.mkdir()
    conf.write_text("[mariadb]\nplugin_load_add = file_key_management\n")
    result = run(_encryption_snippet(tmp_path, 0), env_file(tmp_path, GATE_ENV), env=env)
    assert result.returncode == 1
    assert "missing" in result.stderr and "No new key was created" in result.stderr
    assert not (Path(env["MYPORTAL_SMS_GATE_ENCRYPTION_DIR"]) / "keyfile").exists()
    assert not (tmp_path / "systemctl-log").exists()
    assert conf.read_text() == "[mariadb]\nplugin_load_add = file_key_management\n"


@pytest.mark.parametrize("contents", ["", "\n", "not a key\n", "2;" + "a" * 64 + "\n", "1;" + "a" * 64 + "\nbad\n"])
def test_invalid_existing_keyfile_is_not_used(tmp_path, contents):
    env = gate_env(tmp_path)
    keydir = Path(env["MYPORTAL_SMS_GATE_ENCRYPTION_DIR"])
    keydir.mkdir()
    (keydir / "keyfile").write_text(contents)
    result = run(_encryption_snippet(tmp_path, 0), env_file(tmp_path, GATE_ENV), env=env)
    assert result.returncode == 1
    assert "not a MariaDB key file" in result.stderr
    assert not Path(env["MYPORTAL_SMS_GATE_ENCRYPTION_CONF"]).exists()
    assert not (tmp_path / "systemctl-log").exists()
    assert (keydir / "keyfile").read_text() == contents


def test_valid_existing_keyfile_is_used(tmp_path):
    env = gate_env(tmp_path)
    keydir = Path(env["MYPORTAL_SMS_GATE_ENCRYPTION_DIR"])
    keydir.mkdir()
    (keydir / "keyfile").write_text("# operator key\n1;" + "A" * 64 + "\n2;" + "b" * 32 + "\n")
    result = run(_encryption_snippet(tmp_path, 0), env_file(tmp_path, GATE_ENV), env=env)
    assert result.returncode == 0 and result.stdout == "changed", result.stderr


def test_local_sql_errors_never_reach_the_log(tmp_path):
    env = stub_bin(tmp_path, mariadb='cat >/dev/null; echo "ERROR near IDENTIFIED BY \'sekret\'" >&2; exit 1\n')
    result = run("run_sql local <<<\"ALTER USER x IDENTIFIED BY 'sekret'\" || echo failed", env_file(tmp_path, GATE_ENV), env=env)
    assert "failed" in result.stdout
    assert "sekret" not in result.stdout + result.stderr


# ---------------------------------------------------------------------------
# SMS Gate's database is checked the way SMS Gate connects to it
# ---------------------------------------------------------------------------
SECRET_FORMS = ("pa'ss\\word", "pa''ss\\\\word", "pa\\'ss", "Sup3r'secret", "Sup3r''secret", "dbpass")
SUPPLIED_ENV = GATE_ENV.replace("DB_HOST=localhost", "DB_HOST=10.0.0.5") + (
    "SMS_GATE_DATABASE_HOST=db.example.com\nSMS_GATE_DATABASE_PORT=3307\nSMS_GATE_DATABASE_NAME=sms_gate\n"
    "SMS_GATE_DATABASE_USER=sms_gate\nSMS_GATE_DATABASE_PASSWORD=Sup3r'secret\n"
)


def assert_no_secret(text: str) -> None:
    for secret in SECRET_FORMS:
        assert secret not in text, secret


def test_missing_database_is_created_by_the_sms_gate_account(tmp_path):
    # Regression: an account with a grant on sms_gate.* but no sms_gate
    # database made SMS Gate's migration fail with "Unknown database".
    env = gate_env(tmp_path) | mariadb_env(tmp_path, answers=["0\n"])
    result = run("ensure_database supplied", env_file(tmp_path, SUPPLIED_ENV), env=env)
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["db.example.com", "3307", "sms_gate", "sms_gate"]
    stub = tmp_path / "mariadb"
    assert "information_schema.SCHEMATA WHERE SCHEMA_NAME = 'sms_gate'" in (stub / "stdin.1").read_text()
    assert "CREATE DATABASE IF NOT EXISTS `sms_gate` CHARACTER SET utf8mb4" in (stub / "stdin.2").read_text()
    assert "SELECT DATABASE();" in (stub / "stdin.3").read_text()
    assert (stub / "argv.3").read_text().split()[-1] == "--database=sms_gate"
    for call in (1, 2, 3):
        options = (stub / f"defaults.{call}").read_text()
        for line in ('host="db.example.com"', 'port="3307"', 'user="sms_gate"', 'password="Sup3r\'secret"', 'protocol="tcp"'):
            assert line in options
        assert (stub / f"defaults-mode.{call}").read_text().strip() == "600"
        assert not Path((stub / f"defaults-path.{call}").read_text().strip()).exists()
        assert_no_secret((stub / f"argv.{call}").read_text())
    assert_no_secret(result.stdout + result.stderr)


def test_local_database_is_checked_over_tcp_as_sms_gate(tmp_path):
    env = gate_env(tmp_path) | mariadb_env(tmp_path)
    result = run("ensure_database local", env_file(tmp_path, GATE_ENV + "DB_PORT=3307\n"), env=env)
    assert result.returncode == 0, result.stderr
    stub = tmp_path / "mariadb"
    assert (stub / "n").read_text().strip() == "3"  # no CREATE as the account: it exists
    options = (stub / "defaults.2").read_text()
    assert 'host="127.0.0.1"' in options and 'port="3307"' in options and 'protocol="tcp"' in options
    assert 'user="sms_gate"' in options and "dbpass" not in options


def test_units_are_not_started_when_sms_gate_cannot_use_its_database(tmp_path):
    echoed = (
        "--------------\nALTER USER 'sms_gate'@'localhost' IDENTIFIED BY 'pa''ss\\\\word'\n--------------\n\n"
        "ERROR 1045 (28000): Access denied for user 'sms_gate'@'localhost' (using password: YES)\n"
    )
    env = gate_env(tmp_path) | mariadb_env(tmp_path, errors={2: echoed})
    env |= {"SYSTEMCTL_LOG": str(tmp_path / "systemctl-log")}
    path = env_file(tmp_path, GATE_ENV)
    stubs = MAIN_STUBS + "install_release() { :; }\nensure_mariadb_encryption() { :; }\n"
    result = run(stubs + f"main {shlex.quote(str(path))}", path, env=env)
    assert result.returncode == 1
    assert "SMS Gate cannot use its database 'sms_gate' on 127.0.0.1:3306" in result.stderr
    assert "MySQL said: ERROR 1045 (28000): Access denied for user 'sms_gate'@'localhost'" in result.stderr
    assert "ALTER USER" not in result.stderr
    assert_no_secret(result.stdout + result.stderr)
    assert not (tmp_path / "etc-sms-gate/config.yml").exists()
    assert not (tmp_path / "units").exists()
    assert not (tmp_path / "systemctl-log").exists()


def test_supplied_database_the_account_cannot_create_is_reported(tmp_path):
    denied = "ERROR 1044 (42000) at line 1: Access denied for user 'sms_gate'@'%' to database 'sms_gate'\n"
    env = gate_env(tmp_path) | mariadb_env(tmp_path, answers=["0\n"], errors={2: denied})
    result = run("ensure_database supplied", env_file(tmp_path, SUPPLIED_ENV), env=env)
    assert result.returncode == 1
    assert "CREATE DATABASE `sms_gate`" in result.stderr and "SMS_GATE_DATABASE_" in result.stderr
    assert "ERROR 1044 (42000)" in result.stderr
    assert (tmp_path / "mariadb/n").read_text().strip() == "2"
    assert_no_secret(result.stdout + result.stderr)


def test_unprepared_database_statements_are_not_run(tmp_path):
    env = gate_env(tmp_path) | mariadb_env(tmp_path)
    result = run("database_sql() { return 1; }\nensure_database local", env_file(tmp_path, GATE_ENV), env=env)
    assert result.returncode == 1
    assert "could not prepare" in result.stderr
    assert not (tmp_path / "mariadb/n").exists()


@pytest.mark.parametrize("mode", ["local", "remote"])
def test_sql_errors_are_shown_without_secrets(tmp_path, mode):
    errors = (
        "--------------\nCREATE USER IF NOT EXISTS 'sms_gate'@'%' IDENTIFIED BY 'pa''ss\\\\word'\n--------------\n\n"
        "ERROR 1227 (42000) at line 2: Access denied; you need the CREATE USER privilege(s) for this operation\n"
        "ERROR 1064 (42000) at line 3: You have an error in your SQL syntax; near 'IDENTIFIED BY 'pa''ss\\\\word'' at line 1\n"
        "ERROR 1396 (HY000) at line 4: Operation failed for dbpass\n"
    )
    env = gate_env(tmp_path) | mariadb_env(tmp_path, errors={1: errors})
    snippet = f"SMS_GATE_SECRETS={shlex.quote(env['MYPORTAL_SMS_GATE_CONFIG_DIR'])}/secrets.env\nrun_sql {mode} <<<'SELECT 1' || echo failed"
    path = env_file(tmp_path, GATE_ENV.replace("DB_HOST=localhost", "DB_HOST=10.0.0.5"))
    result = run(snippet, path, env=env)
    assert "failed" in result.stdout
    assert "ERROR 1227 (42000) at line 2: Access denied" in result.stderr
    assert "ERROR 1064 (42000) at line 3: You have an error in your SQL syntax; near [statement hidden]" in result.stderr
    assert "ERROR 1396 (HY000) at line 4: Operation failed for [redacted]" in result.stderr
    assert "CREATE USER IF NOT EXISTS" not in result.stderr
    assert_no_secret(result.stdout + result.stderr)


# ---------------------------------------------------------------------------
# Oracle MySQL servers
# ---------------------------------------------------------------------------
MYSQL_VERSION = "MySQL Community Server - GPL\t8.0.46\n"
NO_ARIA = "ERROR 1193 (HY000) at line 1: Unknown system variable 'aria_block_size'\n"


def mysql_env(tmp_path: Path, **kwargs) -> dict[str, str]:
    env = mariadb_env(tmp_path, **kwargs)
    (tmp_path / "mariadb/version").write_text(MYSQL_VERSION)
    return env


@pytest.mark.parametrize(
    ("version", "aria_error", "is_mysql"),
    [
        ("MySQL Community Server - GPL\t8.0.46\n", None, True),
        ("Percona Server (GPL), Release 30\t8.0.36-28\n", None, True),
        ("(Ubuntu)\t8.0.46-0ubuntu0.24.04.6\n", NO_ARIA, True),
        ("Source distribution\t8.0.46\n", NO_ARIA, True),
        ("Source distribution\t10.11.6-MariaDB\n", None, False),
        ("Source distribution\t10.11.6\n", None, False),
        ("mariadb.org binary distribution\t10.11.14-MariaDB-0ubuntu0.24.04.1\n", None, False),
        ("Source distribution\t8.0.46\n", "ERROR 2002 (HY000): Can't connect to local server\n", False),
        ("", None, False),
    ],
)
def test_server_type_defaults_to_mariadb(tmp_path, version, aria_error, is_mysql):
    env = mariadb_env(tmp_path)
    (tmp_path / "mariadb/version").write_text(version)
    if aria_error:
        (tmp_path / "mariadb/no-aria").write_text(aria_error)
    result = run("database_is_mysql local && echo mysql || echo mariadb", env_file(tmp_path, GATE_ENV), env=env)
    assert result.stdout.strip() == ("mysql" if is_mysql else "mariadb"), result.stderr


@pytest.mark.parametrize("name", ["sms-gate", "my$db"])
def test_supplied_database_names_beyond_letters_are_quoted(tmp_path, name):
    env = gate_env(tmp_path) | mariadb_env(tmp_path, answers=["0\n"])
    contents = SUPPLIED_ENV.replace("SMS_GATE_DATABASE_NAME=sms_gate", f"SMS_GATE_DATABASE_NAME={name}")
    result = run("ensure_database supplied", env_file(tmp_path, contents), env=env)
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["db.example.com", "3307", name, "sms_gate"]
    stub = tmp_path / "mariadb"
    assert f"WHERE SCHEMA_NAME = '{name}';" in (stub / "stdin.1").read_text()
    assert f"CREATE DATABASE IF NOT EXISTS `{name}` CHARACTER SET" in (stub / "stdin.2").read_text()
    assert (stub / "argv.3").read_text().split()[-1] == f"--database={name}"


@pytest.mark.parametrize("name", ["a`b", "a'b", 'a"b', "a\\b", "x" * 65])
def test_unusable_database_names_are_refused(tmp_path, name):
    env = gate_env(tmp_path) | mariadb_env(tmp_path)
    contents = SUPPLIED_ENV.replace("SMS_GATE_DATABASE_NAME=sms_gate", f"SMS_GATE_DATABASE_NAME={name}")
    result = run("ensure_database supplied", env_file(tmp_path, contents), env=env)
    assert result.returncode == 1 and "SMS_GATE_DATABASE_NAME" in result.stderr
    assert not (tmp_path / "mariadb/n").exists()


@pytest.mark.parametrize("signal", ["TERM", "INT"])
def test_interrupted_run_leaves_no_option_or_error_files(tmp_path, signal):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    # The client hangs while the option and error files exist; the run is then interrupted.
    hang = 'cat >/dev/null; touch "$STUB_DIR/started"; sleep 30\n'
    env = gate_env(tmp_path) | stub_bin(tmp_path, mariadb=hang)
    env |= {"STUB_DIR": str(tmp_path), "TMPDIR": str(scratch), "SYSTEMCTL_LOG": str(tmp_path / "systemctl-log")}
    path = env_file(tmp_path, SUPPLIED_ENV)
    program = f"source {shlex.quote(str(SCRIPT))}\n" + MAIN_STUBS + "install_release() { :; }\n" + f"main {shlex.quote(str(path))}"
    process = subprocess.Popen(["bash", "-c", program], env={**os.environ, **env}, text=True,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    for _ in range(200):
        if (tmp_path / "started").exists():
            break
        time.sleep(0.05)
    assert (tmp_path / "started").exists()
    assert any(scratch.rglob("sms-gate.*"))
    # As Ctrl-C or systemd would: the whole process group gets the signal.
    os.killpg(process.pid, getattr(__import__("signal"), f"SIG{signal}"))
    process.communicate(timeout=20)
    assert process.returncode != 0
    assert list(scratch.iterdir()) == []


def test_api_unit_starts_after_a_local_mariadb_or_mysql_server(tmp_path):
    env = gate_env(tmp_path)
    assert run("write_units", env_file(tmp_path, GATE_ENV), env=env).returncode == 0
    lines = (tmp_path / "units/sms-gate.service").read_text().splitlines()
    assert "After=network.target mariadb.service mysql.service mysqld.service" in lines
    assert not any(line.startswith(("Wants=", "Requires=")) for line in lines)


def test_mysql_server_gets_no_mariadb_encryption_setup(tmp_path):
    env = gate_env(tmp_path) | mysql_env(tmp_path)
    result = run(_encryption_snippet(tmp_path, 0), env_file(tmp_path, GATE_ENV), env=env)
    assert result.returncode == 0 and result.stdout == "", result.stderr
    assert "the local database server is MySQL" in result.stderr
    assert "docs/wiki/integrations/SMS Gate.md" in result.stderr
    assert "NOT running" not in result.stderr and "Warning" not in result.stderr
    assert not Path(env["MYPORTAL_SMS_GATE_ENCRYPTION_CONF"]).exists()
    assert not Path(env["MYPORTAL_SMS_GATE_ENCRYPTION_DIR"]).exists()
    assert not (tmp_path / "systemctl-log").exists()
    assert not (tmp_path / "mariadb/n").exists()


def test_mysql_tables_are_not_encrypted(tmp_path):
    env = gate_env(tmp_path) | mysql_env(tmp_path)
    result = run("encrypt_sms_gate_tables", env_file(tmp_path, GATE_ENV), env=env)
    assert result.returncode == 0 and result.stderr == ""
    assert not (tmp_path / "mariadb/n").exists()


def test_mysql_install_starts_sms_gate_without_touching_mariadb(tmp_path):
    env = gate_env(tmp_path) | mysql_env(tmp_path) | {"SYSTEMCTL_LOG": str(tmp_path / "systemctl-log")}
    path = env_file(tmp_path, GATE_ENV)
    stubs = MAIN_STUBS.replace("encrypt_sms_gate_tables() { :; }\n", "") + "install_release() { :; }\n"
    result = run(stubs + f"main {shlex.quote(str(path))}", path, env=env)
    assert result.returncode == 0, result.stderr
    log = (tmp_path / "systemctl-log").read_text()
    assert "mariadb" not in log and "restart sms-gate.service" in log
    assert "the local database server is MySQL" in result.stderr
    assert not Path(env["MYPORTAL_SMS_GATE_ENCRYPTION_DIR"]).exists()
    statements = "".join(file.read_text() for file in (tmp_path / "mariadb").glob("stdin.*"))
    assert "ENCRYPTED=YES" not in statements and "information_schema.PLUGINS" not in statements
