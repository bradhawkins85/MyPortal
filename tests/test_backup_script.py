"""Tests for scripts/backup.sh: syntax, argument parsing, dry-run, and rotation logic."""
import os
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKUP_SCRIPT = ROOT / "scripts" / "backup.sh"
UPGRADE_SCRIPT = ROOT / "scripts" / "upgrade.sh"


def _run_backup(args: list[str], env_overrides: dict | None = None) -> subprocess.CompletedProcess:
    """Run backup.sh with a controlled environment."""
    env = {**os.environ}
    # Clear DB_* vars so the script reads from the env file, not the system
    # environment (which may have stale values from the developer's setup).
    for key in ("DB_HOST", "DB_PORT", "DB_USER", "DB_PASSWORD", "DB_NAME"):
        env.pop(key, None)
        env.pop("EVENT_LOG_" + key, None)
        env.pop("STATS_" + key, None)
    env.pop("EVENT_LOG_DB_BACKUP", None)
    env.pop("STATS_DB_BACKUP", None)
    env.pop("SKIP_FILES_BACKUP", None)
    env.pop("SKIP_GITEA_BACKUP", None)
    if env_overrides:
        env.update(env_overrides)
    return subprocess.run(
        ["bash", str(BACKUP_SCRIPT)] + args,
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )


def _make_env_file(path: Path, **kwargs) -> Path:
    """Write a minimal myportal.env file."""
    defaults = {
        "DB_HOST": "localhost",
        "DB_PORT": "3306",
        "DB_USER": "testuser",
        "DB_PASSWORD": "testpass",
        "DB_NAME": "testdb",
    }
    defaults.update(kwargs)
    lines = [f"{k}={v}" for k, v in defaults.items()]
    path.write_text("\n".join(lines) + "\n")
    return path


# ---------------------------------------------------------------------------
# Syntax and basic CLI
# ---------------------------------------------------------------------------

def test_backup_script_syntax():
    """The backup script must be valid bash."""
    result = subprocess.run(
        ["bash", "-n", str(BACKUP_SCRIPT)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, f"Syntax error: {result.stderr}"


def test_backup_script_help():
    """--help prints usage and exits 0."""
    result = _run_backup(["--help"])
    assert result.returncode == 0
    assert "backup" in result.stdout.lower()
    assert "--label" in result.stdout
    assert "--dry-run" in result.stdout
    assert "--restore" in result.stdout


def test_backup_script_rejects_unknown_option():
    """Unknown options must produce a non-zero exit."""
    result = _run_backup(["--bogus"])
    assert result.returncode != 0
    assert "unknown option" in result.stderr


def test_backup_script_rejects_conflicting_flags():
    """--db-only and --files-only are mutually exclusive."""
    result = _run_backup(["--db-only", "--files-only"])
    assert result.returncode != 0
    assert "mutually exclusive" in result.stderr


def test_backup_script_rejects_restore_with_db_only():
    """--restore cannot be combined with --db-only."""
    result = _run_backup(["--restore", "somefile.sql.gz", "--db-only"])
    assert result.returncode != 0
    assert "cannot be combined" in result.stderr


def test_backup_script_rejects_invalid_retention():
    """MYPORTAL_BACKUPS_TO_KEEP must be a positive integer."""
    result = _run_backup(
        ["--dry-run"],
        env_overrides={"MYPORTAL_BACKUPS_TO_KEEP": "abc"},
    )
    assert result.returncode != 0
    assert "positive integer" in result.stderr


# ---------------------------------------------------------------------------
# Dry-run mode
# ---------------------------------------------------------------------------

def test_backup_dry_run_creates_no_files(tmp_path):
    """--dry-run must not create the backup directory or any files."""
    env_file = _make_env_file(tmp_path / "myportal.env")
    backup_dir = tmp_path / "backups"
    shared_root = tmp_path / "shared"

    result = _run_backup(
        ["--dry-run", "--label", "test"],
        env_overrides={
            "MYPORTAL_ENV_FILE": str(env_file),
            "BACKUP_DIR": str(backup_dir),
            "MYPORTAL_SHARED_ROOT": str(shared_root),
        },
    )
    assert result.returncode == 0, result.stderr
    output = result.stdout + result.stderr
    assert "[dry-run]" in output
    # No backup directory should have been created
    assert not backup_dir.exists()


def test_backup_dry_run_reports_configuration(tmp_path):
    """--dry-run output must include the database and file configuration."""
    env_file = _make_env_file(
        tmp_path / "myportal.env",
        DB_HOST="db.example.com",
        DB_PORT="5432",
        DB_NAME="myportal_db",
    )
    result = _run_backup(
        ["--dry-run"],
        env_overrides={
            "MYPORTAL_ENV_FILE": str(env_file),
            "BACKUP_DIR": str(tmp_path / "backups"),
            "MYPORTAL_SHARED_ROOT": str(tmp_path / "shared"),
        },
    )
    assert result.returncode == 0, result.stderr
    output = result.stdout + result.stderr
    assert "db.example.com" in output
    assert "5432" in output
    assert "myportal_db" in output


def _event_log_dry_run(tmp_path, **settings):
    env_file = _make_env_file(
        tmp_path / "myportal.env",
        EVENT_LOG_DB_HOST="events.example.com",
        EVENT_LOG_DB_USER="events",
        EVENT_LOG_DB_PASSWORD="secret",
        EVENT_LOG_DB_NAME="myportal_eventlogs",
        **settings,
    )
    result = _run_backup(
        ["--dry-run", "--label", "test"],
        env_overrides={
            "MYPORTAL_ENV_FILE": str(env_file),
            "BACKUP_DIR": str(tmp_path / "backups"),
            "MYPORTAL_SHARED_ROOT": str(tmp_path / "shared"),
        },
    )
    assert result.returncode == 0, result.stderr
    return result.stdout + result.stderr


def test_event_log_database_is_left_out_by_default(tmp_path):
    output = _event_log_dry_run(tmp_path)
    assert "Event logs: not backed up" in output
    assert "myportal_eventlogs" not in output
    assert "eventlog-test-" not in output


def test_event_log_database_backed_up_when_enabled(tmp_path):
    output = _event_log_dry_run(tmp_path, EVENT_LOG_DB_BACKUP="true")
    assert "myportal_eventlogs@events.example.com:3306" in output
    assert "(back up: true)" in output
    assert "eventlog-test-" in output
    assert "secret" not in output


def test_event_log_backups_are_rotated(tmp_path):
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    for i in range(3):
        path = backup_dir / f"eventlog-old-2026010{i}T000000Z.sql.gz"
        path.write_bytes(b"x")
        os.utime(path, (time.time() - 1000 + i, time.time() - 1000 + i))
    env_file = _make_env_file(tmp_path / "myportal.env")
    result = _run_backup(
        ["--dry-run", "--files-only"],
        env_overrides={
            "MYPORTAL_ENV_FILE": str(env_file),
            "BACKUP_DIR": str(backup_dir),
            "MYPORTAL_SHARED_ROOT": str(tmp_path / "shared"),
            "MYPORTAL_BACKUPS_TO_KEEP": "1",
        },
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.count("Would delete") == 2
    assert "eventlog-old-20260100" in result.stdout and "eventlog-old-20260101" in result.stdout


def _stats_dry_run(tmp_path, **settings):
    env_file = _make_env_file(
        tmp_path / "myportal.env",
        STATS_DB_HOST="stats.example.com",
        STATS_DB_USER="stats",
        STATS_DB_PASSWORD="secret",
        STATS_DB_NAME="myportal_stats",
        **settings,
    )
    result = _run_backup(
        ["--dry-run", "--label", "test"],
        env_overrides={
            "MYPORTAL_ENV_FILE": str(env_file),
            "BACKUP_DIR": str(tmp_path / "backups"),
            "MYPORTAL_SHARED_ROOT": str(tmp_path / "shared"),
        },
    )
    assert result.returncode == 0, result.stderr
    return result.stdout + result.stderr


def test_stats_database_is_left_out_by_default(tmp_path):
    output = _stats_dry_run(tmp_path)
    assert "Stats:     not backed up" in output
    assert "myportal_stats" not in output and "stats-test-" not in output


def test_stats_database_backed_up_when_enabled(tmp_path):
    output = _stats_dry_run(tmp_path, STATS_DB_BACKUP="true")
    assert "myportal_stats@stats.example.com:3306" in output
    assert "(back up: true)" in output
    assert "stats-test-" in output
    assert "secret" not in output


# ---------------------------------------------------------------------------
# Rotation logic (dry-run)
# ---------------------------------------------------------------------------

def test_rotation_dry_run_identifies_old_files(tmp_path):
    """With keep=3 and 5 existing db backups, dry-run must flag 2 for deletion."""
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir(mode=0o700)
    shared_root = tmp_path / "shared"
    env_file = _make_env_file(tmp_path / "myportal.env")

    # Create 5 fake db backups with staggered modification times.
    now = time.time()
    for i in range(5):
        ts = now - (5 - i) * 3600  # oldest first
        f = backup_dir / f"db-test-2026010{i + 1}T000000Z.sql.gz"
        f.write_text(f"fake backup {i}")
        os.utime(f, (ts, ts))

    result = _run_backup(
        ["--dry-run", "--db-only", "--label", "test"],
        env_overrides={
            "MYPORTAL_ENV_FILE": str(env_file),
            "BACKUP_DIR": str(backup_dir),
            "MYPORTAL_BACKUPS_TO_KEEP": "3",
            "MYPORTAL_SHARED_ROOT": str(shared_root),
        },
    )
    assert result.returncode == 0, result.stderr
    output = result.stdout + result.stderr
    # 5 existing - 3 to keep = 2 to delete
    assert output.count("Would delete") == 2


def test_rotation_dry_run_no_deletion_under_limit(tmp_path):
    """With keep=10 and only 3 existing backups, nothing should be deleted."""
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir(mode=0o700)
    shared_root = tmp_path / "shared"
    env_file = _make_env_file(tmp_path / "myportal.env")

    now = time.time()
    for i in range(3):
        ts = now - (3 - i) * 3600
        f = backup_dir / f"db-test-2026010{i + 1}T000000Z.sql.gz"
        f.write_text(f"fake backup {i}")
        os.utime(f, (ts, ts))

    result = _run_backup(
        ["--dry-run", "--db-only", "--label", "test"],
        env_overrides={
            "MYPORTAL_ENV_FILE": str(env_file),
            "BACKUP_DIR": str(backup_dir),
            "MYPORTAL_BACKUPS_TO_KEEP": "10",
            "MYPORTAL_SHARED_ROOT": str(shared_root),
        },
    )
    assert result.returncode == 0, result.stderr
    assert "Would delete" not in result.stderr


# ---------------------------------------------------------------------------
# Upgrade script integration
# ---------------------------------------------------------------------------

def test_upgrade_script_has_pre_upgrade_backup():
    """upgrade.sh must call run_pre_upgrade_backup before run_migration_phase."""
    script = UPGRADE_SCRIPT.read_text()
    assert "run_pre_upgrade_backup" in script
    assert "SKIP_PRE_UPGRADE_BACKUP" in script
    # The backup must be called before the migration phase.
    backup_idx = script.index('run_pre_upgrade_backup "$RELEASE_DIR" || exit 1')
    migration_idx = script.index('run_migration_phase "$RELEASE_DIR"')
    assert backup_idx < migration_idx, (
        "Pre-upgrade backup must run before migrations."
    )


def _run_pre_upgrade_backup(tmp_path, pending_output: str, pending_status: int = 0):
    script = UPGRADE_SCRIPT.read_text()
    function = script[script.index("run_pre_upgrade_backup() {"):script.index("\nmigrate_update_cron_log()")]
    (tmp_path / "backup.sh").write_text('echo "backup $*" >> "$EVENTS"\n')
    harness = r'''
set -Eeuo pipefail
STEP_REPORT=""
record_step() { echo "step $*" >> "$EVENTS"; }
write_upgrade_status() { :; }
run_release_manage() {
  echo "manage $*" >> "$EVENTS"
  printf '%s\n' "$PENDING_OUTPUT"
  return "$PENDING_STATUS"
}
'''
    env = {
        **os.environ,
        "EVENTS": str(tmp_path / "events"),
        "PENDING_OUTPUT": pending_output,
        "PENDING_STATUS": str(pending_status),
        "SCRIPT_DIR": str(tmp_path),
        "SHARED_ROOT": str(tmp_path),
        "ENV_FILE": str(tmp_path / ".env"),
        "TARGET_REVISION": "abcdef1234567890",
    }
    env.pop("SKIP_PRE_UPGRADE_BACKUP", None)
    result = subprocess.run(
        ["bash", "-c", harness + function + '\nrun_pre_upgrade_backup /release\n'],
        capture_output=True, text=True, env=env,
    )
    events = (tmp_path / "events").read_text() if (tmp_path / "events").exists() else ""
    return result, events


def test_pre_upgrade_backup_skipped_without_pending_migrations(tmp_path):
    """A UI or code-only release leaves the database alone, so no backup."""
    result, events = _run_pre_upgrade_backup(tmp_path, "false")
    assert result.returncode == 0, result.stderr
    assert "manage /release migrations-pending" in events
    assert "backup --" not in events
    assert "step pre_upgrade_backup skipped no_pending_migrations" in events


def test_pre_upgrade_backup_runs_with_pending_migrations(tmp_path):
    result, events = _run_pre_upgrade_backup(tmp_path, "true")
    assert result.returncode == 0, result.stderr
    assert "backup --db-only --label before-abcdef123456" in events


def test_pre_upgrade_backup_runs_when_pending_check_fails(tmp_path):
    """If the migration check cannot answer, keep the safe default."""
    result, events = _run_pre_upgrade_backup(tmp_path, "false", pending_status=1)
    assert result.returncode == 0, result.stderr
    assert "backup --db-only" in events


def test_upgrade_script_installs_backup_timer():
    """upgrade.sh must install the backup timer during deployment."""
    script = UPGRADE_SCRIPT.read_text()
    assert "install_backup_timer" in script
    assert "myportal-backup.timer" in script


def test_upgrade_script_installs_backup_command():
    """upgrade.sh must install a stable myportal-backup command."""
    script = UPGRADE_SCRIPT.read_text()
    assert "install_backup_command" in script
    assert "myportal-backup" in script


def test_systemd_units_exist():
    """The systemd unit files must exist in the deploy directory."""
    service = ROOT / "deploy" / "systemd" / "myportal-backup.service"
    timer = ROOT / "deploy" / "systemd" / "myportal-backup.timer"
    assert service.exists(), "myportal-backup.service not found"
    assert timer.exists(), "myportal-backup.timer not found"
    assert "Type=oneshot" in service.read_text()
    assert "OnCalendar=daily" in timer.read_text()
    assert "Persistent=true" in timer.read_text()


def test_files_backup_includes_gitea_and_rotates_it(tmp_path):
    env_file = _make_env_file(tmp_path / "myportal.env")
    shared_root = tmp_path / "shared"
    (shared_root / "uploads").mkdir(parents=True)
    gitea_home = tmp_path / "gitea"
    (gitea_home / "data").mkdir(parents=True)
    (gitea_home / "data" / "gitea.db").write_text("db")
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    for index in range(3):
        old = backup_dir / f"gitea-old-{index}.tar.gz"
        old.write_text("old")
        os.utime(old, (time.time() - 1000 - index, time.time() - 1000 - index))

    result = _run_backup(
        ["--files-only", "--label", "test"],
        {
            "MYPORTAL_ENV_FILE": str(env_file),
            "BACKUP_DIR": str(backup_dir),
            "MYPORTAL_SHARED_ROOT": str(shared_root),
            "MYPORTAL_GITEA_HOME": str(gitea_home),
            "MYPORTAL_GITEA_CONFIG_DIR": str(tmp_path / "no-config"),
            "MYPORTAL_BACKUPS_TO_KEEP": "2",
        },
    )

    assert result.returncode == 0, result.stderr
    archives = sorted(backup_dir.glob("gitea-test-*.tar.gz"))
    assert len(archives) == 1 and archives[0].stat().st_mode & 0o777 == 0o600
    listing = subprocess.run(["tar", "-tzf", str(archives[0])], capture_output=True, text=True, check=True).stdout
    assert str(gitea_home / "data" / "gitea.db").lstrip("/") in listing
    assert len(list(backup_dir.glob("gitea-*"))) == 2


def test_files_backup_skips_gitea_when_absent(tmp_path):
    env_file = _make_env_file(tmp_path / "myportal.env")
    (tmp_path / "shared" / "uploads").mkdir(parents=True)
    backup_dir = tmp_path / "backups"
    result = _run_backup(
        ["--files-only"],
        {
            "MYPORTAL_ENV_FILE": str(env_file),
            "BACKUP_DIR": str(backup_dir),
            "MYPORTAL_SHARED_ROOT": str(tmp_path / "shared"),
            "MYPORTAL_GITEA_HOME": str(tmp_path / "missing"),
        },
    )
    assert result.returncode == 0, result.stderr
    assert not list(backup_dir.glob("gitea-*"))


def _files_backup_env(tmp_path: Path, **settings) -> tuple[dict, Path]:
    env_file = _make_env_file(tmp_path / "myportal.env", **settings)
    shared_root = tmp_path / "shared"
    (shared_root / "uploads").mkdir(parents=True)
    (shared_root / "uploads" / "logo.png").write_text("x")
    gitea_home = tmp_path / "gitea"
    (gitea_home / "data").mkdir(parents=True)
    backup_dir = tmp_path / "backups"
    return (
        {
            "MYPORTAL_ENV_FILE": str(env_file),
            "BACKUP_DIR": str(backup_dir),
            "MYPORTAL_SHARED_ROOT": str(shared_root),
            "MYPORTAL_GITEA_HOME": str(gitea_home),
            "MYPORTAL_GITEA_CONFIG_DIR": str(tmp_path / "no-config"),
        },
        backup_dir,
    )


def test_files_backup_skipped_when_configured_in_env_file(tmp_path):
    env, backup_dir = _files_backup_env(tmp_path, SKIP_FILES_BACKUP="true")
    result = _run_backup(["--files-only", "--label", "test"], env)
    assert result.returncode == 0, result.stderr
    assert "SKIP_FILES_BACKUP=true" in result.stdout
    assert not list(backup_dir.glob("files-*"))
    assert len(list(backup_dir.glob("gitea-test-*.tar.gz"))) == 1


def test_gitea_backup_skipped_when_configured_in_env_file(tmp_path):
    env, backup_dir = _files_backup_env(tmp_path, SKIP_GITEA_BACKUP="yes")
    result = _run_backup(["--files-only", "--label", "test"], env)
    assert result.returncode == 0, result.stderr
    assert "SKIP_GITEA_BACKUP=true" in result.stdout
    assert not list(backup_dir.glob("gitea-*"))
    assert len(list(backup_dir.glob("files-test-*.tar.gz"))) == 1


def test_files_and_gitea_backups_made_by_default(tmp_path):
    env, backup_dir = _files_backup_env(tmp_path, SKIP_FILES_BACKUP="false")
    result = _run_backup(["--files-only", "--label", "test"], env)
    assert result.returncode == 0, result.stderr
    assert len(list(backup_dir.glob("files-test-*.tar.gz"))) == 1
    assert len(list(backup_dir.glob("gitea-test-*.tar.gz"))) == 1
