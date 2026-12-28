"""Email domain security: DNS over HTTPS, the policy download, storage and the daily run."""

import asyncio
import ssl
from datetime import datetime, timedelta
from pathlib import Path

import dns.message
import dns.rcode
import dns.rrset
import httpx
import pytest

from app.core.database import Database
from app.repositories import email_security as repo
from app.services import email_security as service
from app.services.email_security import CompanyContext, Resolver
from app.services.email_security_rules import ABSENT, LOOKUP_ERROR, Answer, PolicyFetch

ROOT = Path(__file__).resolve().parent.parent
MX = "0 example-com.mail.protection.outlook.com."
REGISTRATION = {"status": "available", "statuses": ["active"], "expires_at": datetime(2099, 1, 1)}
POLICY = "version: STSv1\nmode: enforce\nmx: *.mail.protection.outlook.com\nmax_age: 604800\n"


@pytest.fixture(autouse=True)
def registration(monkeypatch):
    """No test asks a real registry."""
    async def lookup(domain):
        return dict(REGISTRATION)

    monkeypatch.setattr(service.website_monitoring, "lookup_domain_expiry", lookup)


class FakeDns:
    """Answers DNS-over-HTTPS requests from ``zone`` ((name, type) -> values).

    ``signed`` marks every answer as verified; ``bogus`` names only resolve
    with validation off.
    """

    def __init__(self, zone=None, *, rcode=None, broken_hosts=(), signed=False, bogus=()):
        self.zone, self.rcode, self.broken_hosts, self.asked = zone or {}, rcode, broken_hosts, []
        self.signed, self.bogus = signed, bogus

    def __call__(self, request):
        if request.url.host in self.broken_hosts:
            raise httpx.ConnectTimeout("timed out", request=request)
        query = dns.message.from_wire(request.content)
        question = query.question[0]
        name, kind = question.name.to_text().rstrip("."), dns.rdatatype.to_text(question.rdtype)
        self.asked.append((name, kind))
        response = dns.message.make_response(query)
        if self.signed and query.flags & dns.flags.AD:
            response.flags |= dns.flags.AD
        if name in self.bogus and not query.flags & dns.flags.CD:
            response.set_rcode(dns.rcode.SERVFAIL)
        elif self.rcode is not None:
            response.set_rcode(self.rcode)
        elif (name, "CNAME") in self.zone:
            target = self.zone[(name, "CNAME")]
            response.answer.append(dns.rrset.from_text(name + ".", 60, "IN", "CNAME", target))
            response.answer.append(dns.rrset.from_text(target, 60, "IN", kind, *self.zone[(target, kind)]))
        elif (name, kind) in self.zone:
            response.answer.append(dns.rrset.from_text(name + ".", 60, "IN", kind, *self.zone[(name, kind)]))
        else:
            response.set_rcode(dns.rcode.NXDOMAIN)
        return httpx.Response(200, content=response.to_wire())


def resolve(fake, *lookups):
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as client:
            resolver = Resolver(client)
            return [await resolver.lookup(*lookup) for lookup in lookups]

    return asyncio.run(run())


def test_split_txt_values_are_joined_and_aliases_kept():
    fake = FakeDns({
        ("example.com", "TXT"): ['"v=spf1 include:a.test " "-all"', '"other"'],
        ("k1._domainkey.example.com", "CNAME"): "key.mail.test.",
        ("key.mail.test.", "TXT"): ['"v=DKIM1; p=abc"'],
    })
    spf, key, missing = resolve(fake, ("example.com",), ("k1._domainkey.example.com",), ("no.example.com",))
    assert "v=spf1 include:a.test -all" in spf.values
    assert key == Answer("found", ("v=DKIM1; p=abc",), "key.mail.test")
    assert missing == ABSENT


def test_each_name_is_only_looked_up_once():
    fake = FakeDns({("example.com", "TXT"): ['"x"']})
    resolve(fake, ("example.com",), ("Example.com.",), ("example.com", "MX"))
    assert fake.asked == [("example.com", "TXT"), ("example.com", "MX")]


def test_failed_lookups_are_errors_not_missing_records():
    assert resolve(FakeDns(rcode=dns.rcode.SERVFAIL), ("example.com",)) == [LOOKUP_ERROR]
    both = FakeDns(broken_hosts=("dns.google", "cloudflare-dns.com"))
    assert resolve(both, ("example.com",)) == [LOOKUP_ERROR]


def test_second_dns_service_is_used_when_the_first_is_down():
    fake = FakeDns({("example.com", "TXT"): ['"x"']}, broken_hosts=("dns.google",))
    assert resolve(fake, ("example.com",))[0].values == ("x",)


def test_names_dns_cannot_hold_are_missing():
    assert resolve(FakeDns(), ("a" * 64 + ".test",)) == [ABSENT]


# ------------------------------------------------------------------ policy file


def fetch(monkeypatch, answers, handler=None):
    calls = []
    real = httpx.AsyncClient

    def client(**kwargs):
        def handle(request):
            calls.append(request)
            return handler(request)

        return real(transport=httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr(service.httpx, "AsyncClient", client)
    return asyncio.run(service.fetch_policy("example.com", answers)), calls


PUBLIC = Answer("found", ("8.8.8.8",))


def test_policy_is_read_from_the_checked_address(monkeypatch):
    result, calls = fetch(monkeypatch, [PUBLIC], lambda request: httpx.Response(200, text=POLICY))
    assert result == PolicyFetch("ok", POLICY)
    assert str(calls[0].url) == "https://8.8.8.8/.well-known/mta-sts.txt"
    assert calls[0].headers["host"] == "mta-sts.example.com"
    assert calls[0].extensions["sni_hostname"] == "mta-sts.example.com"


@pytest.mark.parametrize("address", ["10.0.0.5", "127.0.0.1", "169.254.169.254", "::1", "fd00::1"])
def test_private_addresses_are_never_contacted(monkeypatch, address):
    result, calls = fetch(monkeypatch, [PUBLIC, Answer("found", (address,))], lambda request: None)
    assert result.status == "invalid" and calls == []


def _untrusted(request):
    error = httpx.ConnectError("tls", request=request)
    raise error from ssl.SSLCertVerificationError("CERTIFICATE_VERIFY_FAILED")


def _down(request):
    raise httpx.ConnectTimeout("timed out", request=request)


@pytest.mark.parametrize("handler,status", [
    (lambda request: httpx.Response(404), "missing"),
    (lambda request: httpx.Response(302, headers={"location": "http://10.0.0.1/"}), "invalid"),
    (lambda request: httpx.Response(200, content=b"x" * (64 * 1024 + 1)), "invalid"),
    (_untrusted, "invalid"),
    (_down, "error"),
])
def test_policy_download_problems(monkeypatch, handler, status):
    result, _ = fetch(monkeypatch, [PUBLIC], handler)
    assert result.status == status and result.problem


def test_policy_host_missing_or_unknown(monkeypatch):
    assert fetch(monkeypatch, [ABSENT, ABSENT])[0].status == "missing"
    assert fetch(monkeypatch, [LOOKUP_ERROR, ABSENT])[0].status == "error"


# ----------------------------------------------------------------- whole domain


def run_domain(fake, context=None, domain="example.com"):
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as client:
            return await service.check_domain(
                domain, context or CompanyContext(), Resolver(client), service.Registry())

    return asyncio.run(run())


def statuses(result):
    return {check["key"]: check["status"] for check in result["checks"]}


def test_bare_microsoft_365_domain():
    fake = FakeDns({("example.com", "MX"): [MX],
                    ("example-com.mail.protection.outlook.com", "A"): ["203.0.113.1"]})
    context = CompanyContext(addresses=["dmarc@msp.test"], microsoft={}, selectors={"example.com": ["custom", "bad name"]})
    result = run_domain(fake, context)
    assert statuses(result) == {"mx": "pass", "spf": "fail", "dkim": "fail", "dmarc": "fail",
                                "mta_sts": "fail", "tls_rpt": "fail", "dnssec": "advice", "dane": "advice",
                                "expiry": "pass", "bimi": "advice"}
    assert result["lockdown"] is None
    assert result["status"] == "fail"
    assert "mx: example-com.mail.protection.outlook.com" in result["policy"]["text"]
    assert ("custom._domainkey.example.com", "TXT") in fake.asked
    assert not any("bad name" in name for name, _ in fake.asked)


def test_domain_is_unknown_not_failed_when_dns_is_down():
    result = run_domain(FakeDns(rcode=dns.rcode.SERVFAIL))
    assert statuses(result).pop("expiry") == "pass"
    assert {status for key, status in statuses(result).items() if key != "expiry"} == {"unknown"}
    assert result["status"] == "unknown" and result["lockdown"] is None


def test_signed_domain_with_dane():
    host = "mx.example.com"
    zone = {("example.com", "MX"): [f"0 {host}."], (host, "A"): ["203.0.113.1"],
            ("example.com", "DS"): ["1 13 2 " + "a" * 64], (f"_25._tcp.{host}", "TLSA"): ["3 1 1 " + "b" * 64]}
    signed = statuses(run_domain(FakeDns(zone, signed=True)))
    assert (signed["dnssec"], signed["dane"]) == ("pass", "pass")
    unsigned = statuses(run_domain(FakeDns(zone)))
    assert (unsigned["dnssec"], unsigned["dane"]) == ("warning", "advice")


def test_broken_signatures_are_a_fail_not_a_lookup_problem():
    zone = {("example.com", "SOA"): ["ns1.example.com. admin.example.com. 1 2 3 4 5"],
            ("example.com", "DS"): ["1 13 2 " + "a" * 64]}
    result = run_domain(FakeDns(zone, bogus=("example.com",)))
    assert statuses(result)["dnssec"] == "fail" and result["status"] == "fail"


def test_registry_faults_only_leave_the_date_unknown(monkeypatch):
    async def fail(domain):
        raise RuntimeError("odd answer")

    monkeypatch.setattr(service.website_monitoring, "lookup_domain_expiry", fail)

    async def run():
        return await service.Registry().lookup("example.com")

    assert asyncio.run(run()) is None


def test_registry_lookups_are_spaced_out_and_not_repeated(monkeypatch):
    asked, waits = [], []

    async def lookup(domain):
        asked.append(domain)
        return dict(REGISTRATION)

    async def sleep(seconds):
        waits.append(seconds)

    async def run():
        registry = service.Registry()
        monkeypatch.setattr(service.asyncio, "sleep", sleep)
        for domain in ("a.test", "a.test", "b.test"):
            await registry.lookup(domain)

    monkeypatch.setattr(service.website_monitoring, "lookup_domain_expiry", lookup)
    asyncio.run(run())
    assert asked == ["a.test", "b.test"]
    assert waits[0] == 0 and 0 < waits[1] <= service.REGISTRATION_SPACING


# --------------------------------------------------------------- stored results


@pytest.fixture
def database(tmp_path, monkeypatch):
    """The real SQL against SQLite, with only the tables these queries need."""
    db = Database()
    monkeypatch.setattr(db, "_use_sqlite", True)
    monkeypatch.setattr(db, "_get_sqlite_path", lambda: tmp_path / "test.db")
    monkeypatch.setattr(repo, "db", db)

    async def setup():
        await db.connect()
        for statement in (
            "CREATE TABLE companies (id INTEGER PRIMARY KEY, archived INTEGER)",
            "CREATE TABLE company_email_domains (company_id INTEGER, domain TEXT)",
            "CREATE TABLE email_domain_checks (id INTEGER PRIMARY KEY, company_id INTEGER, domain TEXT, "
            "status TEXT, result_json TEXT, checked_at TEXT, UNIQUE (company_id, domain))",
            "INSERT INTO companies VALUES (1, 0), (2, 1), (3, NULL)",
            "INSERT INTO company_email_domains VALUES (1, 'b.test'), (1, 'a.test'), (2, 'old.test'), (3, 'c.test')",
        ):
            await db.execute(statement, ())

    def run(coroutine_factory):
        async def main():
            await setup()
            try:
                return await coroutine_factory()
            finally:
                await db.disconnect()

        return asyncio.run(main())

    return run


def test_results_are_replaced_and_scoped_to_the_company(database):
    now = datetime(2026, 12, 28, 6, 0)

    async def work():
        await repo.save_result(1, "a.test", status="fail", result={"checks": []}, checked_at=now)
        await repo.save_result(1, "a.test", status="pass", result={"checks": [1]}, checked_at=now)
        return await repo.list_domains(1), await repo.get_domain(3, "a.test"), await repo.get_domain(1, "a.test")

    rows, other_company, own = database(work)
    assert [(row["domain"], row["status"]) for row in rows] == [("a.test", "pass"), ("b.test", None)]
    assert own["result"] == {"checks": [1]}
    assert other_company is None


def test_a_result_another_check_stored_first_is_replaced(database, monkeypatch):
    now = datetime(2026, 12, 28, 6, 0)
    fetch_one, calls = repo.db.fetch_one, []

    async def fetch_one_too_early(sql, params=None):
        calls.append(sql)
        return None if len(calls) == 1 else await fetch_one(sql, params)

    async def run():
        await repo.save_result(1, "a.test", status="fail", result={}, checked_at=now)
        monkeypatch.setattr(repo.db, "fetch_one", fetch_one_too_early)
        await repo.save_result(1, "a.test", status="pass", result={}, checked_at=now)
        return await repo.get_domain(1, "a.test")

    assert database(run)["status"] == "pass"
    assert len(calls) == 2


def test_due_domains_skip_archived_companies_and_recent_checks(database):
    now = datetime(2026, 12, 28, 6, 0)

    async def work():
        await repo.save_result(1, "a.test", status="pass", result={}, checked_at=now)
        await repo.save_result(3, "c.test", status="pass", result={}, checked_at=now - timedelta(days=2))
        await repo.save_result(1, "gone.test", status="pass", result={}, checked_at=now)
        due = await repo.due_domains(now - timedelta(days=1))
        await repo.prune_removed_domains()
        return due, await repo.db.fetch_all("SELECT domain FROM email_domain_checks ORDER BY domain", ())

    due, left = database(work)
    assert [(row["company_id"], row["domain"]) for row in due] == [(1, "b.test"), (3, "c.test")]
    assert [row["domain"] for row in left] == ["a.test", "c.test"]


def test_one_failing_domain_does_not_stop_the_others(monkeypatch):
    saved = {}

    async def check(domain, context, resolver, registry):
        if domain == "bad.test":
            raise RuntimeError("boom")
        return {"status": "pass", "checks": [], "policy": None}

    async def save(company_id, domain, *, status, result, checked_at):
        saved[domain] = (company_id, status, len(result["checks"]))

    async def context(company_id):
        return CompanyContext()

    async def no_results(company_id):
        raise RuntimeError("unavailable")

    monkeypatch.setattr(service.repo, "list_domains", no_results)
    monkeypatch.setattr(service, "check_domain", check)
    monkeypatch.setattr(service, "_load_context", context)
    monkeypatch.setattr(service.repo, "save_result", save)
    assert asyncio.run(service.check_company(7, ["bad.test", "good.test"])) == 2
    assert saved == {"bad.test": (7, "unknown", 10), "good.test": (7, "pass", 0)}


def test_missing_sources_only_mean_fewer_hints(monkeypatch):
    async def fail(*args, **kwargs):
        raise RuntimeError("unavailable")

    monkeypatch.setattr(service.dmarc_service, "company_reporting_addresses", fail)
    monkeypatch.setattr(service.repo, "reported_dkim_selectors", fail)
    monkeypatch.setattr(service, "_microsoft_dkim", fail)
    assert asyncio.run(service._load_context(7)) == CompanyContext()


def test_microsoft_365_dkim_settings(monkeypatch):
    from app.services import m365

    async def credentials(company_id):
        return {"tenant_id": "t"}

    async def session(company_id):
        return "token", "tenant"

    async def invoke(token, tenant, cmdlet, parameters=None):
        assert cmdlet == "Get-DkimSigningConfig"
        return {"value": [{"Domain": "Example.com", "Enabled": True, "Selector1CNAME": "One.Test.", "Selector2CNAME": None}]}

    monkeypatch.setattr(m365, "get_credentials", credentials)
    monkeypatch.setattr(m365, "acquire_exchange_session", session)
    monkeypatch.setattr(m365, "_exo_invoke_command", invoke)
    assert asyncio.run(service._microsoft_dkim(7)) == {
        "example.com": {"enabled": True, "cnames": {"selector1": "one.test"}}
    }


def test_migration():
    sql = next((ROOT / "migrations").glob("*_email_domain_checks.sql")).read_text(encoding="utf-8")
    assert sql.startswith("-- phase: expand")
    assert "CREATE TABLE IF NOT EXISTS email_domain_checks" in sql
    assert "ON email_domain_checks (company_id, domain)" in sql
