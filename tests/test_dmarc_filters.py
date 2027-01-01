"""The DMARC filter form sends every field, including those left blank."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient
from jinja2 import Environment, FileSystemLoader, select_autoescape

from app.core.local_time import register
from app.features.dmarc import routes

TEMPLATES = Path(__file__).resolve().parents[1] / "app" / "templates"
DOMAIN_FILTERED = (
    "overview", "organization_summary", "message_counts_by_period",
    "tls_overview", "tls_organization_summary", "tls_failure_summary",
)


@pytest.fixture
def client(monkeypatch):
    """Requests go through query parsing; only access, the database and rendering are replaced."""
    for name in ("overview", "tls_overview"):
        monkeypatch.setattr(routes.repo, name, AsyncMock(return_value={}))
    for name in (*DOMAIN_FILTERED, "list_forensic_reports", "tls_policy_domains", "list_tls_failures"):
        if name not in ("overview", "tls_overview"):
            monkeypatch.setattr(routes.repo, name, AsyncMock(return_value=[]))
    monkeypatch.setattr(routes.repo, "policy_domains", AsyncMock(return_value=[{"domain": "one.example"}]))
    monkeypatch.setattr(
        routes, "_context_with_access",
        AsyncMock(return_value=({"id": 7, "company_id": 42}, 42, False)),
    )
    render = AsyncMock(return_value=HTMLResponse("ok"))
    monkeypatch.setattr(routes, "_main", lambda: SimpleNamespace(_render_template=render))
    app = FastAPI()
    app.include_router(routes.router)
    test_client = TestClient(app)
    test_client.render = render
    return test_client


def test_dates_with_all_domains_selected_count_every_domain(client):
    response = client.get("/dmarc?start=2026-12-28&end=2027-01-01&policy_domain=")

    assert response.status_code == 200
    expected = (42, datetime(2026, 12, 28), datetime(2027, 1, 2), None)
    for name in DOMAIN_FILTERED:
        assert getattr(routes.repo, name).await_args.args == expected, name
    assert routes.repo.list_forensic_reports.await_args.kwargs["reported_domain"] is None


@pytest.mark.parametrize(
    ("query", "start", "end", "domain"),
    [
        ("start=&end=&policy_domain=", None, None, None),
        ("start=&end=&policy_domain=one.example", None, None, "one.example"),
        ("start=2026-12-28&end=&policy_domain=", date(2026, 12, 28), None, None),
        ("start=&end=2027-01-01&policy_domain=", None, date(2027, 1, 1), None),
    ],
)
def test_filters_left_blank_are_ignored(client, monkeypatch, query, start, end, domain):
    load = AsyncMock(return_value={})
    monkeypatch.setattr(routes, "_report", load)

    assert client.get(f"/dmarc?{query}").status_code == 200
    assert load.await_args.args == (42, start, end, domain)


@pytest.mark.parametrize(
    ("path", "name"),
    [
        ("overview", "overview"),
        ("organizations", "organization_summary"),
        ("tls-reports/overview", "tls_overview"),
        ("tls-reports/organizations", "tls_organization_summary"),
    ],
)
def test_api_treats_a_blank_domain_as_all_domains(client, path, name):
    assert client.get(f"/api/dmarc/{path}?policy_domain=").status_code == 200
    assert getattr(routes.repo, name).await_args.args[-1] is None


def test_api_lists_tls_failures_for_all_domains_when_blank(client):
    assert client.get("/api/dmarc/tls-reports/failures?policy_domain=").status_code == 200
    assert routes.repo.list_tls_failures.await_args.kwargs["policy_domain"] is None


def test_page_heading_ends_on_the_chosen_last_day():
    source = (TEMPLATES / "dmarc" / "index.html").read_text(encoding="utf-8")
    start = source.index('<span class="page-header-bar__meta">')
    env = Environment(loader=FileSystemLoader(TEMPLATES), autoescape=select_autoescape(default_for_string=True))
    register(env)
    heading = env.from_string(source[start: source.index("</div>", start)])
    dates = {"range_start": datetime(2026, 12, 28), "range_end": datetime(2027, 1, 2)}

    chosen = heading.render(**dates, filter_end=date(2027, 1, 1))
    assert "2027-01-01" in chosen and "2027-01-02" not in chosen
    assert "2027-01-02" in heading.render(**dates, filter_end=None)
