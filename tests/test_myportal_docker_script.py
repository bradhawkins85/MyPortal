"""Unit tests for the helpers in scripts/myportal-docker.sh.

The end-to-end install/upgrade/rollback flow needs a Docker host and is covered
by .github/workflows/docker-release.yml; these tests exercise the pure shell
logic that decides what to install.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "myportal-docker.sh"


def _run(snippet: str, *, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    # Load every function without running main (the script's last line).
    program = f'source <(sed \'$d\' "{SCRIPT}")\n{snippet}'
    return subprocess.run(
        ["bash", "-c", program],
        text=True,
        capture_output=True,
        env={**os.environ, **(env or {})},
        check=False,
    )


def test_script_is_valid_bash_and_ends_with_main():
    subprocess.run(["bash", "-n", str(SCRIPT)], check=True)
    assert SCRIPT.read_text(encoding="utf-8").rstrip().splitlines()[-1] == 'main "$@"'


def test_help_lists_commands():
    result = subprocess.run(["bash", str(SCRIPT), "help"], text=True, capture_output=True, check=False)
    assert result.returncode == 0
    for command in ("install", "upgrade", "check", "backup", "restore-db", "auto-upgrade", "superadmin", "user verify", "setup"):
        assert command in result.stdout


def test_unknown_command_fails():
    result = subprocess.run(["bash", str(SCRIPT), "bogus"], text=True, capture_output=True, check=False)
    assert result.returncode == 2


@pytest.mark.parametrize(
    ("candidate", "current", "newer"),
    [
        ("v0.6.0", "v0.5.1", True),
        ("v0.10.0", "v0.9.9", True),
        ("v1.0.0", "v1.0.0", False),
        ("v0.5.0", "v0.5.1", False),
        ("0.6.0", "v0.5.1", True),
    ],
)
def test_version_newer(candidate, current, newer):
    result = _run(f'version_newer "{candidate}" "{current}"')
    assert (result.returncode == 0) is newer


@pytest.mark.parametrize(
    ("tag", "valid"),
    [("v0.6.0", True), ("v1.2.3-rc.1", True), ("", False), ("../x", False), ("v1;rm", False)],
)
def test_valid_tag(tag, valid):
    assert (_run(f'valid_tag "{tag}"').returncode == 0) is valid


def test_set_and_get_setting_round_trip(tmp_path):
    config = tmp_path / "settings.env"
    config.write_text("# comment\nKEEP=a=b\nMYPORTAL_VERSION=v1\n", encoding="utf-8")
    config.chmod(0o600)

    result = _run(
        f'set_setting "{config}" MYPORTAL_VERSION v2\n'
        f'set_setting "{config}" MYPORTAL_IMAGE ghcr.io/owner/myportal:v2\n'
        f'printf "[%s]\\n" "$(get_setting "{config}" MYPORTAL_VERSION)"\n'
        f'printf "[%s]\\n" "$(get_setting "{config}" KEEP)"\n'
        f'printf "[%s]\\n" "$(get_setting "{config}" MISSING)"'
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["[v2]", "[a=b]", "[]"]
    assert config.read_text(encoding="utf-8") == (
        "# comment\nKEEP=a=b\nMYPORTAL_VERSION=v2\nMYPORTAL_IMAGE=ghcr.io/owner/myportal:v2\n"
    )
    assert config.stat().st_mode & 0o777 == 0o600


def test_latest_release_tag_parses_github_response(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_curl = bin_dir / "curl"
    fake_curl.write_text(
        "#!/usr/bin/env bash\n"
        'echo "$*" >> "$CALLS"\n'
        "printf '{\\n  \"url\": \"x\",\\n  \"tag_name\": \"v0.6.0\",\\n  \"name\": \"Release\"\\n}'\n",
        encoding="utf-8",
    )
    fake_curl.chmod(0o755)
    calls = tmp_path / "calls"

    result = _run(
        "latest_release_tag",
        env={"PATH": f"{bin_dir}:{os.environ['PATH']}", "CALLS": str(calls)},
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == "v0.6.0"
    assert "https://api.github.com/repos/bradhawkins85/MyPortal/releases/latest" in calls.read_text()


def test_random_secret_length_and_alphabet():
    result = _run("random_secret 64")
    assert result.returncode == 0
    assert len(result.stdout) == 64
    assert set(result.stdout) <= set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-")


def test_image_repository_defaults_to_lowercase_ghcr_path():
    result = _run('printf "%s" "$MYPORTAL_IMAGE_REPO"')
    assert result.stdout == "ghcr.io/bradhawkins85/myportal"


def test_sql_string_hex_encodes_the_value():
    # 'x' OR 1=1 -- must reach MariaDB as data, never as SQL.
    result = _run("sql_string \"x' OR 1=1 --\"")
    assert result.returncode == 0, result.stderr
    assert result.stdout == (
        "CONVERT(UNHEX('7827204f5220313d31202d2d') USING utf8mb4) COLLATE utf8mb4_unicode_ci"
    )


@pytest.mark.parametrize(
    "args",
    [
        "",
        "bogus",
        "grant",
        "grant a@example.com b@example.com",
        "revoke a@example.com --bogus",
        "list a@example.com",
        "create",
        "create a@example.com --first-name",
        "reset-password",
    ],
)
def test_superadmin_rejects_bad_usage_before_touching_docker(args):
    result = subprocess.run(
        ["bash", "-c", f'"{SCRIPT}" superadmin {args}'],
        text=True,
        capture_output=True,
        env={**os.environ, "MYPORTAL_DIR": "/nonexistent"},
        check=False,
    )
    assert result.returncode != 0
    assert "Error:" in result.stderr


@pytest.mark.parametrize(
    ("stdin", "ok"),
    [("a-long-enough-password\n", True), ("short\n", False), ("", False), ("x" * 129 + "\n", False)],
)
def test_read_new_password_from_stdin_enforces_policy(stdin, ok):
    result = subprocess.run(
        ["bash", "-c", f'source <(sed \'$d\' "{SCRIPT}")\nread_new_password false'],
        input=stdin,
        text=True,
        capture_output=True,
        check=False,
    )
    assert (result.returncode == 0) is ok, result.stderr
    if ok:
        assert result.stdout == stdin.rstrip("\n")


def test_read_new_password_generates_a_policy_compliant_password():
    result = _run("read_new_password true")
    assert result.returncode == 0
    assert len(result.stdout) >= 12


def test_hash_password_rejects_output_that_is_not_a_portal_hash():
    result = _run(
        "compose() { printf 'pbkdf2_sha256$600000$abc$def\\x27; DROP TABLE users; --'; }\n"
        "printf secret | hash_password"
    )
    assert result.returncode != 0
    assert "could not hash the password" in result.stderr


def test_hash_password_accepts_a_portal_hash():
    result = _run(
        "compose() { [[ $3 == true ]] || printf 'pbkdf2_sha256$600000$c2FsdA$ZGlnZXN0'; }\n"
        "printf secret | hash_password"
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "pbkdf2_sha256$600000$c2FsdA$ZGlnZXN0"


@pytest.mark.parametrize("args", ["", "verify", "bogus a@example.com", "verify a@example.com b@example.com", "verify --x"])
def test_user_rejects_bad_usage_before_touching_docker(args):
    result = subprocess.run(
        ["bash", "-c", f'"{SCRIPT}" user {args}'],
        text=True,
        capture_output=True,
        env={**os.environ, "MYPORTAL_DIR": "/nonexistent"},
        check=False,
    )
    assert result.returncode != 0
    assert "usage: myportal-docker user verify USERNAME" in result.stderr


def _upgrade_harness(tmp_path, *, installed: str, latest: str, published: bool) -> str:
    """Shell prelude that stubs out Docker, GitHub and root checks for cmd_upgrade."""
    project_env = tmp_path / ".env"
    project_env.write_text(f"MYPORTAL_VERSION={installed}\n", encoding="utf-8")
    app_env = tmp_path / "myportal.env"
    app_env.write_text("REDIS_URL=redis://redis:6379/0\nGITEA_API_TOKEN=connected\nSMS_GATE_URL=http://sms-gate:3000\n")
    (tmp_path / "sms-gate-phone.txt").write_text("configured\n")
    return (
        f'SMS_GATE_PHONE_FILE="{tmp_path}/sms-gate-phone.txt"\n'
        f'PROJECT_ENV="{project_env}"\n'
        f'APP_ENV="{app_env}"\n'
        "require_root() { :; }; require_installed() { :; }; ensure_docker() { :; }\n"
        f"latest_release_tag() {{ printf '%s' '{latest}'; }}\n"
        f"release_published() {{ echo \"published? $1\" >&2; {'true' if published else 'false'}; }}\n"
        'self_update() { echo "self_update $*"; }\n'
        # Called as image=$(obtain_image ...): report on stderr, then stop the run.
        'obtain_image() { echo "obtain_image $*" >&2; exit 3; }\n'
    )


def test_upgrade_refreshes_script_when_already_on_latest_release(tmp_path):
    result = _run(_upgrade_harness(tmp_path, installed="v0.6.4", latest="v0.6.4", published=True) + "cmd_upgrade --yes")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["self_update v0.6.4 upgrade --yes"]
    assert "already the latest release" in result.stderr


def test_upgrade_waits_until_release_is_fully_published(tmp_path):
    result = _run(_upgrade_harness(tmp_path, installed="v0.6.3", latest="v0.6.4", published=False) + "cmd_upgrade --yes")
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""  # self_update did not run
    assert "obtain_image" not in result.stderr
    assert "still being published" in result.stderr


def test_upgrade_proceeds_once_release_is_published(tmp_path):
    result = _run(_upgrade_harness(tmp_path, installed="v0.6.3", latest="v0.6.4", published=True) + "cmd_upgrade --yes")
    assert result.stdout.splitlines() == ["self_update v0.6.4 upgrade --yes"]
    assert "obtain_image v0.6.4" in result.stderr


def test_explicit_upgrade_does_not_wait_for_publication(tmp_path):
    result = _run(
        _upgrade_harness(tmp_path, installed="v0.6.3", latest="v0.6.4", published=False)
        + "cmd_upgrade --version v0.6.4 --yes"
    )
    assert "published?" not in result.stderr
    assert "obtain_image v0.6.4" in result.stderr


@pytest.mark.parametrize("available", [True, False])
def test_release_published_checks_the_release_script_asset(tmp_path, available):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_curl = bin_dir / "curl"
    fake_curl.write_text(f'#!/usr/bin/env bash\necho "$*" >> "$CALLS"\nexit {0 if available else 22}\n', encoding="utf-8")
    fake_curl.chmod(0o755)
    calls = tmp_path / "calls"
    result = _run('release_published v0.6.4', env={"PATH": f"{bin_dir}:{os.environ['PATH']}", "CALLS": str(calls)})
    assert (result.returncode == 0) is available
    assert "https://github.com/bradhawkins85/MyPortal/releases/download/v0.6.4/myportal-docker.sh" in calls.read_text()


@pytest.mark.parametrize("same", [True, False])
def test_self_update_installs_the_installed_release_script(tmp_path, same):
    published = "#!/usr/bin/env bash\necho new\n"
    installed = tmp_path / "myportal-docker"
    installed.write_text(published if same else "#!/usr/bin/env bash\necho old\n", encoding="utf-8")
    project_env = tmp_path / ".env"
    project_env.write_text("MYPORTAL_VERSION=v0.6.4\n", encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    source = tmp_path / "published.sh"
    source.write_text(published, encoding="utf-8")
    fake_curl = bin_dir / "curl"
    # Honour "-o FILE" by copying the published script there.
    fake_curl.write_text(
        '#!/usr/bin/env bash\nwhile (($#)); do [[ $1 == -o ]] && cp "$SRC" "$2"; shift; done\n', encoding="utf-8"
    )
    fake_curl.chmod(0o755)

    result = _run(
        f'INSTALLED_SCRIPT="{installed}"; PROJECT_ENV="{project_env}"\n'
        "require_root() { :; }; require_installed() { :; }\n"
        "cmd_self_update",
        env={"PATH": f"{bin_dir}:{os.environ['PATH']}", "SRC": str(source)},
    )

    assert result.returncode == 0, result.stderr
    assert installed.read_text(encoding="utf-8") == published
    assert ("already the version" in result.stderr) is same


# ---------------------------------------------------------------------------
# Blue/green slots
# ---------------------------------------------------------------------------
def test_help_lists_rollback():
    result = subprocess.run(["bash", str(SCRIPT), "help"], text=True, capture_output=True, check=False)
    assert "rollback" in result.stdout


def test_slot_helpers():
    result = _run(
        'printf "%s %s %s\\n" "$(other_slot blue)" "$(other_slot green)" "$(other_slot "")"\n'
        'printf "%s %s\\n" "$(slot_key blue IMAGE)" "$(slot_key green VERSION)"'
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["green blue blue", "BLUE_IMAGE GREEN_VERSION"]


@pytest.mark.parametrize(("slot", "service"), [("", "app"), ("blue", "app_blue"), ("green", "app_green")])
def test_app_service_follows_the_active_slot(tmp_path, slot, service):
    project_env = tmp_path / ".env"
    project_env.write_text(f"ACTIVE_SLOT={slot}\n", encoding="utf-8")
    result = _run(f'PROJECT_ENV="{project_env}"; app_service')
    assert result.stdout == service


def test_compose_file_publishes_the_port_only_on_the_proxy(tmp_path):
    yaml = pytest.importorskip("yaml")
    compose_file = tmp_path / "docker-compose.yml"
    result = _run(f'COMPOSE_FILE="{compose_file}"; write_compose_file')
    assert result.returncode == 0, result.stderr
    services = yaml.safe_load(compose_file.read_text(encoding="utf-8"))["services"]
    assert set(services) == {
        "db", "redis", "gitea", "sms-gate", "sms-gate-worker", "sms-gate-dashboard", "app_blue", "app_green", "proxy",
    }
    assert services["proxy"]["ports"] == ["${HTTP_BIND}:${HTTP_PORT}:8080"]
    # The only other published port is the dashboard's, on loopback.
    published = {name: svc["ports"] for name, svc in services.items() if "ports" in svc and name != "proxy"}
    assert set(published) == {"sms-gate-dashboard"}
    assert all(port.startswith("127.0.0.1:") for port in published["sms-gate-dashboard"])
    for slot in ("blue", "green"):
        app = services[f"app_{slot}"]
        assert "ports" not in app
        assert app["image"] == "${" + slot.upper() + "_IMAGE}"
        assert app["environment"]["APP_INSTANCE_ID"] == slot
        assert app["environment"]["PORT"] == "8000"
        assert app["environment"]["TRUSTED_PROXIES"] == "${APP_TRUSTED_PROXIES}"
    assert services["app_blue"]["volumes"] == services["app_green"]["volumes"]
    # Cached tray installers outlive a container upgrade, so devices keep a
    # working download until the new release's installers replace them.
    assert "tray_installers:/app/app/static/tray" in services["app_blue"]["volumes"]
    assert "ports" not in services["redis"]
    assert services["redis"]["volumes"] == ["redis_data:/data"]
    assert services["redis"]["healthcheck"]["test"] == ["CMD", "redis-cli", "ping"]
    gitea = services["gitea"]
    assert "ports" not in gitea and gitea["profiles"] == ["local-gitea"]
    assert gitea["image"] == "${GITEA_IMAGE}" and gitea["env_file"] == "gitea.env"
    assert gitea["volumes"] == ["gitea_data:/data"]
    assert gitea["environment"]["GITEA__server__ROOT_URL"] == "${GITEA_ROOT_URL}"
    assert gitea["environment"]["GITEA__service__DISABLE_REGISTRATION"] == "true"
    assert gitea["environment"]["GITEA__service__REQUIRE_SIGNIN_VIEW"] == "false"
    assert gitea["environment"]["GITEA__repository_0X2E_upload__ENABLED"] == "true"
    assert gitea["environment"]["GITEA__repository_0X2E_upload__ALLOWED_TYPES"] == "*/*"
    assert gitea["environment"]["GITEA__repository_0X2E_upload__FILE_MAX_SIZE"] == "1024"


@pytest.mark.parametrize("contents", ["", "REDIS_URL=\n", 'export REDIS_URL = ""\n', "# REDIS_URL=old\n"])
def test_redis_defaults_are_applied_once(tmp_path, contents):
    app_env = tmp_path / "myportal.env"
    app_env.write_text(contents + "DB_NAME=existing\n")
    app_env.chmod(0o600)
    project_env = tmp_path / ".env"
    project_env.write_text("")
    result = _run(
        f'APP_ENV="{app_env}"; PROJECT_ENV="{project_env}"\n'
        "ensure_redis_settings\nensure_redis_settings\n"
        "compose() { [[ $1 == ps ]] || echo \"$*\"; }\nensure_local_redis"
    )
    assert result.returncode == 0, result.stderr
    assert app_env.read_text().count("REDIS_URL=redis://redis:6379/0") == 1
    assert "DB_NAME=existing" in app_env.read_text()
    assert app_env.stat().st_mode & 0o777 == 0o600
    assert result.stderr.strip() == "up -d --no-recreate --pull missing --wait redis"


def test_configured_external_redis_is_preserved_and_not_installed(tmp_path):
    app_env = tmp_path / "myportal.env"
    contents = 'export REDIS_URL = "rediss://user:secret@cache.internal:6380/2"\n'
    app_env.write_text(contents)
    project_env = tmp_path / ".env"
    project_env.write_text("REDIS_IMAGE=custom:7\n")
    result = _run(
        f'APP_ENV="{app_env}"; PROJECT_ENV="{project_env}"\n'
        "ensure_redis_settings\ncompose() { exit 99; }\nensure_local_redis"
    )
    assert result.returncode == 0, result.stderr
    assert app_env.read_text() == contents
    assert project_env.read_text() == "REDIS_IMAGE=custom:7\n"


def test_existing_redis_container_is_never_pulled_or_recreated(tmp_path):
    app_env = tmp_path / "myportal.env"
    app_env.write_text("REDIS_URL=redis://redis:6379/0\n")
    result = _run(
        f'APP_ENV="{app_env}"\n'
        'compose() { if [[ $1 == ps ]]; then echo existing-container; else echo "$*"; fi; }\n'
        "ensure_local_redis"
    )
    assert result.returncode == 0, result.stderr
    assert result.stderr.strip() == "up -d --no-recreate --pull never --wait redis"


def test_upgrade_applies_redis_defaults_even_on_current_release(tmp_path):
    harness = _upgrade_harness(tmp_path, installed="v1", latest="v1", published=True)
    (tmp_path / "myportal.env").write_text("REDIS_URL=\n")
    result = _run(harness + 'deploy_release() { echo "deploy $2"; }\ncmd_upgrade --yes')
    assert result.returncode == 0, result.stderr
    assert "deploy v1" in result.stdout


def test_proxy_config_applies_only_valid_trusted_proxies(tmp_path):
    app_env = tmp_path / "myportal.env"
    app_env.write_text(
        'TRUSTED_PROXIES="10.0.0.5, 192.168.0.0/16,fd00::/8, evil; include /etc/passwd,host.example"\n',
        encoding="utf-8",
    )
    proxy_dir = tmp_path / "proxy"
    result = _run(f'APP_ENV="{app_env}"; PROXY_DIR="{proxy_dir}"; write_proxy_config green')
    assert result.returncode == 0, result.stderr
    config = (proxy_dir / "myportal.conf").read_text(encoding="utf-8")
    for entry in ("10.0.0.5", "192.168.0.0/16", "fd00::/8"):
        assert f"set_real_ip_from {entry};" in config
        assert f"    {entry} 1;" in config
    assert "evil" not in config and "host.example" not in config
    assert config.count("set_real_ip_from") == 3
    assert "ignoring TRUSTED_PROXIES entry 'evil;include/etc/passwd'" in result.stderr
    # The application only ever sees the address the proxy determined.
    assert "proxy_set_header X-Forwarded-For $remote_addr;" in config
    assert (proxy_dir / "active-slot.inc").read_text(encoding="utf-8").splitlines()[-1] == (
        "server app_green:8000 resolve max_fails=0;"
    )
    assert (proxy_dir / "myportal-unavailable.html").is_file()
    assert oct(proxy_dir.stat().st_mode & 0o777) == oct(0o755)


def test_proxy_config_keeps_the_active_slot(tmp_path):
    proxy_dir = tmp_path / "proxy"
    proxy_dir.mkdir()
    (proxy_dir / "active-slot.inc").write_text("server app_blue:8000 resolve;\n", encoding="utf-8")
    result = _run(f'APP_ENV="{tmp_path}/missing.env"; PROXY_DIR="{proxy_dir}"; write_proxy_config green')
    assert result.returncode == 0, result.stderr
    assert "app_blue" in (proxy_dir / "active-slot.inc").read_text(encoding="utf-8")
    assert "set_real_ip_from" not in (proxy_dir / "myportal.conf").read_text(encoding="utf-8")


def _deploy_harness(tmp_path, *, ready: bool) -> str:
    """Stub Docker for deploy_release; the green slot is idle, blue serves v1."""
    project_env = tmp_path / ".env"
    project_env.write_text(
        "MYPORTAL_VERSION=v1\nMYPORTAL_IMAGE=img:v1\nACTIVE_SLOT=blue\n"
        "BLUE_IMAGE=img:v1\nGREEN_IMAGE=img:v0\nBLUE_VERSION=v1\nGREEN_VERSION=v0\n",
        encoding="utf-8",
    )
    (tmp_path / "myportal.env").write_text("DB_NAME=myportal\n")
    calls = tmp_path / "calls"
    return (
        f'PROJECT_ENV="{project_env}"; COMPOSE_FILE="{tmp_path}/docker-compose.yml"\n'
        f'APP_ENV="{tmp_path}/myportal.env"; PROXY_DIR="{tmp_path}/proxy"; MYPORTAL_DRAIN_SECONDS=0\n'
        f'GITEA_ENV="{tmp_path}/gitea.env"; GITEA_ADMIN_FILE="{tmp_path}/gitea-admin.txt"\n'
        f'SMS_GATE_ENV="{tmp_path}/sms-gate.env"; SMS_GATE_PHONE_FILE="{tmp_path}/sms-gate-phone.txt"\n'
        f'MARIADB_CONF_FILE="{tmp_path}/mariadb-encryption.cnf"; MARIADB_KEY_DIR="{tmp_path}/mariadb-encryption"\n'
        f'compose() {{ echo "compose $*" >> "{calls}"; }}\n'
        f'switch_proxy() {{ echo "switch_proxy $*" >> "{calls}"; }}\n'
        "refresh_app_trusted_proxies() { :; }\n"
        "wait_for_proxy() { :; }\n"
        f'wait_for_container_health() {{ echo "wait_for_container_health $*" >> "{calls}"; }}\n'
        f"wait_for_service() {{ {'true' if ready else 'false'}; }}\n"
        "service_container() { :; }\n"
    )


def test_deploy_switches_to_the_idle_slot_once_ready(tmp_path):
    result = _run(_deploy_harness(tmp_path, ready=True) + "deploy_release img:v2 v2")
    assert result.returncode == 0, result.stderr
    settings = (tmp_path / ".env").read_text(encoding="utf-8")
    for line in ("ACTIVE_SLOT=green", "GREEN_IMAGE=img:v2", "GREEN_VERSION=v2", "MYPORTAL_VERSION=v2",
                 "MYPORTAL_IMAGE=img:v2", "BLUE_IMAGE=img:v1", "BLUE_VERSION=v1"):
        assert line in settings.splitlines()
    calls = (tmp_path / "calls").read_text(encoding="utf-8").splitlines()
    assert "compose up -d --no-deps --force-recreate app_green" in calls
    # The old slot keeps running until Docker reports the new one healthy, for
    # reverse proxies that route by container health.
    assert (
        calls.index("switch_proxy green")
        < calls.index("wait_for_container_health app_green")
        < calls.index("compose stop app_blue")
    )


def _health_harness(tmp_path, *states: str) -> str:
    """Stub docker inspect to report STATES for the container, one per call."""
    states_file = tmp_path / "states"
    states_file.write_text("".join(f"{state}\n" for state in states), encoding="utf-8")
    return (
        'service_container() { echo container-id; }\n'
        "sleep() { :; }\n"
        f'docker() {{ local state; state=$(head -n1 "{states_file}"); sed -i 1d "{states_file}"; '
        '[[ $state != fail ]] || return 1; echo "$state"; }\n'
    )


@pytest.mark.parametrize(
    ("states", "waited"),
    [(("healthy",), False), (("none",), False), (("starting", "fail", "starting", "healthy"), True)],
)
def test_container_health_wait(tmp_path, states, waited):
    result = _run(_health_harness(tmp_path, *states) + "wait_for_container_health app_green")
    assert result.returncode == 0, result.stderr
    assert ("Waiting for Docker to report app_green healthy (currently starting)" in result.stderr) is waited


def test_container_health_wait_gives_up(tmp_path):
    result = _run(
        _health_harness(tmp_path, *(["unhealthy"] * 3))
        + "SECONDS=0; sleep() { SECONDS=$((SECONDS + 60)); }\nwait_for_container_health app_green"
    )
    assert result.returncode != 0


def test_container_health_wait_needs_the_container(tmp_path):
    result = _run(_health_harness(tmp_path, "healthy") + "service_container() { :; }\nwait_for_container_health app_green")
    assert result.returncode != 0


def test_deploy_leaves_the_serving_slot_alone_when_the_release_fails(tmp_path):
    result = _run(_deploy_harness(tmp_path, ready=False) + "deploy_release img:v2 v2")
    assert result.returncode != 0
    settings = (tmp_path / ".env").read_text(encoding="utf-8").splitlines()
    for line in ("ACTIVE_SLOT=blue", "GREEN_IMAGE=img:v0", "MYPORTAL_VERSION=v1"):
        assert line in settings
    calls = (tmp_path / "calls").read_text(encoding="utf-8").splitlines()
    assert not any(call.startswith("switch_proxy") for call in calls)
    assert "compose stop app_green" in calls
    assert "compose stop app_blue" not in calls


@pytest.mark.parametrize(
    ("settings", "message"),
    [
        ("MYPORTAL_VERSION=v1\n", "no previous release is kept yet"),
        ("MYPORTAL_VERSION=v2\nACTIVE_SLOT=blue\nGREEN_VERSION=v2\nGREEN_IMAGE=img:v2\n", "no previous release is kept"),
        ("MYPORTAL_VERSION=v2\nACTIVE_SLOT=blue\nGREEN_VERSION=\n", "no previous release is kept"),
    ],
)
def test_rollback_refuses_without_a_previous_release(tmp_path, settings, message):
    project_env = tmp_path / ".env"
    project_env.write_text(settings, encoding="utf-8")
    result = _run(
        f'PROJECT_ENV="{project_env}"\n'
        "require_root() { :; }; require_installed() { :; }; ensure_docker() { :; }\n"
        "deploy_release() { echo deployed; }\n"
        "cmd_rollback --yes"
    )
    assert result.returncode != 0
    assert message in result.stderr
    assert "deployed" not in result.stdout


def test_rollback_switches_to_the_kept_release_and_skips_the_newer_one(tmp_path):
    project_env = tmp_path / ".env"
    project_env.write_text(
        "MYPORTAL_VERSION=v2\nACTIVE_SLOT=blue\nGREEN_VERSION=v1\nGREEN_IMAGE=img:v1\n", encoding="utf-8"
    )
    result = _run(
        f'PROJECT_ENV="{project_env}"\n'
        "require_root() { :; }; require_installed() { :; }; ensure_docker() { :; }\n"
        "docker() { [[ $1 == image ]]; }\n"
        'deploy_release() { echo "deploy_release $*"; }\n'
        "cmd_rollback --yes"
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["deploy_release img:v1 v1"]
    assert "FAILED_VERSION=v2" in project_env.read_text(encoding="utf-8").splitlines()


def test_conversion_stops_when_the_override_changes_the_old_app_service(tmp_path):
    (tmp_path / "docker-compose.override.yml").write_text(
        "services:\n  app:\n    labels:\n      - traefik.enable=true\n", encoding="utf-8"
    )
    harness = _deploy_harness(tmp_path, ready=True)
    project_env = tmp_path / ".env"
    project_env.write_text("MYPORTAL_VERSION=v1\nMYPORTAL_IMAGE=img:v1\n", encoding="utf-8")
    result = _run(harness + f'MYPORTAL_DIR="{tmp_path}"\ndeploy_release img:v2 v2')
    assert result.returncode != 0
    assert "changes the 'app' service" in result.stderr
    assert not (tmp_path / "calls").exists()
    assert project_env.read_text(encoding="utf-8") == "MYPORTAL_VERSION=v1\nMYPORTAL_IMAGE=img:v1\n"


def test_readiness_probe_ignores_http_proxy_settings():
    # An HTTP_PROXY in myportal.env (or injected by Docker) must not route the
    # in-container check of 127.0.0.1 through the proxy, where it never succeeds.
    import http.server
    import socket
    import threading

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - http.server API
            body = b'{"status":"ok","version":"v1"}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    try:
        server = http.server.HTTPServer(("127.0.0.1", 8000), Handler)
    except OSError:
        pytest.skip("port 8000 is in use")
    with socket.socket() as blackhole:
        blackhole.bind(("127.0.0.1", 0))
        proxy = f"http://127.0.0.1:{blackhole.getsockname()[1]}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        program = _run('printf "%s" "$READYZ_PROGRAM"').stdout
        result = subprocess.run(
            ["python3", "-c", program],
            text=True,
            capture_output=True,
            env={**os.environ, "HTTP_PROXY": proxy, "http_proxy": proxy, "NO_PROXY": "", "no_proxy": ""},
            timeout=30,
            check=False,
        )
    finally:
        server.shutdown()
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == '{"status":"ok","version":"v1"}'


def test_switch_proxy_replaces_a_stopped_proxy_without_reloading_it(tmp_path):
    calls = tmp_path / "calls"
    state = tmp_path / "started"
    result = _run(
        f'PROXY_DIR="{tmp_path}"\n'
        # No proxy runs until "compose up" starts one.
        f'compose() {{ echo "compose $*" >> "{calls}"; touch "{state}"; }}\n'
        f'service_container() {{ [[ -f "{state}" ]] && echo proxy-id; }}\n'
        f'docker() {{ echo "docker $*" >> "{calls}"; [[ $1 == inspect ]] && echo "proxy-id now"; }}\n'
        "switch_proxy green"
    )
    assert result.returncode == 0, result.stderr
    lines = calls.read_text(encoding="utf-8").splitlines()
    assert "compose up -d --no-deps --force-recreate proxy" in lines
    assert not any("reload" in line for line in lines)
    assert "app_green" in (tmp_path / "active-slot.inc").read_text(encoding="utf-8")


def test_switch_proxy_reloads_a_running_proxy(tmp_path):
    calls = tmp_path / "calls"
    result = _run(
        f'PROXY_DIR="{tmp_path}"\n'
        f'compose() {{ echo "compose $*" >> "{calls}"; }}\n'
        "service_container() { echo proxy-id; }\n"
        f'docker() {{ echo "docker $*" >> "{calls}"; [[ $1 == inspect ]] && echo "proxy-id then"; return 0; }}\n'
        "switch_proxy blue"
    )
    assert result.returncode == 0, result.stderr
    lines = calls.read_text(encoding="utf-8").splitlines()
    assert "compose up -d --no-deps proxy" in lines
    assert "docker exec proxy-id nginx -s reload" in lines


def _compose_download_harness(tmp_path, *, checksum: str) -> str:
    # Stub curl: resolve "latest" to v2.40.0 and serve the binary and checksum.
    return (
        f'BINARY_BODY="compose-binary"; CHECKSUM_BODY="{checksum}"\n'
        "curl() {\n"
        '  local out="" url="" arg\n'
        '  while (($#)); do\n'
        '    case "$1" in -o) out="$2"; shift 2;; -w) shift 2;; -*) shift;; *) url="$1"; shift;; esac\n'
        "  done\n"
        '  case "$url" in\n'
        '    */latest) printf "%s" "https://github.com/docker/compose/releases/tag/v2.40.0";;\n'
        '    */download/v2.40.0/docker-compose-linux-x86_64) printf "%s" "$BINARY_BODY" >"$out";;\n'
        '    */download/v2.40.0/docker-compose-linux-x86_64.sha256) printf "%s\\n" "$CHECKSUM_BODY" >"$out";;\n'
        "    *) return 22;;\n"
        "  esac\n"
        "}\n"
        f'install_compose_binary "{tmp_path}/plugins" x86_64\n'
    )


def test_compose_binary_installs_only_when_checksum_matches(tmp_path):
    import hashlib

    digest = hashlib.sha256(b"compose-binary").hexdigest()
    result = _run(_compose_download_harness(tmp_path, checksum=f"{digest} *docker-compose-linux-x86_64"))
    assert result.returncode == 0, result.stderr
    installed = tmp_path / "plugins" / "docker-compose"
    assert installed.read_bytes() == b"compose-binary"
    assert os.access(installed, os.X_OK)


@pytest.mark.parametrize("checksum", ["0" * 64 + " *docker-compose-linux-x86_64", "", "not-a-checksum"])
def test_compose_binary_fails_closed_on_checksum_mismatch(tmp_path, checksum):
    result = _run(_compose_download_harness(tmp_path, checksum=checksum))
    assert result.returncode != 0
    assert "Checksum verification failed" in result.stderr
    assert not (tmp_path / "plugins" / "docker-compose").exists()


# ---------------------------------------------------------------------------
# Gitea (RMM script library)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("contents", "managed"),
    [
        ("", True),
        ("GITEA_BASE_URL=\n", True),
        ("GITEA_BASE_URL=http://gitea:3000\n", True),
        ("GITEA_PROVISION=false\n", False),
        ("GITEA_PROVISION=OFF\n", False),
        ("GITEA_BASE_URL=https://git.example.com\n", False),
    ],
)
def test_gitea_runs_only_when_not_disabled_or_external(tmp_path, contents, managed):
    app_env = tmp_path / "myportal.env"
    app_env.write_text(contents)
    result = _run(f'APP_ENV="{app_env}"; gitea_managed')
    assert (result.returncode == 0) is managed


def test_gitea_settings_generate_secrets_once(tmp_path):
    app_env = tmp_path / "myportal.env"
    app_env.write_text("PORTAL_URL=https://portal.example.com\n")
    project_env = tmp_path / ".env"
    project_env.write_text("HTTP_PORT=8080\nGITEA_IMAGE=gitea/gitea:1.0\n")
    gitea_env = tmp_path / "gitea.env"
    prelude = f'APP_ENV="{app_env}"; PROJECT_ENV="{project_env}"; GITEA_ENV="{gitea_env}"\n'
    assert _run(prelude + "ensure_gitea_settings").returncode == 0
    first = gitea_env.read_text()
    result = _run(prelude + "MYPORTAL_GITEA_IMAGE=gitea/gitea:2.0; ensure_gitea_settings")
    assert result.returncode == 0, result.stderr
    assert gitea_env.read_text() == first
    assert gitea_env.stat().st_mode & 0o777 == 0o600
    secrets = dict(line.split("=", 1) for line in first.splitlines())
    assert set(secrets) == {"GITEA__security__SECRET_KEY", "GITEA__security__INTERNAL_TOKEN", "GITEA__oauth2__JWT_SECRET"}
    assert len(secrets["GITEA__oauth2__JWT_SECRET"]) == 43
    settings = project_env.read_text().splitlines()
    assert "GITEA_IMAGE=gitea/gitea:2.0" in settings
    assert "GITEA_ROOT_URL=https://portal.example.com/gitea/" in settings


def test_gitea_root_url_without_portal_url_uses_host_and_port(tmp_path):
    project_env = tmp_path / ".env"
    project_env.write_text("HTTP_PORT=8080\n")
    result = _run(f'APP_ENV="{tmp_path}/none"; PROJECT_ENV="{project_env}"; hostname() {{ echo box; }}; gitea_root_url')
    assert result.stdout == "http://box:8080/gitea/"


def _gitea_stubs(tmp_path, *, user_exists=False, repo_status="404") -> str:
    calls = tmp_path / "calls"
    users = "1 myportal m@x true true" if user_exists else "1 other o@x true true"
    return (
        f'gitea_cli() {{ echo "cli $*" >> "{calls}"\n'
        '  case "$*" in\n'
        f'    *"user list"*) printf "ID Username Email IsActive IsAdmin\\n{users}\\n" ;;\n'
        "    *\"user create\"*) echo \"generated random password is 'secret-pw'\" ;;\n"
        f'    *generate-access-token*) echo "{"b" * 40}" ;;\n'
        "  esac; }\n"
        f'gitea_api() {{ echo "api $* stdin=$(cat)" >> "{calls}"; if [[ $1 == GET ]]; then echo {repo_status}; else echo 201; fi; }}\n'
    )


def test_connect_gitea_creates_account_repository_and_token(tmp_path):
    app_env = tmp_path / "myportal.env"
    app_env.write_text("DB_NAME=myportal\nGITEA_PUBLIC_URL=/custom\n")
    app_env.chmod(0o600)
    admin = tmp_path / "gitea-admin.txt"
    result = _run(
        f'APP_ENV="{app_env}"; PROJECT_ENV="{tmp_path}/.env"; GITEA_ADMIN_FILE="{admin}"; hostname() {{ echo box; }}\n'
        + _gitea_stubs(tmp_path) + "connect_gitea"
    )
    assert result.returncode == 0, result.stderr
    settings = app_env.read_text().splitlines()
    for line in ("GITEA_API_TOKEN=" + "b" * 40, "GITEA_BASE_URL=http://gitea:3000", "GITEA_PUBLIC_URL=/custom",
                 "GITEA_SCRIPTS_REPOSITORY=myportal/rmm-scripts", "GITEA_SCRIPTS_BRANCH=main", "DB_NAME=myportal"):
        assert line in settings
    assert app_env.stat().st_mode & 0o777 == 0o600
    assert admin.read_text() == "url=http://box/gitea/\nusername=myportal\npassword=secret-pw\n"
    assert admin.stat().st_mode & 0o777 == 0o600
    log = (tmp_path / "calls").read_text()
    assert "--scopes write:repository" in log
    assert 'api POST /user/repos' in log and '"name":"Public-Files"' in log and '"private":false' in log
    assert '"name":"Private-Files"' in log
    assert "secret-pw" not in log.split("stdin=")[0]


def test_connect_gitea_reuses_an_existing_repository_and_account(tmp_path):
    app_env = tmp_path / "myportal.env"
    app_env.write_text("")
    result = _run(
        f'APP_ENV="{app_env}"; GITEA_ADMIN_FILE="{tmp_path}/gitea-admin.txt"\n'
        + _gitea_stubs(tmp_path, user_exists=True, repo_status="200") + "connect_gitea"
    )
    assert result.returncode == 0, result.stderr
    log = (tmp_path / "calls").read_text()
    assert "user create" not in log and "POST" not in log
    assert "GITEA_API_TOKEN=" + "b" * 40 in app_env.read_text()


@pytest.mark.parametrize(("scopes", "replaced"), [('"read:repository"', True), ('"write:repository"', False), ('"all"', False)])
def test_connect_gitea_replaces_a_read_only_token(tmp_path, scopes, replaced):
    old = "c" * 32 + "12345678"
    app_env = tmp_path / "myportal.env"
    app_env.write_text(f"GITEA_API_TOKEN={old}\nDB_NAME=myportal\n")
    tokens = f'[{{"id":1,"name":"myportal-1","sha1":"","token_last_eight":"12345678","scopes":[{scopes}]}}]'
    result = _run(
        f'APP_ENV="{app_env}"; GITEA_ADMIN_FILE="{tmp_path}/gitea-admin.txt"\n'
        + _gitea_stubs(tmp_path, user_exists=True, repo_status="200")
        + f"gitea_get() {{ cat >/dev/null; printf '%s' '{tokens}'; }}\nconnect_gitea"
    )
    assert result.returncode == 0, result.stderr
    settings = app_env.read_text().splitlines()
    assert ("GITEA_API_TOKEN=" + ("b" * 40 if replaced else old)) in settings
    assert "DB_NAME=myportal" in settings


def test_external_gitea_is_never_started(tmp_path):
    app_env = tmp_path / "myportal.env"
    app_env.write_text("GITEA_BASE_URL=https://git.example.com\n")
    result = _run(f'APP_ENV="{app_env}"; compose() {{ exit 99; }}; ensure_local_gitea')
    assert result.returncode == 0, result.stderr


def test_gitea_failure_does_not_block_the_deploy(tmp_path):
    app_env = tmp_path / "myportal.env"
    app_env.write_text("")
    result = _run(f'APP_ENV="{app_env}"; compose() {{ return 1; }}; ensure_local_gitea; echo continued')
    assert result.returncode == 0
    assert result.stdout.strip() == "continued"
    assert "Gitea did not start" in result.stderr


def test_deploy_starts_gitea_before_the_new_slot(tmp_path):
    result = _run(_deploy_harness(tmp_path, ready=True) + "deploy_release img:v2 v2")
    assert result.returncode == 0, result.stderr
    calls = (tmp_path / "calls").read_text(encoding="utf-8").splitlines()
    assert calls.index("compose up -d --pull missing --wait gitea") < calls.index(
        "compose up -d --no-deps --force-recreate app_green"
    )


def test_upgrade_on_current_release_connects_gitea_once(tmp_path):
    harness = _upgrade_harness(tmp_path, installed="v1", latest="v1", published=True)
    (tmp_path / "myportal.env").write_text("REDIS_URL=redis://redis:6379/0\n")
    result = _run(harness + 'deploy_release() { echo "deploy $2"; }\ncmd_upgrade --yes')
    assert result.returncode == 0, result.stderr
    assert "deploy v1" in result.stdout


def test_proxy_serves_gitea_under_its_path(tmp_path):
    proxy_dir = tmp_path / "proxy"
    result = _run(f'APP_ENV="{tmp_path}/none"; PROXY_DIR="{proxy_dir}"; write_proxy_config blue')
    assert result.returncode == 0, result.stderr
    config = (proxy_dir / "myportal.conf").read_text(encoding="utf-8")
    assert "location ^~ /gitea/ {" in config
    block = config.split("location ^~ /gitea/ {", 1)[1].split("}", 1)[0]
    assert "client_max_body_size 0;" in block
    assert "proxy_request_buffering off;" in block
    assert "proxy_send_timeout 600s;" in block
    assert "proxy_read_timeout 600s;" in block
    assert "rewrite ^/gitea(/.*)$ $1 break;" in config
    # A variable keeps the proxy starting when this installation has no Gitea.
    assert "set $myportal_gitea gitea:3000;" in config and "proxy_pass http://$myportal_gitea;" in config


def test_prune_keeps_gitea_backups_per_kind(tmp_path):
    backups = tmp_path / "backups"
    backups.mkdir()
    for index in range(4):
        (backups / f"gitea-v1-{index}.tar.gz").write_text("x")
        os.utime(backups / f"gitea-v1-{index}.tar.gz", (1000 + index, 1000 + index))
    result = _run(f'BACKUP_DIR="{backups}"; MYPORTAL_BACKUPS_TO_KEEP=2; prune_backups')
    assert result.returncode == 0, result.stderr
    assert sorted(path.name for path in backups.iterdir()) == ["gitea-v1-2.tar.gz", "gitea-v1-3.tar.gz"]


def _event_log_backup_harness(tmp_path, settings: str) -> str:
    (tmp_path / "myportal.env").write_text(settings, encoding="utf-8")
    return (
        f'APP_ENV="{tmp_path}/myportal.env"\nBACKUP_DIR="{tmp_path}/backups"\n'
        f'compose() {{ echo "compose $*" >>"{tmp_path}/calls"; cat >"{tmp_path}/stdin"; echo "-- dump"; }}\n'
        "info() { :; }\n"
    )


def test_event_log_backup_is_skipped_unless_enabled(tmp_path):
    settings = "EVENT_LOG_DB_HOST=db\nEVENT_LOG_DB_USER=events\nEVENT_LOG_DB_NAME=eventlogs\n"
    result = _run(_event_log_backup_harness(tmp_path, settings) + "backup_event_logs v1")
    assert result.returncode == 0, result.stderr
    assert result.stdout == "" and not (tmp_path / "calls").exists()


def test_event_log_backup_dumps_with_credentials_on_stdin(tmp_path):
    settings = (
        "EVENT_LOG_DB_BACKUP=true\nEVENT_LOG_DB_HOST=db\nEVENT_LOG_DB_USER=events\n"
        "EVENT_LOG_DB_PASSWORD=s3cret\nEVENT_LOG_DB_NAME=eventlogs\n"
    )
    result = _run(_event_log_backup_harness(tmp_path, settings) + "backup_event_logs v1")
    assert result.returncode == 0, result.stderr
    path = Path(result.stdout)
    assert path.name.startswith("eventlog-v1-") and path.stat().st_size > 0
    calls = (tmp_path / "calls").read_text(encoding="utf-8")
    assert "s3cret" not in calls and calls.rstrip().endswith("sh eventlogs")
    assert "password=s3cret" in (tmp_path / "stdin").read_text(encoding="utf-8")


def test_stats_backup_is_skipped_unless_enabled(tmp_path):
    settings = "STATS_DB_HOST=db\nSTATS_DB_USER=stats\nSTATS_DB_NAME=stats\n"
    result = _run(_event_log_backup_harness(tmp_path, settings) + "backup_stats v1")
    assert result.returncode == 0, result.stderr
    assert result.stdout == "" and not (tmp_path / "calls").exists()


def test_stats_backup_dumps_with_credentials_on_stdin(tmp_path):
    settings = (
        "STATS_DB_BACKUP=true\nSTATS_DB_HOST=db\nSTATS_DB_USER=stats\n"
        "STATS_DB_PASSWORD=s3cret\nSTATS_DB_NAME=myportal_stats\n"
    )
    result = _run(_event_log_backup_harness(tmp_path, settings) + "backup_stats v1")
    assert result.returncode == 0, result.stderr
    path = Path(result.stdout)
    assert path.name.startswith("stats-v1-") and path.stat().st_size > 0
    calls = (tmp_path / "calls").read_text(encoding="utf-8")
    assert "s3cret" not in calls and calls.rstrip().endswith("sh myportal_stats")


def test_connect_gitea_adds_public_on_upgrade_without_replacing_token(tmp_path):
    app_env = tmp_path / "myportal.env"
    app_env.write_text("GITEA_API_TOKEN=existing\n")
    credentials = tmp_path / "admin-credentials"
    credentials.write_text("password=installer-password\n")
    calls = tmp_path / "calls"
    result = _run(
        f'APP_ENV="{app_env}"; GITEA_ADMIN_FILE="{credentials}"\n'
        'gitea_token_is_read_only() { return 1; }\n'
        'gitea_cli() { exit 99; }\n'
        f'gitea_api() {{ local auth; auth=$(cat); echo "$* stdin=$auth" >> "{calls}"; '
        'if [[ $1 == GET ]]; then echo 404; '
        'elif [[ $auth == \'user = "myportal:installer-password"\' ]]; then echo 201; '
        'else echo 403; fi; }\n'
        'connect_gitea'
    )
    assert result.returncode == 0, result.stderr
    log = calls.read_text()
    assert 'GET /repos/myportal/Public-Files stdin=header = "Authorization: token existing"' in log
    assert '"name":"Public-Files"' in log and '"private":false' in log
    assert '"name":"Private-Files"' in log and '"private":true' in log
    # Nothing to rename: no old "Public" repository exists.
    assert "PATCH" not in log
    assert 'stdin=user = "myportal:installer-password"' in log
    assert "GITEA_API_TOKEN=existing" in app_env.read_text()


# ---------------------------------------------------------------------------
# refresh
# ---------------------------------------------------------------------------
def test_help_lists_refresh():
    result = subprocess.run(["bash", str(SCRIPT), "help"], text=True, capture_output=True, check=False)
    assert "refresh [--yes]" in result.stdout


def test_refresh_rejects_unknown_options_before_touching_docker():
    result = subprocess.run(
        ["bash", "-c", f'"{SCRIPT}" refresh --bogus'],
        text=True,
        capture_output=True,
        env={**os.environ, "MYPORTAL_DIR": "/nonexistent"},
        check=False,
    )
    assert result.returncode != 0
    assert "unknown option for refresh: --bogus" in result.stderr


def test_running_services_leaves_out_one_off_containers():
    result = _run(
        "docker() { printf 'proxy False\\ndb False\\napp_green False\\napp_green True\\nmigrate True\\n\\ndb False\\n'; }\n"
        "running_services"
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["app_green", "db", "proxy"]


def _refresh_harness(tmp_path, *, settings: str, image_present: bool = True, db_starts: bool = True) -> str:
    """Stub Docker for cmd_refresh; blue serves v1 with Redis, Gitea and the proxy running."""
    (tmp_path / ".env").write_text(settings, encoding="utf-8")
    (tmp_path / "myportal.env").write_text("REDIS_URL=redis://redis:6379/0\n", encoding="utf-8")
    calls = tmp_path / "calls"
    return (
        f'PROJECT_ENV="{tmp_path}/.env"; COMPOSE_FILE="{tmp_path}/docker-compose.yml"\n'
        f'APP_ENV="{tmp_path}/myportal.env"; PROXY_DIR="{tmp_path}/proxy"; GITEA_ENV="{tmp_path}/gitea.env"\n'
        f'SMS_GATE_ENV="{tmp_path}/sms-gate.env"; SMS_GATE_PHONE_FILE="{tmp_path}/sms-gate-phone.txt"\n'
        f'MARIADB_CONF_FILE="{tmp_path}/mariadb-encryption.cnf"; MARIADB_KEY_DIR="{tmp_path}/mariadb-encryption"\n'
        "require_root() { :; }; require_installed() { :; }; ensure_docker() { :; }; take_deploy_lock() { :; }\n"
        f'docker() {{ echo "docker $*" >> "{calls}"; {"true" if image_present else "false"}; }}\n'
        "running_services() { printf 'app_blue\\ndb\\ngitea\\nproxy\\nredis\\n'; }\n"
        f'compose() {{ echo "compose $*" >> "{calls}"; {"true" if db_starts else "[[ $* != *db ]]"}; }}\n'
        f'obtain_image() {{ echo "obtain_image $*" >> "{calls}"; printf img:pulled-again; }}\n'
        f'deploy_release() {{ echo "deploy_release $*" >> "{calls}"; set_setting "$PROJECT_ENV" ACTIVE_SLOT blue; }}\n'
    )


def test_refresh_recreates_the_database_then_the_other_services_then_the_app(tmp_path):
    settings = "MYPORTAL_VERSION=v1\nMYPORTAL_IMAGE=img:v1\nACTIVE_SLOT=blue\n"
    result = _run(_refresh_harness(tmp_path, settings=settings) + "cmd_refresh --yes")
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "calls").read_text(encoding="utf-8").splitlines() == [
        "docker image inspect img:v1",
        "compose up -d --no-deps --force-recreate --timeout 60 --wait db",
        "compose up -d --no-deps --force-recreate gitea proxy redis",
        "deploy_release img:v1 v1",
    ]
    # Recreated from freshly written configuration, still pointing at the serving slot.
    assert (tmp_path / "docker-compose.yml").is_file()
    assert "app_blue" in (tmp_path / "proxy" / "active-slot.inc").read_text(encoding="utf-8")


def test_refresh_fetches_the_installed_release_again_when_its_image_is_gone(tmp_path):
    settings = "MYPORTAL_VERSION=v1\nMYPORTAL_IMAGE=img:v1\nACTIVE_SLOT=blue\n"
    result = _run(_refresh_harness(tmp_path, settings=settings, image_present=False) + "cmd_refresh --yes")
    assert result.returncode == 0, result.stderr
    calls = (tmp_path / "calls").read_text(encoding="utf-8").splitlines()
    assert "obtain_image v1" in calls
    assert calls[-1] == "deploy_release img:pulled-again v1"


def test_refresh_converts_a_pre_blue_green_installation_first(tmp_path):
    settings = "MYPORTAL_VERSION=v1\nMYPORTAL_IMAGE=img:v1\n"
    result = _run(_refresh_harness(tmp_path, settings=settings) + "cmd_refresh --yes")
    assert result.returncode == 0, result.stderr
    calls = (tmp_path / "calls").read_text(encoding="utf-8").splitlines()
    assert calls[1] == "deploy_release img:v1 v1"
    assert calls[2] == "compose up -d --no-deps --force-recreate --timeout 60 --wait db"
    assert calls[-1] == "deploy_release img:v1 v1"


def test_refresh_stops_when_the_database_does_not_start(tmp_path):
    settings = "MYPORTAL_VERSION=v1\nMYPORTAL_IMAGE=img:v1\nACTIVE_SLOT=blue\n"
    result = _run(_refresh_harness(tmp_path, settings=settings, db_starts=False) + "cmd_refresh --yes")
    assert result.returncode != 0
    assert "the database did not start again" in result.stderr
    calls = (tmp_path / "calls").read_text(encoding="utf-8")
    assert "gitea proxy redis" not in calls and "deploy_release" not in calls


def test_refresh_requires_an_installed_release(tmp_path):
    result = _run(_refresh_harness(tmp_path, settings="MYPORTAL_VERSION=\n") + "cmd_refresh --yes")
    assert result.returncode != 0
    assert "no installed release is recorded" in result.stderr
    assert not (tmp_path / "calls").exists()


def test_upgrade_renames_public_repository_to_public_files(tmp_path):
    app_env = tmp_path / "myportal.env"
    app_env.write_text("GITEA_API_TOKEN=existing\n")
    calls = tmp_path / "calls"
    result = _run(
        f'APP_ENV="{app_env}"; GITEA_ADMIN_FILE="{tmp_path}/admin-credentials"\n'
        'gitea_token_is_read_only() { return 1; }\n'
        'gitea_cli() { exit 99; }\n'
        f'gitea_api() {{ echo "$*" >> "{calls}"; cat >/dev/null; case "$1 $2" in '
        '"GET /repos/myportal/Public") echo 200 ;; '
        f'"GET /repos/myportal/Public-Files") [[ -e "{calls}.renamed" ]] && echo 200 || echo 404 ;; '
        f'"GET /repos/myportal/Private-Files") echo 200 ;; PATCH*) touch "{calls}.renamed"; echo 200 ;; '
        '*) echo 404 ;; esac; }\n'
        'connect_gitea',
    )
    assert result.returncode == 0, result.stderr
    log = calls.read_text()
    assert 'PATCH /repos/myportal/Public {"name":"Public-Files"}' in log
    assert "POST /user/repos" not in log


def test_dockerfile_keeps_tray_installers_on_a_writable_volume():
    dockerfile = (SCRIPT.parents[1] / "Dockerfile").read_text(encoding="utf-8")
    volume_line = next(line for line in dockerfile.splitlines() if line.startswith("VOLUME "))
    assert '"/app/app/static/tray"' in volume_line
    assert "/app/app/static/tray" in dockerfile.split("install -d", 1)[1].split("&&", 1)[0]


def _files_backup_harness(tmp_path, settings: str) -> str:
    (tmp_path / "myportal.env").write_text(settings, encoding="utf-8")
    return (
        f'APP_ENV="{tmp_path}/myportal.env"\nBACKUP_DIR="{tmp_path}/backups"\n'
        f'app_exec() {{ echo "app_exec $*" >>"{tmp_path}/calls"; echo archive; }}\n'
        f'compose() {{ echo "compose $*" >>"{tmp_path}/calls"; echo archive; }}\n'
        "service_container() { echo gitea-1; }\n"
        "info() { :; }\n"
    )


@pytest.mark.parametrize(("function", "kind"), [("backup_files", "files"), ("backup_gitea", "gitea")])
def test_files_and_gitea_backups_made_by_default(tmp_path, function, kind):
    result = _run(_files_backup_harness(tmp_path, "") + f"{function} v1")
    assert result.returncode == 0, result.stderr
    path = Path(result.stdout)
    assert path.name.startswith(f"{kind}-v1-") and path.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(
    ("function", "setting"),
    [("backup_files", "SKIP_FILES_BACKUP"), ("backup_gitea", "SKIP_GITEA_BACKUP")],
)
def test_files_and_gitea_backups_skipped_when_configured(tmp_path, function, setting):
    result = _run(_files_backup_harness(tmp_path, f"{setting}=true\n") + f"{function} v1")
    assert result.returncode == 0, result.stderr
    assert result.stdout == "" and not (tmp_path / "calls").exists()


def test_gitea_backup_skipped_without_gitea_container(tmp_path):
    harness = _files_backup_harness(tmp_path, "") + "service_container() { :; }\n"
    result = _run(harness + "backup_gitea v1")
    assert result.returncode == 0, result.stderr
    assert result.stdout == "" and not (tmp_path / "calls").exists()


def test_timestamp_lines_prefixes_every_line_in_utc():
    # A partial last line without a newline is still stamped.
    result = _run("printf 'first\\n\\nlast' | timestamp_lines", env={"TZ": "Australia/Sydney"})
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    assert len(lines) == 3
    pattern = r"^\[\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\] "
    assert all(re.match(pattern, line) for line in lines)
    assert [re.sub(pattern, "", line) for line in lines] == ["first", "", "last"]


def test_process_requests_timestamps_upgrade_output():
    contents = SCRIPT.read_text()
    assert '| timestamp_lines >"$log"' in contents
    assert 'upgrade --yes 2>&1 | timestamp_lines >>"$log"' in contents
    assert "status=${PIPESTATUS[0]}" in contents


# ---------------------------------------------------------------------------
# SMS Gate
# ---------------------------------------------------------------------------
PHONE_CODE = r"^[a-hjkmnp-z2-9]{5}(-[a-hjkmnp-z2-9]{5}){5}$"


def _sms_gate_prelude(tmp_path) -> str:
    return (
        f'APP_ENV="{tmp_path}/myportal.env"; PROJECT_ENV="{tmp_path}/.env"\n'
        f'SMS_GATE_ENV="{tmp_path}/sms-gate.env"; SMS_GATE_PHONE_FILE="{tmp_path}/sms-gate-phone.txt"\n'
        f'MARIADB_CONF_FILE="{tmp_path}/mariadb-encryption.cnf"; MARIADB_KEY_DIR="{tmp_path}/mariadb-encryption"\n'
        f'COMPOSE_FILE="{tmp_path}/docker-compose.yml"; PROXY_DIR="{tmp_path}/proxy"\n'
    )


def _setting(path, key):
    for line in path.read_text().splitlines():
        if line.startswith(key + "="):
            return line.split("=", 1)[1]
    return None


@pytest.mark.parametrize(
    ("contents", "managed"),
    [
        ("", True),
        ("SMS_GATE_URL=\n", True),
        ("SMS_GATE_URL=http://sms-gate:3000\n", True),
        ("SMS_GATE_PROVISION=no\n", False),
        ("SMS_GATE_PROVISION=OFF\n", False),
        ("SMS_GATE_URL=https://sms.example.com\n", False),
    ],
)
def test_sms_gate_runs_only_when_not_disabled_or_external(tmp_path, contents, managed):
    app_env = tmp_path / "myportal.env"
    app_env.write_text(contents)
    assert (_run(f'APP_ENV="{app_env}"; sms_gate_managed').returncode == 0) is managed


def test_phone_code_and_b64_key_formats():
    code = _run("phone_code")
    assert code.returncode == 0, code.stderr
    assert re.fullmatch(PHONE_CODE, code.stdout)
    key = _run("b64_key")
    import base64

    assert len(base64.b64decode(key.stdout, validate=True)) == 32


def test_sms_gate_settings_generate_secrets_once(tmp_path):
    app_env = tmp_path / "myportal.env"
    app_env.write_text("PORTAL_URL=https://portal.example.com\nREDIS_URL=redis://redis:6379/0\n")
    app_env.chmod(0o600)
    project_env = tmp_path / ".env"
    project_env.write_text("HTTP_PORT=8080\n")
    prelude = _sms_gate_prelude(tmp_path)
    assert _run(prelude + "ensure_sms_gate_settings").returncode == 0
    first = (tmp_path / "sms-gate.env").read_text()
    first_app = app_env.read_text()
    result = _run(prelude + "ensure_sms_gate_settings")
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "sms-gate.env").read_text() == first
    assert app_env.read_text() == first_app
    assert (tmp_path / "sms-gate.env").stat().st_mode & 0o777 == 0o600
    secrets = dict(line.split("=", 1) for line in first.splitlines())
    assert set(secrets) == {"DATABASE__PASSWORD", "GATEWAY__PRIVATE_TOKEN", "JWT__SECRET"}
    assert re.fullmatch(PHONE_CODE, secrets["GATEWAY__PRIVATE_TOKEN"])
    assert _setting(app_env, "SMS_GATE_URL") == "http://sms-gate:3000"
    assert _setting(app_env, "SMS_GATE_PUBLIC_URL") == "https://portal.example.com/sms-gate"
    assert re.fullmatch(PHONE_CODE, _setting(app_env, "SMS_GATE_E2E_PASSPHRASE"))
    import base64

    key_id, _, key = _setting(app_env, "SMS_ENCRYPTION_KEYS").partition(":")
    assert key_id == "k1" and len(base64.b64decode(key, validate=True)) == 32
    assert _setting(app_env, "SMS_ENCRYPTION_ACTIVE_KEY_ID") == "k1"
    assert _setting(app_env, "SMS_FINGERPRINT_KEY") and _setting(app_env, "SMS_GATE_WEBHOOK_SIGNING_KEY")
    assert _setting(project_env, "SMS_GATE_CACHE_URL") == "redis://redis:6379/3"
    assert _setting(project_env, "SMS_GATE_API_HOST") == "portal.example.com"
    assert _setting(project_env, "SMS_GATE_IMAGE") == "ghcr.io/android-sms-gateway/server:v1.54.0"
    assert _setting(project_env, "SMS_GATE_DASHBOARD_IMAGE") == "ghcr.io/android-sms-gateway/web-dashboard:v0.7.1"
    assert (tmp_path / "mariadb-encryption").is_dir()
    assert "plugin_load_add" not in (tmp_path / "mariadb-encryption.cnf").read_text()


def test_sms_gate_settings_keep_existing_values_and_use_an_owner_token(tmp_path):
    app_env = tmp_path / "myportal.env"
    app_env.write_text(
        'SMS_ENCRYPTION_KEYS="k9:abc"\nSMS_ENCRYPTION_ACTIVE_KEY_ID=\nSMS_FINGERPRINT_KEY=keep\n'
        "SMS_GATE_PRIVATE_TOKEN=owner-token\nSMS_GATE_E2E_PASSPHRASE='mine'\n"
    )
    (tmp_path / ".env").write_text("")
    result = _run(_sms_gate_prelude(tmp_path) + "ensure_sms_gate_settings")
    assert result.returncode == 0
    assert "only one of SMS_ENCRYPTION_KEYS" in result.stderr
    assert 'SMS_ENCRYPTION_KEYS="k9:abc"' in app_env.read_text()
    assert _setting(app_env, "SMS_ENCRYPTION_ACTIVE_KEY_ID") == ""
    assert _setting(app_env, "SMS_FINGERPRINT_KEY") == "keep"
    assert _setting(app_env, "SMS_GATE_E2E_PASSPHRASE") == "'mine'"
    assert "GATEWAY__PRIVATE_TOKEN=owner-token" in (tmp_path / "sms-gate.env").read_text()
    assert _setting(tmp_path / ".env", "SMS_GATE_CACHE_URL") == "memory://"


def test_unmanaged_sms_gate_still_gets_myportal_keys_and_an_inert_db_config(tmp_path):
    app_env = tmp_path / "myportal.env"
    app_env.write_text("SMS_GATE_URL=https://sms.example.com\n")
    (tmp_path / ".env").write_text("")
    result = _run(_sms_gate_prelude(tmp_path) + "ensure_sms_gate_settings")
    assert result.returncode == 0, result.stderr
    assert _setting(app_env, "SMS_ENCRYPTION_KEYS", ) and _setting(app_env, "SMS_FINGERPRINT_KEY")
    assert _setting(app_env, "SMS_GATE_E2E_PASSPHRASE") is None
    assert _setting(app_env, "SMS_GATE_URL") == "https://sms.example.com"
    conf = (tmp_path / "mariadb-encryption.cnf").read_text()
    assert "plugin_load_add" not in conf and conf.startswith("#")


def test_compose_defines_sms_gate_services_without_the_cloud_relay(tmp_path):
    yaml = pytest.importorskip("yaml")
    compose_file = tmp_path / "docker-compose.yml"
    assert _run(f'COMPOSE_FILE="{compose_file}"; write_compose_file').returncode == 0
    services = yaml.safe_load(compose_file.read_text(encoding="utf-8"))["services"]
    for name in ("sms-gate", "sms-gate-worker", "sms-gate-dashboard"):
        assert services[name]["profiles"] == ["local-sms-gate"]
        assert services[name]["restart"] == "unless-stopped"
    server, worker, dashboard = services["sms-gate"], services["sms-gate-worker"], services["sms-gate-dashboard"]
    assert "ports" not in server and "ports" not in worker
    assert server["env_file"] == "sms-gate.env" and worker["env_file"] == "sms-gate.env"
    assert server["image"] == "${SMS_GATE_IMAGE}" and worker["image"] == "${SMS_GATE_IMAGE}"
    assert server["environment"]["GATEWAY__UPSTREAM_URL"] == "http://127.0.0.1:9/upstream/v1"
    assert server["environment"]["GATEWAY__MODE"] == "private"
    assert server["environment"]["DATABASE__DATABASE"] == "sms_gate"
    assert server["environment"]["HTTP__API__PATH"] == "/sms-gate/api"
    assert worker["command"] == ["/app/app", "worker"]
    assert worker["environment"]["DATABASE__DATABASE"] == "sms_gate"
    assert worker["environment"]["TASKS__INBOX_CLEANUP__MAX_AGE"] == "24h"
    assert worker["environment"]["TASKS__MESSAGES_CLEANUP__MAX_AGE"] == "24h"
    assert server["depends_on"]["db"]["condition"] == "service_healthy"
    assert dashboard["image"] == "${SMS_GATE_DASHBOARD_IMAGE}"
    assert dashboard["environment"]["GATEWAY__URL"] == "http://sms-gate:3000/api/3rdparty/v1"
    assert dashboard["ports"] == ["127.0.0.1:3102:3000"]
    assert "./mariadb-encryption.cnf:/etc/mysql/conf.d/60-myportal-encryption.cnf:ro" in services["db"]["volumes"]
    assert "./mariadb-encryption:/etc/mysql/encryption:ro" in services["db"]["volumes"]
    assert "api.sms-gate.app" not in SCRIPT.read_text(encoding="utf-8")


def test_sms_gate_database_sql_goes_to_the_db_container_on_stdin(tmp_path):
    sms_env = tmp_path / "sms-gate.env"
    sms_env.write_text("DATABASE__PASSWORD=pa'ss-word_1\nGATEWAY__PRIVATE_TOKEN=x\n")
    stdin_file = tmp_path / "stdin"
    result = _run(
        f'SMS_GATE_ENV="{sms_env}"\n'
        f'compose() {{ printf "%s\\n" "$@" > "{tmp_path}/argv"; cat > "{stdin_file}"; }}\n'
        "ensure_sms_gate_database"
    )
    assert result.returncode == 0, result.stderr
    argv = (tmp_path / "argv").read_text().splitlines()
    assert argv[:5] == ["exec", "-T", "db", "sh", "-c"]
    assert "pa'ss-word_1" not in "\n".join(argv)
    assert 'MYSQL_PWD="$MARIADB_ROOT_PASSWORD"' in argv[5] and "-p" not in argv[5]
    sql = stdin_file.read_text()
    assert "CREATE DATABASE IF NOT EXISTS `sms_gate`" in sql
    assert "CREATE USER IF NOT EXISTS 'sms_gate'@'%'" in sql
    assert "GRANT ALL PRIVILEGES ON `sms_gate`.*" in sql
    # An escaped string literal: CREATE USER takes no expression.
    assert "IDENTIFIED BY 'pa''ss-word_1';" in sql
    assert "ALTER USER 'sms_gate'@'%' IDENTIFIED BY 'pa''ss-word_1';" in sql
    assert "PASSWORD(" not in sql and "UNHEX" not in sql


def test_sms_gate_database_failure_never_logs_the_password(tmp_path):
    sms_env = tmp_path / "sms-gate.env"
    sms_env.write_text("DATABASE__PASSWORD=sekret-pw\n")
    result = _run(
        f'SMS_GATE_ENV="{sms_env}"\ncompose() {{ cat >/dev/null; echo "syntax near sekret-pw" >&2; return 1; }}\n'
        "ensure_sms_gate_database"
    )
    assert result.returncode == 1
    assert "sekret-pw" not in result.stdout + result.stderr
    assert "could not create the SMS Gate database account" in result.stderr


def test_sql_literal_escapes_quotes_and_backslashes():
    result = _run("sql_literal \"a'b\\\\c\"")
    assert result.stdout == "'a''b\\\\c'"


def test_sms_gate_needs_setup_until_the_first_start_finishes(tmp_path):
    app_env = tmp_path / "myportal.env"
    app_env.write_text("SMS_GATE_URL=http://sms-gate:3000\n")
    phone = tmp_path / "sms-gate-phone.txt"
    prelude = f'APP_ENV="{app_env}"; SMS_GATE_PHONE_FILE="{phone}"\n'
    assert _run(prelude + "sms_gate_needs_setup").returncode == 0
    phone.write_text("x")
    assert _run(prelude + "sms_gate_needs_setup").returncode != 0
    app_env.write_text("SMS_GATE_PROVISION=false\n")
    phone.unlink()
    assert _run(prelude + "sms_gate_needs_setup").returncode != 0


def test_docker_encryption_conf_is_recreated_when_only_the_keyfile_survives(tmp_path):
    (tmp_path / "myportal.env").write_text("")
    (tmp_path / ".env").write_text("")
    keydir = tmp_path / "mariadb-encryption"
    keydir.mkdir()
    (keydir / "keyfile").write_text("1;" + "a" * 64 + "\n")
    result = _run(_sms_gate_prelude(tmp_path) + "ensure_sms_gate_settings")
    assert result.returncode == 0, result.stderr
    assert "plugin_load_add = file_key_management" in (tmp_path / "mariadb-encryption.cnf").read_text()


def _encryption_harness(tmp_path, *, fail_waits: int, active: str = "0") -> str:
    (tmp_path / "waits").write_text(str(fail_waits))
    return (
        _sms_gate_prelude(tmp_path)
        + f'printf "# SMS Gate encryption at rest is off.\\n" > "$MARIADB_CONF_FILE"\n'
        f'compose() {{ echo "compose $*" >> "{tmp_path}/calls"; }}\n'
        f"mariadb_encryption_active() {{ echo {active}; }}\n"
        f'wait_for_container_health() {{ local n; n=$(cat "{tmp_path}/waits"); '
        f'if ((n > 0)); then echo $((n - 1)) > "{tmp_path}/waits"; return 1; fi; }}\n'
    )


def test_docker_encryption_rolls_back_when_db_will_not_start(tmp_path):
    result = _run(_encryption_harness(tmp_path, fail_waits=1) + "ensure_docker_mariadb_encryption || echo rc=$?")
    assert "rc=1" in result.stdout
    assert (tmp_path / "mariadb-encryption.cnf").read_text() == "# SMS Gate encryption at rest is off.\n"
    assert (tmp_path / "calls").read_text().splitlines() == [
        "compose restart --timeout 60 db",
        "compose restart --timeout 60 db",
    ]
    assert "did not start with encryption at rest" in result.stderr


def test_docker_encryption_is_applied_once_and_the_key_is_private(tmp_path):
    harness = _encryption_harness(tmp_path, fail_waits=0)
    result = _run(harness + "ensure_docker_mariadb_encryption; ensure_docker_mariadb_encryption")
    assert result.returncode == 0, result.stderr
    conf = (tmp_path / "mariadb-encryption.cnf").read_text()
    assert "plugin_load_add = file_key_management" in conf
    assert "file_key_management_filename = /etc/mysql/encryption/keyfile" in conf
    assert (tmp_path / "calls").read_text().splitlines() == ["compose restart --timeout 60 db"]
    keyfile = tmp_path / "mariadb-encryption" / "keyfile"
    assert re.fullmatch(r"1;[0-9a-f]{64}\n", keyfile.read_text())
    assert keyfile.stat().st_mode & 0o777 == 0o400
    assert keyfile.read_text().strip() not in result.stdout + result.stderr


def test_docker_encryption_leaves_operator_managed_key_management_alone(tmp_path):
    result = _run(_encryption_harness(tmp_path, fail_waits=0, active="1") + "ensure_docker_mariadb_encryption")
    assert result.returncode == 0, result.stderr
    assert not (tmp_path / "calls").exists()
    assert not (tmp_path / "mariadb-encryption" / "keyfile").exists()
    assert "plugin_load_add" not in (tmp_path / "mariadb-encryption.cnf").read_text()


def test_sms_gate_table_encryption_validates_names(tmp_path):
    result = _run(
        _sms_gate_prelude(tmp_path)
        + "mariadb_encryption_active() { echo 1; }\n"
        f'sms_gate_db_query() {{ cat >/dev/null; printf "messages\\nbad name;x\\ndevices\\n"; }}\n'
        f'sms_gate_db_sql() {{ cat > "{tmp_path}/alter"; }}\n'
        "encrypt_docker_sms_gate_tables"
    )
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "alter").read_text().splitlines() == [
        "ALTER TABLE `sms_gate`.`messages` ENCRYPTED=YES;",
        "ALTER TABLE `sms_gate`.`devices` ENCRYPTED=YES;",
    ]
    assert "unexpected name" in result.stderr


def test_sms_gate_failure_does_not_block_the_deploy(tmp_path):
    (tmp_path / "myportal.env").write_text("")
    result = _run(_sms_gate_prelude(tmp_path) + "compose() { return 1; }\nensure_local_sms_gate; echo continued")
    assert result.returncode == 0
    assert result.stdout.strip() == "continued"
    assert "SMS Gate did not start" in result.stderr


def test_external_sms_gate_is_never_started(tmp_path):
    (tmp_path / "myportal.env").write_text("SMS_GATE_URL=https://sms.example.com\n")
    result = _run(_sms_gate_prelude(tmp_path) + "compose() { exit 99; }\nensure_local_sms_gate")
    assert result.returncode == 0, result.stderr


def test_deploy_starts_sms_gate_before_the_new_slot(tmp_path):
    result = _run(_deploy_harness(tmp_path, ready=True) + "deploy_release img:v2 v2")
    assert result.returncode == 0, result.stderr
    calls = (tmp_path / "calls").read_text(encoding="utf-8").splitlines()
    assert calls.index("compose up -d --pull missing --wait sms-gate sms-gate-worker sms-gate-dashboard") < calls.index(
        "compose up -d --no-deps --force-recreate app_green"
    )


def test_upgrade_on_current_release_sets_up_sms_gate_once(tmp_path):
    harness = _upgrade_harness(tmp_path, installed="v1", latest="v1", published=True)
    (tmp_path / "myportal.env").write_text("REDIS_URL=redis://redis:6379/0\nGITEA_API_TOKEN=x\n")
    result = _run(harness + 'deploy_release() { echo "deploy $2"; }\ncmd_upgrade --yes')
    assert result.returncode == 0, result.stderr
    assert "deploy v1" in result.stdout
    (tmp_path / "myportal.env").write_text("REDIS_URL=redis://redis:6379/0\nGITEA_API_TOKEN=x\nSMS_GATE_URL=http://sms-gate:3000\n")
    (tmp_path / "sms-gate-phone.txt").unlink()
    result = _run(harness + 'deploy_release() { echo "deploy $2"; }\ncmd_upgrade --yes')
    assert "deploy v1" in result.stdout  # no phone setup file yet: the first start is retried
    (tmp_path / "sms-gate-phone.txt").write_text("done\n")
    result = _run(harness + 'deploy_release() { echo "deploy $2"; }\ncmd_upgrade --yes')
    assert "deploy v1" not in result.stdout


def test_proxy_serves_only_the_sms_gate_phone_api(tmp_path):
    proxy_dir = tmp_path / "proxy"
    result = _run(f'APP_ENV="{tmp_path}/none"; PROXY_DIR="{proxy_dir}"; write_proxy_config blue')
    assert result.returncode == 0, result.stderr
    config = (proxy_dir / "myportal.conf").read_text(encoding="utf-8")
    assert "location ^~ /sms-gate/api/mobile/v1/ {" in config
    block = config.split("location ^~ /sms-gate/api/mobile/v1/ {", 1)[1].split("}", 1)[0]
    assert "rewrite ^/sms-gate(/.*)$ $1 break;" in block
    assert "set $myportal_sms_gate sms-gate:3000;" in block
    assert "proxy_pass http://$myportal_sms_gate;" in block
    assert "proxy_read_timeout 3600s;" in block
    rest = config.split("location ^~ /sms-gate/ {", 1)[1].split("}", 1)[0]
    assert "return 404;" in rest


def test_phone_file_is_private_and_secrets_are_not_printed(tmp_path):
    (tmp_path / "myportal.env").write_text("PORTAL_URL=https://portal.example.com\nREDIS_URL=redis://redis:6379/0\n")
    (tmp_path / ".env").write_text("")
    harness = (
        _sms_gate_prelude(tmp_path)
        + "ensure_sms_gate_settings\n"
        + 'compose() { cat >/dev/null 2>&1 || true; }\nwait_for_container_health() { :; }\n'
        + "mariadb_encryption_active() { echo 1; }\nrestart_db_and_wait() { :; }\n"
        + "hostname() { echo box; }\nensure_local_sms_gate"
    )
    result = _run(harness)
    assert result.returncode == 0, result.stderr
    phone = tmp_path / "sms-gate-phone.txt"
    assert phone.stat().st_mode & 0o777 == 0o600
    values = dict(line.split("=", 1) for line in phone.read_text().splitlines())
    assert values["server_address"] == "https://portal.example.com/sms-gate/api/mobile/v1"
    assert values["dashboard"].startswith("ssh -L 3102:127.0.0.1:3102 box")
    token = _setting(tmp_path / "sms-gate.env", "GATEWAY__PRIVATE_TOKEN")
    passphrase = _setting(tmp_path / "myportal.env", "SMS_GATE_E2E_PASSPHRASE")
    assert values["private_token"] == token and values["encryption_passphrase"] == passphrase
    signing = _setting(tmp_path / "myportal.env", "SMS_GATE_WEBHOOK_SIGNING_KEY")
    assert signing and values["webhook_signing_key"] == signing
    output = result.stdout + result.stderr
    assert token not in output and passphrase not in output and signing not in output
    password = _setting(tmp_path / "sms-gate.env", "DATABASE__PASSWORD")
    assert password not in output


@pytest.mark.parametrize("portal", ["", "https://localhost:8000", "http://127.0.0.1:8080", "https://[::1]"])
def test_docker_placeholder_portal_url_stores_no_public_url(tmp_path, portal):
    app_env = tmp_path / "myportal.env"
    app_env.write_text(f"PORTAL_URL={portal}\n")
    (tmp_path / ".env").write_text("")
    result = _run(_sms_gate_prelude(tmp_path) + "hostname() { echo box; }\nensure_sms_gate_settings")
    assert result.returncode == 0, result.stderr
    assert _setting(app_env, "SMS_GATE_PUBLIC_URL") is None
    assert "PORTAL_URL is empty or names this machine" in result.stderr
    phone = _run(_sms_gate_prelude(tmp_path) + "hostname() { echo box; }\nwrite_sms_gate_phone_file")
    assert phone.returncode == 0, phone.stderr
    lines = (tmp_path / "sms-gate-phone.txt").read_text().splitlines()
    assert "server_address=not known yet: set PORTAL_URL to the public https address of MyPortal, then upgrade again" in lines


def test_docker_public_url_and_phone_file_follow_portal_url(tmp_path):
    app_env = tmp_path / "myportal.env"
    app_env.write_text("PORTAL_URL=https://old.example.com\n")
    (tmp_path / ".env").write_text("")
    steps = _sms_gate_prelude(tmp_path) + "hostname() { echo box; }\nensure_sms_gate_settings && write_sms_gate_phone_file"
    assert _run(steps).returncode == 0
    assert _setting(app_env, "SMS_GATE_PUBLIC_URL") == "https://old.example.com/sms-gate"
    app_env.write_text(app_env.read_text().replace("https://old.example.com\n", "https://new.example.com\n", 1))
    result = _run(steps)
    assert result.returncode == 0, result.stderr
    assert _setting(app_env, "SMS_GATE_PUBLIC_URL") == "https://new.example.com/sms-gate"
    phone = dict(line.split("=", 1) for line in (tmp_path / "sms-gate-phone.txt").read_text().splitlines())
    assert phone["server_address"] == "https://new.example.com/sms-gate/api/mobile/v1"


def test_docker_operator_public_url_is_kept_and_localhost_is_replaced(tmp_path):
    app_env = tmp_path / "myportal.env"
    (tmp_path / ".env").write_text("")
    app_env.write_text("PORTAL_URL=https://portal.example.com\nSMS_GATE_PUBLIC_URL=https://sms.example.com/sms-gate\n")
    assert _run(_sms_gate_prelude(tmp_path) + "ensure_sms_gate_settings").returncode == 0
    assert _setting(app_env, "SMS_GATE_PUBLIC_URL") == "https://sms.example.com/sms-gate"
    app_env.write_text("PORTAL_URL=https://portal.example.com\nSMS_GATE_PUBLIC_URL=http://localhost:8080/sms-gate\n")
    assert _run(_sms_gate_prelude(tmp_path) + "ensure_sms_gate_settings").returncode == 0
    assert _setting(app_env, "SMS_GATE_PUBLIC_URL") == "https://portal.example.com/sms-gate"


def test_docker_second_run_after_a_failed_restart_does_not_restart_the_db(tmp_path):
    first = _run(_encryption_harness(tmp_path, fail_waits=1) + "ensure_docker_mariadb_encryption || echo rc=$?")
    assert "rc=1" in first.stdout
    marker = tmp_path / "mariadb-encryption" / "DISABLED-after-failed-restart"
    assert marker.exists()
    assert str(marker) in first.stderr and "delete it to retry" in first.stderr
    (tmp_path / "calls").unlink()
    second = _run(_encryption_harness(tmp_path, fail_waits=0) + "ensure_docker_mariadb_encryption")
    assert second.returncode == 0, second.stderr
    assert not (tmp_path / "calls").exists()
    assert (tmp_path / "mariadb-encryption.cnf").read_text() == "# SMS Gate encryption at rest is off.\n"
    assert str(marker) in second.stderr and "delete that file" in second.stderr
    # The key directory stays read-only (0500); root, the operator, can delete
    # the marker regardless, so the test opens it only for that step.
    assert marker.parent.stat().st_mode & 0o777 == 0o500
    marker.parent.chmod(0o700)
    marker.unlink()
    marker.parent.chmod(0o500)
    third = _run(_encryption_harness(tmp_path, fail_waits=0) + "ensure_docker_mariadb_encryption")
    assert third.returncode == 0, third.stderr
    assert (tmp_path / "calls").read_text().splitlines() == ["compose restart --timeout 60 db"]


def test_docker_missing_keyfile_with_encryption_conf_is_not_replaced(tmp_path):
    harness = _encryption_harness(tmp_path, fail_waits=0)
    harness += 'sms_gate_encryption_conf > "$MARIADB_CONF_FILE"\n'
    result = _run(harness + "ensure_docker_mariadb_encryption || echo rc=$?")
    assert "rc=1" in result.stdout
    assert "No new key was created" in result.stderr
    assert not (tmp_path / "mariadb-encryption" / "keyfile").exists()
    assert not (tmp_path / "calls").exists()


@pytest.mark.parametrize("contents", ["", "garbage\n", "1;abc\n"])
def test_docker_invalid_existing_keyfile_is_not_used(tmp_path, contents):
    keydir = tmp_path / "mariadb-encryption"
    keydir.mkdir()
    (keydir / "keyfile").write_text(contents)
    result = _run(_encryption_harness(tmp_path, fail_waits=0) + "ensure_docker_mariadb_encryption || echo rc=$?")
    assert "rc=1" in result.stdout
    assert "not a MariaDB key file" in result.stderr
    assert not (tmp_path / "calls").exists()
    assert "plugin_load_add" not in (tmp_path / "mariadb-encryption.cnf").read_text()
    assert (keydir / "keyfile").read_text() == contents


def test_changed_portal_url_makes_the_upgrade_reapply_sms_gate(tmp_path):
    app_env = tmp_path / "myportal.env"
    project_env = tmp_path / ".env"
    phone = tmp_path / "sms-gate-phone.txt"
    phone.write_text("done\n")
    project_env.write_text("SMS_GATE_PUBLIC_URL_WRITTEN=https://old.example.com/sms-gate\n")
    prelude = f'APP_ENV="{app_env}"; PROJECT_ENV="{project_env}"; SMS_GATE_PHONE_FILE="{phone}"\n'
    base = "SMS_GATE_URL=http://sms-gate:3000\nSMS_GATE_PUBLIC_URL=https://old.example.com/sms-gate\n"
    app_env.write_text(base + "PORTAL_URL=https://old.example.com\n")
    assert _run(prelude + "sms_gate_needs_setup").returncode != 0
    app_env.write_text(base + "PORTAL_URL=https://new.example.com\n")
    assert _run(prelude + "sms_gate_needs_setup").returncode == 0
    app_env.write_text(base.replace("old.example.com", "sms.example.com") + "PORTAL_URL=https://new.example.com\n")
    assert _run(prelude + "sms_gate_needs_setup").returncode != 0
    app_env.write_text(base + "PORTAL_URL=https://localhost:8000\n")
    assert _run(prelude + "sms_gate_needs_setup").returncode != 0
