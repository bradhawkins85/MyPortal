"""SMTP TLS reports (TLS-RPT, RFC 8460): parsing, routing, storage and display."""
import asyncio
import copy
import gzip
import io
import json
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.features.dmarc import routes
from app.repositories import dmarc as repo
from app.services import dmarc
from app.services.dmarc import DmarcInputError, IngestionLimits, parse_tls_report

ROOT = Path(__file__).resolve().parent.parent
TLS_JSON = (ROOT / "tests/fixtures/dmarc/tls-report.json").read_bytes()
DMARC_XML = (ROOT / "tests/fixtures/dmarc/valid.xml").read_bytes()
FILENAME = "company-x.example!example.com!1796083200!1796169599!001.json.gz"


def _report(**changes) -> dict:
    report = json.loads(TLS_JSON)
    report.update(changes)
    return report


def _encode(report: object) -> bytes:
    return json.dumps(report).encode()


def test_parses_the_rfc_example():
    report = parse_tls_report(TLS_JSON)

    assert report["reporter"] == "Company-X"
    assert report["date_begin"] == datetime(2026, 12, 1, tzinfo=timezone.utc)
    assert report["date_end"] == datetime(2026, 12, 1, 23, 59, 59, tzinfo=timezone.utc)
    policy = report["policies"][0]
    assert policy["domain"] == "example.com"
    assert (policy["policy_type"], policy["policy_mode"]) == ("sts", "testing")
    assert (policy["successful_sessions"], policy["failed_sessions"]) == (5326, 303)
    assert [item["result_type"] for item in policy["failures"]] == [
        "certificate-expired", "starttls-not-supported", "validation-failure",
    ]
    assert policy["failures"][1]["receiving_ip"] == "203.0.113.56"
    assert policy["failures"][2]["failure_reason_code"] == "X509_V_ERR_PROXY_PATH_LENGTH_EXCEEDED"


def test_parses_report_without_a_policy_or_failures_and_converts_offsets():
    report = _report(**{
        "date-range": {
            "start-datetime": "2026-12-01T10:00:00+10:00",
            "end-datetime": "2026-12-02T09:59:59+10:00",
        },
        "policies": [{
            "policy": {"policy-type": "no-policy-found", "policy-domain": "example.com."},
            "summary": {"total-successful-session-count": 4, "total-failure-session-count": 0},
        }],
    })
    parsed = parse_tls_report(b"\xef\xbb\xbf" + _encode(report))

    assert parsed["date_begin"] == datetime(2026, 12, 1, tzinfo=timezone.utc)
    assert parsed["policies"][0]["domain"] == "example.com"
    assert parsed["policies"][0]["policy_mode"] is None
    assert parsed["policies"][0]["failures"] == []


def _with_count(value: object) -> bytes:
    report = _report()
    report["policies"][0]["summary"]["total-failure-session-count"] = value
    return _encode(report)


@pytest.mark.parametrize("data", [
    b"{",
    b"[]",
    b"\xff\xfe{",
    b'{"a":' + b"[" * 200_000,
    _encode(_report(policies=[])),
    _encode(_report(policies={"policy": {}})),
    _encode(_report(policies=["sts"])),
    _encode(_report(**{"report-id": None})),
    _encode(_report(**{"organization-name": {"name": "x"}})),
    _encode(_report(**{"date-range": {"start-datetime": "yesterday", "end-datetime": "today"}})),
    _with_count(-1),
    _with_count(True),
    _with_count(1.5),
    _with_count(2**63),
    _with_count("many"),
    _with_count(None),
])
def test_malformed_reports_are_rejected(data):
    with pytest.raises(DmarcInputError):
        parse_tls_report(data)


def test_record_and_size_limits_apply():
    with pytest.raises(DmarcInputError, match="Record count"):
        parse_tls_report(TLS_JSON, IngestionLimits(records=3))
    with pytest.raises(DmarcInputError, match="exceeds limit"):
        parse_tls_report(TLS_JSON, IngestionLimits(expanded_bytes=100))


def test_unpacks_json_gzip_and_zip():
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("report.json", TLS_JSON)
    for name, payload in (
        ("report.json", TLS_JSON),
        (FILENAME, gzip.compress(TLS_JSON)),
        ("report.zip", stream.getvalue()),
    ):
        assert dmarc.unpack_attachment(name, payload)[0][1] == TLS_JSON


def test_tls_and_dmarc_reports_are_told_apart_by_content():
    assert dmarc.is_tls_report(b"\xef\xbb\xbf \r\n" + TLS_JSON)
    assert not dmarc.is_tls_report(DMARC_XML)
    assert not dmarc.is_tls_report(b"")


@pytest.fixture
def ingest(monkeypatch):
    """Run ``ingest_attachment`` with the database replaced by recorders."""
    mocks = {
        "create_import": AsyncMock(return_value=31),
        "mark_import": AsyncMock(),
        "save_report": AsyncMock(return_value=1),
        "save_tls_report": AsyncMock(side_effect=lambda company_id, *_: company_id * 10),
        "set_import_company": AsyncMock(),
        "company_by_code": AsyncMock(return_value=None),
    }
    for name, mock in mocks.items():
        monkeypatch.setattr(repo, name, mock)
    companies = {"example.com": {"id": 7}, "other.example": {"id": 8}}
    monkeypatch.setattr(
        "app.repositories.companies.get_company_by_email_domain",
        AsyncMock(side_effect=companies.get),
    )

    def run(payload: bytes, filename: str = FILENAME, company_id: int | None = None):
        created = asyncio.run(dmarc.ingest_attachment(
            recipient="reports@example.net", message_id="msg-1", filename=filename,
            payload=payload, received_at=datetime.now(timezone.utc), company_id=company_id,
        ))
        return created, mocks

    return run


def test_ingest_files_a_tls_report_under_the_domain_owner(ingest):
    created, mocks = ingest(gzip.compress(TLS_JSON))

    assert created == [70]
    company_id, import_id, report = mocks["save_tls_report"].await_args.args
    assert (company_id, import_id) == (7, 31)
    assert report["policies"][0]["domain"] == "example.com"
    mocks["save_report"].assert_not_awaited()
    mocks["set_import_company"].assert_awaited_once_with(31, 7)
    assert mocks["mark_import"].await_args.args[1] == "processed"


def test_ingest_never_mixes_companies_from_one_report(ingest):
    report = _report()
    other = copy.deepcopy(report["policies"][0])
    other["policy"]["policy-domain"] = "mail.other.example"
    report["policies"].append(other)

    created, mocks = ingest(gzip.compress(_encode(report)))

    assert created == [70, 80]
    saved = {
        call.args[0]: [policy["domain"] for policy in call.args[2]["policies"]]
        for call in mocks["save_tls_report"].await_args_list
    }
    assert saved == {7: ["example.com"], 8: ["mail.other.example"]}
    mocks["set_import_company"].assert_awaited_once_with(31, None)


def test_ingest_saves_nothing_when_a_domain_is_unknown(ingest):
    report = _report()
    other = copy.deepcopy(report["policies"][0])
    other["policy"]["policy-domain"] = "stranger.test"
    report["policies"].append(other)

    created, mocks = ingest(gzip.compress(_encode(report)))

    assert created == []
    mocks["save_tls_report"].assert_not_awaited()
    assert mocks["mark_import"].await_args.args[1:3] == (
        "quarantined", "Policy domain could not be assigned",
    )


def test_ingest_quarantines_malformed_json(ingest):
    created, mocks = ingest(b'{"report-id": ', "report.json")
    assert created == []
    assert mocks["mark_import"].await_args.args[1] == "quarantined"


def test_ingest_still_files_dmarc_reports(ingest):
    _, mocks = ingest(gzip.compress(DMARC_XML), "report.xml.gz")
    mocks["save_report"].assert_awaited_once()
    mocks["save_tls_report"].assert_not_awaited()


def test_save_replaces_a_resent_report_within_the_company(monkeypatch):
    execute = AsyncMock()
    insert = AsyncMock(side_effect=[50, 60])
    monkeypatch.setattr(repo.db, "execute", execute)
    monkeypatch.setattr(repo.db, "execute_returning_lastrowid", insert)

    assert asyncio.run(repo.save_tls_report(7, 31, parse_tls_report(TLS_JSON))) == 50

    delete_sql, delete_params = execute.await_args_list[0].args
    assert delete_sql.startswith("DELETE FROM tls_rpt_reports WHERE company_id=?")
    assert delete_params == (7, "Company-X", "5065427c-23d3-47ca-b6e0-946ea0e8c4be")
    assert insert.await_args_list[0].args[1][4] == datetime(2026, 12, 1)
    assert insert.await_args_list[1].args[1][0] == 50
    assert [call.args[1][0] for call in execute.await_args_list[1:]] == [60, 60, 60]
    for call in [*execute.await_args_list, *insert.await_args_list]:
        assert call.args[0].count("?") == len(call.args[1])


@pytest.mark.parametrize("query", [
    lambda start, end: repo.tls_overview(7, start, end, "example.com"),
    lambda start, end: repo.tls_policy_domains(7, start, end),
    lambda start, end: repo.tls_organization_summary(7, start, end, "example.com"),
    lambda start, end: repo.tls_failure_summary(7, start, end, "example.com"),
    lambda start, end: repo.list_tls_failures(7, start=start, end=end, policy_domain="example.com"),
])
def test_queries_are_company_scoped_and_bound(monkeypatch, query):
    fetch = AsyncMock(return_value=[])
    monkeypatch.setattr(repo.db, "fetch_all", fetch)
    monkeypatch.setattr(repo.db, "fetch_one", fetch)
    start, end = datetime(2026, 12, 1), datetime(2026, 12, 31)

    asyncio.run(query(start, end))

    sql, params = fetch.await_args.args
    assert "r.company_id=?" in sql
    assert params[:3] == (7, end, start)
    assert sql.count("?") == len(params)


def test_secure_rate_handles_no_connections():
    assert repo._with_secure_rate({"successful_sessions": 3, "failed_sessions": 1})["secure_rate"] == 75.0
    assert repo._with_secure_rate({})["secure_rate"] is None


def test_labels_are_plain_language():
    assert dmarc.tls_failure_reason("certificate-expired") == "The certificate has expired"
    assert dmarc.tls_failure_reason("new-thing-failed") == "New thing failed"
    assert dmarc.tls_policy_label("sts", "enforce") == "MTA-STS, enforced"
    assert dmarc.tls_policy_label("sts") == "MTA-STS"
    assert dmarc.tls_policy_label("tlsa") == "DANE"
    assert dmarc.tls_policy_label("no-policy-found") == "No policy published"


def test_reporting_destinations_include_a_tls_rpt_record():
    result = routes._reporting_destinations(["a@example.com", "b@example.com"])
    assert result["rua"] == "mailto:a@example.com,mailto:b@example.com"
    assert result["tls_rpt_record"] == "v=TLSRPTv1; rua=mailto:a@example.com,mailto:b@example.com"


def test_failures_endpoint_checks_access_and_pages(monkeypatch):
    context = AsyncMock(return_value=({"id": 1}, 7))
    failures = AsyncMock(return_value=[])
    monkeypatch.setattr(routes, "_context", context)
    monkeypatch.setattr(routes.repo, "list_tls_failures", failures)

    result = asyncio.run(routes.tls_failures(
        object(), start=None, end=None, page=3, per_page=20, policy_domain="example.com"
    ))

    context.assert_awaited_once()
    assert failures.await_args.args == (7,)
    assert (failures.await_args.kwargs["limit"], failures.await_args.kwargs["offset"]) == (20, 40)
    assert result == {"items": [], "page": 3, "per_page": 20}


def test_migration_creates_the_tls_report_tables():
    sql = (ROOT / "migrations/685_tls_rpt_reports.sql").read_text(encoding="utf-8")
    assert "-- phase: expand" in sql
    for table in ("tls_rpt_reports", "tls_rpt_policies", "tls_rpt_failures"):
        assert f"CREATE TABLE IF NOT EXISTS {table}" in sql
    assert "CREATE INDEX idx" not in sql
    assert "ON tls_rpt_reports (company_id, reporter, report_id)" in sql
