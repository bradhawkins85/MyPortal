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
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.cross_company import personas
from tests.cross_company.server import HOST, new_database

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
    with new_database(tmp_path) as run:

        def start(persona: str, part: str) -> dict[str, Any]:
            report = tmp_path / "report.json"
            run("-m", "tests.cross_company.probe", persona, str(report), part)
            result = json.loads(report.read_text())
            # Shown with a failure: a route that crashed was not really tested.
            print(json.dumps({key: result[key] for key in ("statuses", "errors", "seconds")}, indent=1))
            return result

        yield start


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
