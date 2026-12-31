"""The DMARC report can be downloaded as a PDF that stays within the page."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import HTTPException
from jinja2 import Environment, FileSystemLoader, select_autoescape
from starlette.requests import Request

from app.core.local_time import register
from app.features.dmarc import routes

TEMPLATES = Path(__file__).resolve().parents[1] / "app" / "templates"
LONG_DOMAIN = "a" * 63 + "." + "b" * 63 + "." + "c" * 63 + ".example"
LONG_EMAIL = "x" * 988 + "@example.com"
HUGE = 987_654_321_012


def _env() -> Environment:
    env = Environment(loader=FileSystemLoader(TEMPLATES), autoescape=select_autoescape())
    register(env)
    return env


def _request() -> Request:
    return Request(
        {
            "type": "http", "method": "GET", "scheme": "https", "server": ("portal.example", 443),
            "path": "/dmarc/export.pdf", "query_string": b"", "headers": [],
        }
    )


def _tls_totals() -> dict:
    return {"reports": HUGE, "successful_sessions": HUGE, "failed_sessions": HUGE,
            "total_sessions": HUGE * 2, "secure_rate": 50.0}


@pytest.fixture
def report(monkeypatch):
    """A report whose every value is as long as the database allows."""
    metrics = {
        key: HUGE
        for key in (
            "total_messages", "dmarc_pass", "dkim_pass", "spf_pass", "disposition_none",
            "disposition_quarantine", "disposition_reject", "disposition_other", "forensic_reports",
            "forensic_with_reported_domain", "forensic_with_source_ip", "forensic_with_delivery_result",
            "forensic_with_authentication_results", "forensic_with_original_mail_from",
            "forensic_with_original_rcpt_to", "forensic_with_dkim_details",
        )
    }
    organization = {
        key: HUGE
        for key in ("volume", "compliant", "non_compliant", "spf_pass", "spf_fail", "dkim_pass", "dkim_fail",
                    "unauthenticated", "disposition_none", "disposition_quarantine", "disposition_reject",
                    "disposition_other")
    }
    results = {
        "policy_domains": [{"domain": LONG_DOMAIN, "adkim": "s", "aspf": None, "policy": "quarantine",
                            "subdomain_policy": None, "nonexistent_policy": None, "percentage": None}],
        "overview": metrics,
        "organization_summary": [
            {**organization, "organization": "O" * 255, "compliance_rate": 100.0} for _ in range(30)
        ],
        "message_counts_by_period": [
            {"date_begin": datetime(2026, 12, 3), "date_end": datetime(2026, 12, 3, 23, 59, 59), "messages": HUGE}
        ],
        "list_forensic_reports": [
            {"arrival_at": datetime(2026, 12, 1, 9, 30), "delivery_result": "reject" * 10,
             "reported_domain": LONG_DOMAIN, "original_mail_from": LONG_EMAIL, "original_rcpt_to": LONG_EMAIL,
             "source_ip": "2001:0db8:85a3:0000:0000:8a2e:0370:7334", "auth_failure": "f" * 255}
        ],
        "tls_overview": _tls_totals(),
        "tls_policy_domains": [
            {**_tls_totals(), "domain": LONG_DOMAIN, "policy_type": "sts", "policy_mode": "enforce"}
        ],
        "tls_organization_summary": [{**_tls_totals(), "organization": "T" * 255}],
        "tls_failure_summary": [
            {"result_type": "certificate-host-mismatch", "domain": LONG_DOMAIN,
             "receiving_mx_hostname": LONG_DOMAIN, "failed_sessions": HUGE, "reporters": 1,
             "last_reported_at": datetime(2026, 12, 2)}
        ],
    }
    for name, value in results.items():
        monkeypatch.setattr(routes.repo, name, AsyncMock(return_value=value))
    monkeypatch.setattr(
        routes, "_context_with_access",
        AsyncMock(return_value=({"id": 7, "company_id": 42}, 42, False)),
    )
    monkeypatch.setattr(
        routes.companies, "get_company_by_id", AsyncMock(return_value={"name": 'Acme "<b>' + "W" * 200})
    )
    monkeypatch.setattr(routes, "_main", lambda: SimpleNamespace(templates=SimpleNamespace(env=_env())))
    record = AsyncMock()
    monkeypatch.setattr(routes.audit, "record", record)
    return record


def _export(**params):
    return asyncio.run(routes.export_pdf(_request(), **params))


def _rendered_html(monkeypatch, **params) -> str:
    from app.services import pdf_rendering

    render = AsyncMock(return_value=b"%PDF-test")
    monkeypatch.setattr(pdf_rendering, "render_pdf", render)
    _export(**params)
    return render.await_args.args[0]


def test_export_downloads_a_pdf_and_is_audited(report):
    response = _export(start=date(2026, 12, 1), end=date(2026, 12, 30), policy_domain=LONG_DOMAIN)

    assert response.body.startswith(b"%PDF")
    assert response.media_type == "application/pdf"
    assert response.headers["cache-control"] == "no-store"
    disposition = response.headers["content-disposition"]
    assert disposition.startswith('attachment; filename="dmarc-Acme-b-W')
    assert disposition.endswith('-2026-12-01-to-2026-12-30.pdf"')
    assert report.await_args.kwargs["action"] == "dmarc.report.export"
    assert report.await_args.kwargs["entity_id"] == 42


def test_export_uses_the_filters_and_company_of_the_page(report, monkeypatch):
    html = _rendered_html(
        monkeypatch, start=date(2026, 12, 1), end=date(2026, 12, 30), policy_domain=LONG_DOMAIN
    )

    expected = (42, datetime(2026, 12, 1), datetime(2026, 12, 31), LONG_DOMAIN)
    for name in ("overview", "organization_summary", "tls_overview", "tls_failure_summary",
                 "message_counts_by_period"):
        assert getattr(routes.repo, name).await_args.args == expected
    assert "1 December 2026 to 30 December 2026" in html
    assert "&lt;b&gt;" in html and "<b>W" not in html
    for heading in ("Published policies", "Overview", "Emails per day", "Disposition statistics", "Forensic detail availability",
                    "Recent rejected or quarantined forensic reports", "Summary by organisation",
                    "Encrypted delivery (TLS reports)", "Why secure connections failed",
                    "TLS reports by organisation"):
        assert heading in html


def test_export_for_one_domain_leaves_out_the_policies_of_others(report, monkeypatch):
    policy = routes.repo.policy_domains.return_value[0]
    monkeypatch.setattr(
        routes.repo, "policy_domains",
        AsyncMock(return_value=[{**policy, "domain": "One.example"}, {**policy, "domain": "two.example"}]),
    )
    html = _rendered_html(monkeypatch, policy_domain="one.example")
    assert "One.example" in html and "two.example" not in html
    html = _rendered_html(monkeypatch)
    assert "One.example" in html and "two.example" in html


def test_export_refuses_unknown_domains_and_users_without_access(report, monkeypatch):
    with pytest.raises(HTTPException, match="Unknown policy domain"):
        _export(policy_domain="stranger.test")

    monkeypatch.setattr(
        routes, "_context_with_access", AsyncMock(side_effect=HTTPException(403, "DMARC permission required"))
    )
    with pytest.raises(HTTPException, match="DMARC permission required"):
        _export()
    report.assert_not_awaited()


def test_nothing_extends_past_the_width_of_the_page(report, monkeypatch):
    from weasyprint import HTML

    html = _rendered_html(monkeypatch, start=date(2026, 12, 1), end=date(2026, 12, 30))
    document = HTML(string=html).render()

    assert len(document.pages) > 1
    text = ""
    for number, page in enumerate(document.pages, start=1):
        box = page._page_box
        left, right = box.content_box_x(), box.content_box_x() + box.width
        # The first child is the document; the others are the page margins.
        for child in box.children[0].descendants():
            if not isinstance(getattr(child, "width", None), (int, float)):
                continue
            assert child.position_x >= left - 0.5, (number, child)
            assert child.position_x + child.width <= right + 0.5, (number, child)
            text += getattr(child, "text", "")
    # Long values are wrapped, not cut off.
    assert text.count("x") >= 2 * 988


def test_text_in_one_column_does_not_run_into_the_next(report, monkeypatch):
    from weasyprint import HTML
    from weasyprint.formatting_structure import boxes

    html = _rendered_html(monkeypatch)
    cells = 0
    for page in HTML(string=html).render().pages:
        for cell in page._page_box.descendants():
            if not isinstance(cell, boxes.TableCellBox):
                continue
            cells += 1
            edge = cell.border_box_x() + cell.border_width()
            for child in cell.descendants():
                if isinstance(child, boxes.TextBox):
                    assert child.position_x + child.width <= edge + 0.5, child.text
    assert cells > 100


def test_an_empty_report_still_renders(report, monkeypatch):
    for name in ("policy_domains", "organization_summary", "list_forensic_reports", "tls_policy_domains",
                 "tls_organization_summary", "tls_failure_summary", "message_counts_by_period"):
        monkeypatch.setattr(routes.repo, name, AsyncMock(return_value=[]))
    monkeypatch.setattr(routes.repo, "overview", AsyncMock(return_value={}))
    monkeypatch.setattr(routes.repo, "tls_overview", AsyncMock(return_value={"reports": 0}))

    html = _rendered_html(monkeypatch)
    assert "No DMARC reports were received in this date range." in html
    assert "No TLS reports were received in this date range." in html
    assert "Disposition statistics" not in html
    assert "Emails per day" not in html


def test_export_draws_a_bar_for_each_day_with_email(report, monkeypatch):
    period = routes.repo.message_counts_by_period.return_value[0]
    monkeypatch.setattr(
        routes.repo, "message_counts_by_period",
        AsyncMock(return_value=[
            {**period, "messages": 40},
            {"date_begin": datetime(2026, 12, 9), "date_end": datetime(2026, 12, 10), "messages": 10},
        ]),
    )
    html = _rendered_html(monkeypatch, start=date(2026, 12, 1), end=date(2026, 12, 30))
    assert html.count("<rect ") == 2
    assert "Busiest day: 3 December 2026, with 40 emails." in html


def _page_export_link(**filters) -> str:
    source = (TEMPLATES / "dmarc" / "index.html").read_text(encoding="utf-8")
    start = source.index("{% block header_actions %}")
    block = source[start: source.index("{% endblock %}", start) + len("{% endblock %}")]
    html = _env().from_string('{% from "macros/header.html" import page_header_actions %}' + block).render(**filters)
    assert "Export to PDF" in html
    return html.split('href="')[1].split('"')[0].replace("&amp;", "&")


def test_page_links_to_the_export_with_the_filters_in_use():
    assert _page_export_link(filter_start=None, filter_end=None, policy_domain=None) == "/dmarc/export.pdf"
    link = urlsplit(
        _page_export_link(filter_start=date(2026, 12, 1), filter_end=date(2026, 12, 30), policy_domain="a&b.example")
    )
    assert link.path == "/dmarc/export.pdf"
    assert parse_qs(link.query) == {
        "start": ["2026-12-01"], "end": ["2026-12-30"], "policy_domain": ["a&b.example"],
    }


def test_times_are_shown_in_the_portal_time_zone(monkeypatch):
    from zoneinfo import ZoneInfo

    monkeypatch.setattr(routes.business_hours, "resolve_zone", lambda name: ZoneInfo("Australia/Brisbane"))
    assert routes._portal_time(datetime(2026, 12, 1, 20, 5)) == "2 December 2026 06:05"
    assert routes._portal_time(datetime(2026, 12, 1, 20, 5, tzinfo=timezone.utc)) == "2 December 2026 06:05"
    assert routes._portal_day(datetime(2026, 12, 1, 20, 5)) == "2 December 2026"
    assert routes._portal_day(date(2026, 12, 1)) == "1 December 2026"
    assert routes._portal_time(None) == ""
