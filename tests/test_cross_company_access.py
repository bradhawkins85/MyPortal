"""No role or API key of one company may see or change another company's data.

Every route of the app, feature packs included, is sent requests for company
B's records by each kind of person in company A and by an API key limited to
company A. Nothing here lists tables, routes or permissions, so new ones are
covered as soon as they exist. ``tests/cross_company`` holds the parts.

It needs an empty MariaDB server that it may create databases on, so it is
skipped without one::

    CROSS_COMPANY_DB_HOST=127.0.0.1 CROSS_COMPANY_DB_USER=root \\
    CROSS_COMPANY_DB_PASSWORD=... pytest tests/test_cross_company_access.py -n 3
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pymysql
import pytest

from tests.cross_company import personas

ROOT = Path(__file__).resolve().parents[1]
HOST = os.environ.get("CROSS_COMPANY_DB_HOST", "")
PORT = os.environ.get("CROSS_COMPANY_DB_PORT", "3306")
USER = os.environ.get("CROSS_COMPANY_DB_USER", "root")
PASSWORD = os.environ.get("CROSS_COMPANY_DB_PASSWORD", "")

pytestmark = pytest.mark.skipif(not HOST, reason="needs a MariaDB server, see CROSS_COMPANY_DB_HOST")

# Routes that may cross companies, each with the reason. Anyone can use these
# without signing in, and the address itself is the secret that allows it.
MAY_SHOW: dict[str, str] = {}
MAY_CHANGE: dict[str, str] = {
    "GET /api/email-tracking/pixel/{tracking_id}.gif": "Recipients open the email's tracking image without signing in.",
}

RUNS = [
    *((name, part) for name in personas.NAMES if name != personas.API_KEY for part in ("1/2", "2/2")),
    (personas.API_KEY, "1/1"),
]


@pytest.fixture
def probe(tmp_path: Path) -> Iterator[Callable[[str, str], dict[str, Any]]]:
    """Run one persona in its own process on its own new database."""
    name = f"cross_company_{uuid.uuid4().hex[:12]}"
    server = pymysql.connect(host=HOST, port=int(PORT), user=USER, password=PASSWORD, autocommit=True)
    with server.cursor() as cursor:
        cursor.execute(f"CREATE DATABASE `{name}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
    environment = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "ENVIRONMENT": "test",
        "SESSION_SECRET": "cross-company-session-secret-0123456789",
        "TOTP_ENCRYPTION_KEY": "A" * 64,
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

    def start(persona: str, part: str) -> dict[str, Any]:
        report = tmp_path / "report.json"
        run("manage.py", "migrate", "--target-release", "cross-company-tests", "--maintenance")
        run("-m", "tests.cross_company.probe", persona, str(report), part)
        result = json.loads(report.read_text())
        # Shown with a failure: a route that crashed was not really tested.
        print(json.dumps({key: result[key] for key in ("statuses", "errors", "seconds")}, indent=1))
        return result

    try:
        yield start
    finally:
        with server.cursor() as cursor:
            cursor.execute(f"DROP DATABASE `{name}`")
        server.close()


@pytest.mark.timeout(900)
@pytest.mark.parametrize(("persona", "part"), RUNS)
def test_company_a_cannot_reach_company_b(
    probe: Callable[[str, str], dict[str, Any]], persona: str, part: str
) -> None:
    report = probe(persona, part)

    assert report["unfilled"] == [], "Company B has no row in these tables, so nothing checks them"
    assert report["routes"] > 2000
    assert report["own"], "The persona saw nothing of its own company either, so it proves nothing"
    shown = {route: found for route, found in report["shown"].items() if route not in MAY_SHOW}
    changed = {route: found for route, found in report["changed"].items() if route not in MAY_CHANGE}
    assert shown == {}, "These routes showed company B's data"
    assert changed == {}, "These routes changed company B's data"


@pytest.mark.timeout(900)
def test_the_probe_sees_company_b_when_it_is_allowed_to(probe: Callable[[str, str], dict[str, Any]]) -> None:
    """The control: a super admin is shown company B, so a clean run above means something."""
    report = probe(personas.SUPER_ADMIN, "1/2")

    assert len(report["shown"]) > 100
