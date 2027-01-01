"""A new, migrated MariaDB database for one test, and commands run against it."""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import pymysql

ROOT = Path(__file__).resolve().parents[2]
HOST = os.environ.get("CROSS_COMPANY_DB_HOST", "")
PORT = os.environ.get("CROSS_COMPANY_DB_PORT", "3306")
USER = os.environ.get("CROSS_COMPANY_DB_USER", "root")
PASSWORD = os.environ.get("CROSS_COMPANY_DB_PASSWORD", "")


@contextmanager
def new_database(tmp_path: Path) -> Iterator[Callable[..., None]]:
    """Yield ``run(*command)``, which runs Python in the repository on the new database."""
    name = f"cross_company_{uuid.uuid4().hex[:12]}"
    server = pymysql.connect(host=HOST, port=int(PORT), user=USER, password=PASSWORD, autocommit=True)
    with server.cursor() as cursor:
        # Each command ends without closing its connections, which is harmless
        # but fills the job's log with "Aborted connection" warnings.
        cursor.execute("SET GLOBAL log_warnings = 1")
        cursor.execute(f"CREATE DATABASE `{name}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
    environment = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "ENVIRONMENT": "test",
        "SESSION_SECRET": "cross-company-session-secret-0123456789",
        "TOTP_ENCRYPTION_KEY": "A" * 64,
        "VAULT_KEYS": f"tests:{'A' * 43}=",
        "VAULT_ACTIVE_KEY_ID": "tests",
        "DB_HOST": HOST,
        "DB_PORT": PORT,
        "DB_USER": USER,
        "DB_PASSWORD": PASSWORD,
        "DB_NAME": name,
        "PRIVACY_ERASURE_LEDGER_PATH": str(tmp_path / "erasures.jsonl"),
    }

    def run(*command: str) -> None:
        result = subprocess.run(
            [sys.executable, *command], cwd=ROOT, env=environment, capture_output=True, text=True, timeout=600,
        )
        assert result.returncode == 0, (result.stdout + result.stderr)[-4000:]

    try:
        run("manage.py", "migrate", "--target-release", "cross-company-tests", "--maintenance")
        yield run
    finally:
        with server.cursor() as cursor:
            cursor.execute(f"DROP DATABASE `{name}`")
        server.close()
