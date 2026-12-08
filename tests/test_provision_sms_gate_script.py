"""Tests for scripts/provision_sms_gate.sh (self-hosted SMS Gate, bare metal).

Host mutations are stubbed or not reached; these tests cover the decisions and
the files the script writes.
"""

from __future__ import annotations

import base64
import os
import re
import shlex
import subprocess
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
        ("", "http://myhost/sms-gate"),
    ]
    for portal, expected in cases:
        result = run("hostname() { echo myhost; }\npublic_url", env_file(tmp_path, f"PORTAL_URL={portal}\n"))
        assert result.stdout == expected, result.stderr
    result = run("phone_server_address", env_file(tmp_path, "PORTAL_URL=https://portal.example.com/app\n"))
    assert result.stdout == "https://portal.example.com/sms-gate/api/mobile/v1"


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
    result = run(snippet, path)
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
    second = run(snippet, path)
    assert path.read_bytes() == env_before and secrets.read_bytes() == secrets_before
    for output in (result.stdout + result.stderr, second.stdout + second.stderr):
        assert not any(value in output for value in stored.values())


def test_operator_private_token_is_used(tmp_path):
    path = env_file(tmp_path, "SMS_GATE_PRIVATE_TOKEN=mine\n")
    secrets = tmp_path / "secrets.env"
    snippet = f"SMS_GATE_SECRETS={shlex.quote(str(secrets))}\nensure_gateway_settings\nprivate_token\n"
    result = run(snippet, path)
    assert result.stdout == "mine", result.stderr
    assert "SMS_GATE_PRIVATE_TOKEN" not in values(secrets)
