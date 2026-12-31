import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.features.dmarc import routes


def test_dmarc_context_allows_read_role_and_blocks_management(monkeypatch):
    user = {"id": 7, "company_id": 42, "is_super_admin": False}
    main = SimpleNamespace(
        _require_authenticated_user=AsyncMock(return_value=(user, None))
    )
    monkeypatch.setattr(routes, "_main", lambda: main)
    monkeypatch.setattr(
        routes.memberships,
        "get_user_company",
        AsyncMock(return_value={"menu_permissions": {"menu.dmarc": "read"}}),
    )

    assert asyncio.run(routes._context(SimpleNamespace())) == (user, 42)
    with pytest.raises(HTTPException, match="DMARC permission required") as error:
        asyncio.run(routes._context(SimpleNamespace(), "dmarc.manage"))

    assert error.value.status_code == 403


def test_dmarc_context_allows_write_role_to_manage(monkeypatch):
    user = {"id": 7, "company_id": 42, "is_super_admin": False}
    main = SimpleNamespace(
        _require_authenticated_user=AsyncMock(return_value=(user, None))
    )
    monkeypatch.setattr(routes, "_main", lambda: main)
    monkeypatch.setattr(
        routes.memberships,
        "get_user_company",
        AsyncMock(return_value={"menu_permissions": {"menu.dmarc": "write"}}),
    )

    assert asyncio.run(routes._context(SimpleNamespace(), "dmarc.manage")) == (user, 42)


TLS_FAILURE = {
    "result_type": "certificate-expired",
    "domain": "tls.example",
    "receiving_mx_hostname": "mx.tls.example",
    "failed_sessions": 2,
    "reporters": 1,
    "last_reported_at": None,
}


@pytest.fixture(autouse=True)
def tls_reports(monkeypatch):
    totals = {"reports": 1, "successful_sessions": 8, "failed_sessions": 2,
              "total_sessions": 10, "secure_rate": 80.0}
    results = {
        "tls_overview": totals,
        "tls_policy_domains": [
            {**totals, "domain": "tls.example", "policy_type": "sts", "policy_mode": "enforce"}
        ],
        "tls_organization_summary": [{**totals, "organization": "Receiver Inc"}],
        "tls_failure_summary": [TLS_FAILURE],
        "message_counts_by_period": [],
    }
    for name, value in results.items():
        monkeypatch.setattr(routes.repo, name, AsyncMock(return_value=value))


def test_dmarc_page_does_not_load_reporting_addresses(monkeypatch):
    user = {"id": 7, "company_id": 42, "is_super_admin": False}
    render = AsyncMock(return_value="response")
    forensic_reports = AsyncMock(return_value=[])
    monkeypatch.setattr(
        routes, "_context_with_access", AsyncMock(return_value=(user, 42, True))
    )
    monkeypatch.setattr(routes.repo, "policy_domains", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        routes.repo,
        "overview",
        AsyncMock(return_value={"total_messages": 0, "forensic_reports": 0}),
    )
    monkeypatch.setattr(
        routes.repo, "organization_summary", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(routes.repo, "list_forensic_reports", forensic_reports)
    reporting_addresses = AsyncMock(return_value=["dmarc@example.com"])
    monkeypatch.setattr(
        routes.dmarc, "company_reporting_addresses", reporting_addresses
    )
    monkeypatch.setattr(routes, "_main", lambda: SimpleNamespace(_render_template=render))

    assert asyncio.run(routes.page(SimpleNamespace())) == "response"
    reporting_addresses.assert_not_awaited()
    forensic_reports.assert_awaited_once()
    extra = render.await_args.kwargs["extra"]
    assert "can_manage_dmarc" not in extra
    assert "reporting_addresses" not in extra
    assert extra["forensic_failures"] == []


def test_dmarc_page_loads_rejected_or_quarantined_forensic_reports(monkeypatch):
    user = {"id": 7, "company_id": 42, "is_super_admin": False}
    render = AsyncMock(return_value="response")
    monkeypatch.setattr(
        routes, "_context_with_access", AsyncMock(return_value=(user, 42, True))
    )
    monkeypatch.setattr(
        routes.repo,
        "policy_domains",
        AsyncMock(return_value=[{"domain": "example.com"}]),
    )
    monkeypatch.setattr(
        routes.repo,
        "overview",
        AsyncMock(return_value={"total_messages": 0, "forensic_reports": 2}),
    )
    monkeypatch.setattr(
        routes.repo, "organization_summary", AsyncMock(return_value=[])
    )
    forensic_reports = AsyncMock(return_value=[{"original_mail_from": "sender@example.com"}])
    monkeypatch.setattr(routes.repo, "list_forensic_reports", forensic_reports)
    monkeypatch.setattr(routes, "_main", lambda: SimpleNamespace(_render_template=render))

    assert asyncio.run(routes.page(SimpleNamespace(), policy_domain="example.com")) == "response"
    forensic_reports.assert_awaited_once()
    assert forensic_reports.await_args.args == (42,)
    assert forensic_reports.await_args.kwargs["limit"] == 25
    assert forensic_reports.await_args.kwargs["reported_domain"] == "example.com"
    assert forensic_reports.await_args.kwargs["rejected_or_quarantined_only"] is True
    assert (
        render.await_args.kwargs["extra"]["forensic_failures"][0]["original_mail_from"]
        == "sender@example.com"
    )
    assert (
        render.await_args.kwargs["extra"]["forensic_failures"][0]["occurred_at_iso"]
        is None
    )


def test_dmarc_page_can_filter_to_a_domain_with_only_tls_reports(monkeypatch):
    render = AsyncMock(return_value="response")
    monkeypatch.setattr(
        routes, "_context_with_access", AsyncMock(return_value=({"id": 7}, 42, True))
    )
    monkeypatch.setattr(
        routes.repo, "policy_domains", AsyncMock(return_value=[{"domain": "Example.com"}])
    )
    monkeypatch.setattr(routes.repo, "overview", AsyncMock(return_value={}))
    monkeypatch.setattr(routes.repo, "organization_summary", AsyncMock(return_value=[]))
    monkeypatch.setattr(routes.repo, "list_forensic_reports", AsyncMock(return_value=[]))
    monkeypatch.setattr(routes, "_main", lambda: SimpleNamespace(_render_template=render))

    asyncio.run(routes.page(SimpleNamespace(), policy_domain="tls.example"))
    extra = render.await_args.kwargs["extra"]
    assert extra["filter_domains"] == ["example.com", "tls.example"]
    assert extra["tls_domains"][0]["policy_label"] == "MTA-STS, enforced"
    assert extra["tls_failures"][0]["reason"] == "The certificate has expired"
    assert routes.repo.tls_overview.await_args.args[3] == "tls.example"

    asyncio.run(routes.page(SimpleNamespace(), policy_domain="example.com"))
    assert render.await_args.kwargs["extra"]["tls_domains"] == []

    with pytest.raises(HTTPException, match="Unknown policy domain"):
        asyncio.run(routes.page(SimpleNamespace(), policy_domain="stranger.test"))


def test_dmarc_template_hides_removed_and_empty_sections():
    template = Path("app/templates/dmarc/index.html").read_text(encoding="utf-8")

    assert "Reporting addresses" not in template
    assert "Disposition statistics" in template
    assert "Forensic detail availability" in template
    assert "Recent rejected or quarantined forensic reports" in template
    assert (
        "{% if (metrics.total_messages or 0) > 0 or "
        "(metrics.forensic_reports or 0) > 0 %}"
    ) in template


def test_dmarc_range_rejects_more_than_one_year():
    from datetime import datetime, timezone

    with pytest.raises(HTTPException, match="no more than 366 days"):
        routes._range(
            datetime(2025, 1, 1, tzinfo=timezone.utc),
            datetime(2026, 1, 3, tzinfo=timezone.utc),
        )


def test_dmarc_range_returns_naive_utc_datetimes():
    """Regression test: _range must return naive UTC datetimes so the MySQL
    driver formats them as 'YYYY-MM-DD HH:MM:SS' without a '+00:00' suffix
    that would break DATETIME column comparisons."""
    from datetime import datetime, timezone

    start, end = routes._range(
        datetime(2025, 1, 1, tzinfo=timezone.utc),
        datetime(2025, 1, 16, tzinfo=timezone.utc),
    )

    assert start == datetime(2025, 1, 1)
    assert end == datetime(2025, 1, 16)
    assert start.tzinfo is None
    assert end.tzinfo is None
    # str() on a naive datetime must NOT include a timezone offset
    assert "+" not in str(start)
    assert "+" not in str(end)
