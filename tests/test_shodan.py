"""Shodan integration: scope rules, credit budget, monthly planner, data
interpretation, new-service tickets, Fail2ban reputation and the pages."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from starlette.requests import Request

from app.repositories import shodan as repo
from app.services import shodan as svc

NOW = datetime(2026, 12, 10, 12, 0, 0)

HOST = {
    "ip_str": "81.2.69.5",
    "org": "Example Telecom",
    "isp": "Example Telecom",
    "asn": "AS64500",
    "country_name": "Australia",
    "city": "Brisbane",
    "hostnames": ["mail.example.com"],
    "tags": ["self-signed"],
    "ports": [443, 3389],
    "vulns": ["CVE-2023-0001"],
    "last_update": "2026-12-01T00:00:00",
    "data": [
        {"port": 443, "transport": "tcp", "product": "nginx", "version": "1.18.0",
         "http": {"title": "Portal"}, "ssl": {"cert": {"expired": True, "expires": "20240101"}},
         "_shodan": {"module": "https"},
         "vulns": {"CVE-2021-23017": {"cvss": 7.7, "summary": "Off-by-one in resolver", "verified": False}}},
        {"port": 3389, "transport": "tcp", "_shodan": {"module": "rdp"}},
    ],
}


def plan(**overrides):
    values = dict(query_credits=100, scan_credits=0, monitored_ips=16, reserve_percent=10,
                  fail2ban_limit=0, cache_days=7)
    values.update(overrides)
    return svc.Plan(**values)


# --------------------------------------------------------------------------- #
# Migration, settings and registration
# --------------------------------------------------------------------------- #


def test_migration_creates_tables_idempotently():
    sql = Path("migrations/639_shodan.sql").read_text()
    assert sql.startswith("-- phase: expand")
    for table in ("shodan_settings", "shodan_ip_rules", "shodan_host_results", "shodan_company_services",
                  "shodan_company_settings", "shodan_usage"):
        assert f"CREATE TABLE IF NOT EXISTS {table}" in sql
    assert "CREATE UNIQUE INDEX IF NOT EXISTS uq_shodan_host_results_ip" in sql
    assert "CREATE UNIQUE INDEX IF NOT EXISTS uq_shodan_company_services" in sql


def test_env_example_documents_every_shodan_setting():
    from app.core.config import Settings

    env = Path(".env.example").read_text()
    aliases = [field.validation_alias for name, field in Settings.model_fields.items() if name.startswith("shodan_")]
    assert len(aliases) == 8
    for alias in aliases:
        assert f"\n{alias}=" in env


def test_module_is_registered_and_not_a_trigger_action():
    from app.core.module_capabilities import MODULE_CAPABILITIES
    from app.services import modules

    entry = next(m for m in modules.DEFAULT_MODULES if m["slug"] == "shodan")
    assert entry["settings"] == {}
    assert "shodan" in modules._NON_TRIGGERABLE_MODULE_SLUGS
    assert MODULE_CAPABILITIES["shodan"].feature_pack_slug == "shodan"


def test_pack_declares_routes_and_job():
    from app.features.shodan import PACK

    declared = {(method, route.path) for router in PACK.routers for route in router.routes for method in route.methods}
    assert {("GET", "/shodan"), ("POST", "/shodan/check"), ("POST", "/shodan/rescan"), ("POST", "/shodan/tickets"),
            ("GET", "/api/shodan/exposure"), ("GET", "/admin/shodan"), ("POST", "/admin/shodan/settings"),
            ("POST", "/admin/shodan/rules"), ("POST", "/admin/shodan/rules/{rule_id:int}/delete"),
            ("POST", "/admin/shodan/run"), ("GET", "/api/shodan/budget")} <= declared
    assert PACK.background_jobs == (svc.schedule_job,)


def test_admin_page_is_restricted_to_trusted_networks():
    from app.security.trusted_networks import DEFAULT_RESTRICTED_PATHS

    assert "/admin/shodan" in DEFAULT_RESTRICTED_PATHS


# --------------------------------------------------------------------------- #
# Rules and scope
# --------------------------------------------------------------------------- #


def test_parse_network():
    assert svc.parse_network(" 81.2.69.5 ") == "81.2.69.5/32"
    assert svc.parse_network("81.2.69.9/24") == "81.2.69.0/24"
    assert svc.parse_network("2001:db8::/48") == "2001:db8::/48"
    for bad in ("", "nope", "10.0.0.0/8", "2001:db8::/16"):
        with pytest.raises(ValueError):
            svc.parse_network(bad)


RULES = [
    {"id": 1, "action": "exclude", "network": "81.2.69.128/25", "company_id": None},
    {"id": 2, "action": "include", "network": "81.2.69.0/24", "company_id": 7},
    {"id": 3, "action": "include", "network": "81.2.70.10/32", "company_id": 7, "company_name": "Acme"},
]


def test_scope_status_exclusions_win_and_company_rules_stay_with_their_company():
    assert svc.scope_status("10.0.0.5", 7, RULES, "detected") == (False, "Private address")
    assert svc.scope_status("81.2.69.200", 7, RULES, "detected") == (False, "Excluded by a rule")
    assert svc.scope_status("81.2.69.5", 7, RULES, "included") == (True, "Included by a rule")
    assert svc.scope_status("81.2.69.5", 8, RULES, "included") == (False, "Not on the include list")
    assert svc.scope_status("192.0.2.1", 8, [], "detected")[0] is False  # documentation range isn't global
    assert svc.scope_status("8.8.8.8", 8, RULES, "detected") == (True, "Detected")


def test_fail2ban_respects_global_exclusions_only():
    assert svc.fail2ban_allowed("81.2.69.200", RULES) is False
    assert svc.fail2ban_allowed("8.8.8.8", RULES) is True
    assert svc.fail2ban_allowed("192.168.1.1", RULES) is False


def test_included_addresses_are_single_company_addresses():
    assert svc.included_addresses(RULES) == [{"company_id": 7, "ip": "81.2.70.10", "company_name": "Acme"}]


def test_cap_targets_keeps_included_addresses_first():
    targets = [
        {"ip": "8.8.8.8", "company_name": "B", "in_scope": True, "scope_reason": "Detected", "source": "Detected"},
        {"ip": "8.8.4.4", "company_name": "A", "in_scope": True, "scope_reason": "Detected", "source": "Detected"},
        {"ip": "1.1.1.1", "company_name": "Z", "in_scope": True, "scope_reason": "Included by a rule", "source": "Detected"},
        {"ip": "9.9.9.9", "company_name": "A", "in_scope": False, "scope_reason": "Excluded by a rule", "source": "Detected"},
    ]
    capped = {t["ip"]: t for t in svc.cap_targets(targets, 2)}
    assert capped["1.1.1.1"]["scheduled"] and capped["8.8.4.4"]["scheduled"]
    assert capped["8.8.8.8"]["over_limit"] and not capped["8.8.8.8"]["scheduled"]
    assert not capped["9.9.9.9"]["scheduled"] and not capped["9.9.9.9"]["over_limit"]


# --------------------------------------------------------------------------- #
# Budget and planner
# --------------------------------------------------------------------------- #


def test_budget_holds_reserve_and_fail2ban_share_back_from_the_schedule():
    usage = {"query": {"schedule": 40, "fail2ban": 5}, "scan": {"rescan": 1}}
    budget = svc.build_budget(plan(fail2ban_limit=20, scan_credits=5), usage, fail2ban_enabled=True)
    assert budget["used"] == 45 and budget["remaining"] == 55 and budget["reserve"] == 10
    assert budget["fail2ban_held"] == 15
    assert budget["schedule_available"] == 30
    assert budget["fail2ban_available"] == 15
    assert budget["manual_available"] == 55
    assert budget["scan_available"] == 4


def test_budget_with_fail2ban_off_frees_its_share():
    budget = svc.build_budget(plan(fail2ban_limit=20), {"query": {"schedule": 40}}, fail2ban_enabled=False)
    assert budget["fail2ban_held"] == 0 and budget["fail2ban_available"] == 0
    assert budget["schedule_available"] == 50


def test_schedule_quota_spreads_work_and_finishes_early():
    december = 31
    assert svc.schedule_quota(targets=28, done_this_month=0, now=datetime(2026, 12, 1, 9)) == 1
    assert svc.schedule_quota(targets=28, done_this_month=10, now=datetime(2026, 12, 14, 9)) == 4
    last_day = december - svc.FINISH_DAYS_EARLY
    assert svc.schedule_quota(targets=28, done_this_month=0, now=datetime(2026, 12, last_day, 9)) == 28
    assert svc.schedule_quota(targets=28, done_this_month=28, now=datetime(2026, 12, 31, 9)) == 0
    assert svc.schedule_quota(targets=0, done_this_month=0, now=NOW) == 0


def test_plan_lookups_checks_new_addresses_first_then_paces_due_ones():
    targets = [{"ip": f"8.8.8.{n}", "company_id": 1} for n in range(1, 8)]
    results = {
        "8.8.8.1": {"looked_up_at": datetime(2026, 11, 3)},
        "8.8.8.2": {"looked_up_at": datetime(2026, 11, 1)},
        "8.8.8.3": {"looked_up_at": datetime(2026, 11, 2)},
        "8.8.8.4": {"looked_up_at": datetime(2026, 12, 2)},
        "8.8.8.5": {"looked_up_at": datetime(2026, 11, 20)},
        "8.8.8.6": {"looked_up_at": datetime(2026, 11, 21)},
    }
    budget = {"manual_available": 50, "schedule_available": 50}
    early = svc.plan_lookups([dict(t) for t in targets], results, budget, datetime(2026, 12, 2, 9))
    assert [t["ip"] for t in early] == ["8.8.8.7"]  # one address already done covers day 2
    chosen = svc.plan_lookups([dict(t) for t in targets], results, budget, datetime(2026, 12, 10, 9))
    assert [t["ip"] for t in chosen] == ["8.8.8.7", "8.8.8.2", "8.8.8.3"]
    assert [t["purpose"] for t in chosen] == ["new", "schedule", "schedule"]


def test_plan_lookups_never_spends_beyond_the_schedule_share():
    targets = [{"ip": f"8.8.8.{n}", "company_id": 1} for n in range(1, 6)]
    results = {t["ip"]: {"looked_up_at": datetime(2026, 11, 1)} for t in targets}
    chosen = svc.plan_lookups(targets, results, {"manual_available": 9, "schedule_available": 2},
                              datetime(2026, 12, 28, 9))
    assert len(chosen) == 2


# --------------------------------------------------------------------------- #
# Interpreting results
# --------------------------------------------------------------------------- #


def test_summarise_host_keeps_services_cves_and_tags():
    summary = svc.summarise_host(HOST)
    assert summary["ports"] == [443, 3389]
    assert [s["port"] for s in summary["services"]] == [443, 3389]
    https = summary["services"][0]
    assert https["product"] == "nginx" and https["title"] == "Portal" and https["cert_expired"] is True
    assert summary["services"][1]["risky"] == "Remote Desktop (RDP)"
    assert [v["id"] for v in summary["vulns"]] == ["CVE-2021-23017", "CVE-2023-0001"]
    assert summary["vulns"][0]["ports"] == [443]
    assert summary["tags"] == ["self-signed"]


def test_assess_exposure_levels():
    risky = svc.assess_exposure(svc.summarise_host(HOST))
    assert risky["level"] == "danger"
    assert any("Remote Desktop" in reason for reason in risky["reasons"])
    assert svc.assess_exposure({"ports": [443], "services": [{"port": 443}], "vulns": [], "tags": []})["level"] == "info"
    assert svc.assess_exposure({"ports": [], "services": [], "vulns": [], "tags": []})["level"] == "success"
    assert svc.assess_exposure(None)["label"] == "No data"


@pytest.mark.parametrize("tags, verdict", [
    (["compromised"], "block"), (["scanner"], "block"), (["tor"], "review"), (["cloud"], "review"), ([], "ok"),
])
def test_assess_reputation(tags, verdict):
    summary = {"tags": tags, "vulns": [], "services": []}
    assert svc.assess_reputation("found", summary)["verdict"] == verdict


def test_reputation_without_a_shodan_record():
    assert svc.assess_reputation("not_found", None)["label"] == "No record"


# --------------------------------------------------------------------------- #
# Lookups
# --------------------------------------------------------------------------- #


@pytest.fixture
def store(monkeypatch):
    state = SimpleNamespace(usage=[], results={}, services=[], tickets=[], settings=dict(repo.SETTINGS_DEFAULTS),
                            rules=[], override=None, last_seen={})

    async def record_usage(**kwargs):
        state.usage.append(kwargs)

    async def usage_since(since):
        usage: dict = {}
        for item in state.usage:
            bucket = usage.setdefault(item["credit_type"], {})
            bucket[item["purpose"]] = bucket.get(item["purpose"], 0) + 1
        return usage

    async def save_result(*, ip, status, summary, error, now):
        state.results[ip] = {"ip": ip, "status": status, "summary": summary, "error": error, "looked_up_at": now}

    async def get_results(addresses):
        return {ip: state.results[ip] for ip in addresses if ip in state.results}

    async def list_company_services(company_id, ip=None):
        return [dict(row) for row in state.services if row["company_id"] == company_id and (ip is None or row["ip_address"] == ip)]

    async def insert_company_service(*, company_id, ip, port, transport, product, version, now):
        state.services.append({"id": len(state.services) + 1, "company_id": company_id, "ip_address": ip,
                               "port": port, "transport": transport, "product": product, "version": version,
                               "first_seen_at": now, "last_seen_at": now, "active": 1, "ticket_id": None})

    async def update_company_service(service_id, *, product, version, active, now, reset_first_seen=False):
        row = next(r for r in state.services if r["id"] == service_id)
        row.update(product=product, version=version, active=1 if active else 0)

    async def set_service_ticket(ids, ticket_id):
        for row in state.services:
            if row["id"] in ids:
                row["ticket_id"] = ticket_id

    async def get_settings():
        return dict(state.settings)

    async def list_rules():
        return list(state.rules)

    async def get_company_ticket_setting(company_id):
        return state.override

    async def company_address_last_seen():
        return dict(state.last_seen)

    for name, func in dict(record_usage=record_usage, usage_since=usage_since, save_result=save_result,
                           get_results=get_results, list_company_services=list_company_services,
                           insert_company_service=insert_company_service,
                           update_company_service=update_company_service, set_service_ticket=set_service_ticket,
                           get_settings=get_settings, list_rules=list_rules,
                           get_company_ticket_setting=get_company_ticket_setting,
                           company_address_last_seen=company_address_last_seen).items():
        monkeypatch.setattr(repo, name, func)
    monkeypatch.setattr(svc, "current_plan", lambda: plan())
    monkeypatch.setattr(svc, "api_key", lambda: "secret-key")
    monkeypatch.setattr(svc, "REQUEST_INTERVAL_SECONDS", 0)

    async def enabled():
        return True

    monkeypatch.setattr(svc, "module_enabled", enabled)
    return state


def mock_shodan(monkeypatch, handler):
    real_client = httpx.AsyncClient

    def client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(svc.httpx, "AsyncClient", client)


@pytest.mark.asyncio
async def test_lookup_records_one_credit_and_caches_the_summary(store, monkeypatch):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json=HOST)

    mock_shodan(monkeypatch, handler)
    result = await svc.lookup("81.2.69.5", purpose=svc.PURPOSE_MANUAL, company_id=3, user_id=9, now=NOW)
    assert result["status"] == "found"
    assert seen[0].url.path == "/shodan/host/81.2.69.5"
    assert store.usage == [{"credit_type": "query", "purpose": "manual", "ip": "81.2.69.5", "company_id": 3,
                            "user_id": 9, "now": NOW}]
    assert store.results["81.2.69.5"]["summary"]["ports"] == [443, 3389]


@pytest.mark.asyncio
async def test_lookup_stops_when_the_allowance_is_used(store, monkeypatch):
    mock_shodan(monkeypatch, lambda request: pytest.fail("Shodan must not be called"))
    budget = {"schedule_available": 0, "fail2ban_available": 0, "manual_available": 3}
    with pytest.raises(svc.BudgetExhausted):
        await svc.lookup("81.2.69.5", purpose=svc.PURPOSE_SCHEDULE, now=NOW, budget=budget)
    with pytest.raises(svc.BudgetExhausted):
        await svc.lookup("81.2.69.5", purpose=svc.PURPOSE_FAIL2BAN, now=NOW, budget=budget)
    assert store.usage == []


@pytest.mark.asyncio
async def test_connection_errors_never_leak_the_key_and_cost_nothing(store, monkeypatch):
    def handler(request):
        raise httpx.ConnectError(f"failed for {request.url}")

    mock_shodan(monkeypatch, handler)
    with pytest.raises(svc.ShodanError) as error:
        await svc.lookup("81.2.69.5", purpose=svc.PURPOSE_MANUAL, now=NOW)
    assert "secret-key" not in str(error.value)
    assert store.usage == []


@pytest.mark.parametrize("response", [
    httpx.Response(400, json={"error": "Invalid IP"}),
    httpx.Response(401, json={"error": "Invalid API key"}),
    httpx.Response(403, json={"error": "Access denied"}),
    httpx.Response(429, json={"error": "Rate limit reached"}),
    httpx.Response(503, text="Service unavailable"),
    httpx.Response(200, text="not json"),
])
@pytest.mark.asyncio
async def test_failed_lookups_are_not_counted_as_used(store, monkeypatch, response):
    mock_shodan(monkeypatch, lambda request: response)
    with pytest.raises(svc.ShodanError):
        await svc.lookup("81.2.69.5", purpose=svc.PURPOSE_MANUAL, now=NOW)
    assert store.usage == []
    assert store.results == {}
    budget = svc.build_budget(plan(), await repo.usage_since(NOW), fail2ban_enabled=True)
    assert budget["used"] == 0


@pytest.mark.asyncio
async def test_failed_rescan_is_not_counted_but_an_accepted_one_is(store, monkeypatch):
    monkeypatch.setattr(svc, "current_plan", lambda: plan(scan_credits=5))
    replies = [httpx.Response(403, json={"error": "No scan credits"}), httpx.Response(200, json={"id": "abc"})]
    mock_shodan(monkeypatch, lambda request: replies.pop(0))
    with pytest.raises(svc.ShodanError):
        await svc.request_rescan("81.2.69.5", company_id=7, user_id=1)
    assert store.usage == []

    await svc.request_rescan("81.2.69.5", company_id=7, user_id=1)
    assert [(u["credit_type"], u["purpose"]) for u in store.usage] == [("scan", "rescan")]


@pytest.mark.asyncio
async def test_not_found_is_cached_as_no_record(store, monkeypatch):
    mock_shodan(monkeypatch, lambda request: httpx.Response(404, json={"error": "No information available"}))
    result = await svc.lookup("8.8.8.8", purpose=svc.PURPOSE_FAIL2BAN, now=NOW)
    assert result["status"] == "not_found" and len(store.usage) == 1


@pytest.mark.asyncio
async def test_new_services_raise_a_ticket_only_after_a_baseline(store, monkeypatch):
    created = []

    async def create_ticket(**kwargs):
        created.append(kwargs)
        return {"id": 55}

    async def company(company_id):
        return {"id": company_id, "name": "Acme"}

    from app.repositories import companies as company_repo
    from app.services import tickets as tickets_service

    monkeypatch.setattr(tickets_service, "create_ticket", create_ticket)
    monkeypatch.setattr(company_repo, "get_company_by_id", company)
    store.settings["ticket_new_services"] = True
    first = {"services": [{"port": 443, "transport": "tcp", "product": "nginx", "version": None}]}
    new = await svc.sync_company_services(7, "81.2.69.5", first, had_baseline=False, now=NOW,
                                          settings=store.settings)
    assert len(new) == 1 and created == []

    second = {"services": first["services"] + [{"port": 3389, "transport": "tcp", "product": None,
                                                 "version": None, "risky": "Remote Desktop (RDP)"}], "vulns": []}
    new = await svc.sync_company_services(7, "81.2.69.5", second, had_baseline=True, now=NOW,
                                          settings=store.settings)
    assert [s["port"] for s in new] == [3389]
    assert len(created) == 1
    assert created[0]["priority"] == "high" and created[0]["company_id"] == 7
    assert "3389/tcp" in created[0]["description"]
    assert next(r for r in store.services if r["port"] == 3389)["ticket_id"] == 55

    store.override = False
    third = {"services": second["services"] + [{"port": 22, "transport": "tcp", "product": "OpenSSH",
                                                "version": None}]}
    await svc.sync_company_services(7, "81.2.69.5", third, had_baseline=True, now=NOW, settings=store.settings)
    assert len(created) == 1


@pytest.mark.asyncio
async def test_services_that_disappear_are_marked_inactive(store):
    store.settings["ticket_new_services"] = False
    await svc.sync_company_services(7, "81.2.69.5", {"services": [{"port": 21, "transport": "tcp"}]},
                                    had_baseline=False, now=NOW, settings=store.settings)
    await svc.sync_company_services(7, "81.2.69.5", {"services": []}, had_baseline=True, now=NOW,
                                    settings=store.settings)
    assert store.services[0]["active"] == 0


@pytest.mark.asyncio
async def test_run_schedule_skips_when_company_scanning_is_off(store):
    store.settings["company_scanning_enabled"] = False
    result = await svc.run_schedule(NOW)
    assert result == {"status": "skipped", "reason": "Company scanning is switched off."}


@pytest.mark.asyncio
async def test_run_schedule_checks_new_company_addresses(store, monkeypatch):
    async def detected(company_id=None):
        return [{"company_id": 7, "company_name": "Acme", "asset_id": 1, "asset_name": "PC1",
                 "wan_ipv4": "81.2.69.5", "wan_ipv6": None},
                {"company_id": 7, "company_name": "Acme", "asset_id": 2, "asset_name": "PC2",
                 "wan_ipv4": "10.0.0.1", "wan_ipv6": None}]

    monkeypatch.setattr(repo, "detected_company_addresses", detected)
    monkeypatch.setattr(svc, "is_public", lambda ip: not ip.startswith("10."))
    mock_shodan(monkeypatch, lambda request: httpx.Response(200, json=HOST))
    result = await svc.run_schedule(NOW)
    assert result == {"status": "ok", "scheduled": 1, "checked": 1, "failed": 0}
    assert store.usage[0]["purpose"] == "new"
    assert {row["port"] for row in store.services} == {443, 3389}


# --------------------------------------------------------------------------- #
# Fail2ban reputation
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_fail2ban_reputation_refuses_when_switched_off(store):
    store.settings["fail2ban_lookups_enabled"] = False
    with pytest.raises(svc.ShodanError, match="switched off"):
        await svc.fail2ban_reputation("8.8.8.8", user_id=1)


@pytest.mark.asyncio
async def test_fail2ban_reputation_reuses_fresh_results(store, monkeypatch):
    store.results["8.8.8.8"] = {"ip": "8.8.8.8", "status": "found", "looked_up_at": NOW - timedelta(days=1),
                                "summary": {"tags": ["scanner"], "vulns": [], "services": [], "ports": []}}
    monkeypatch.setattr(svc, "utcnow", lambda: NOW)
    mock_shodan(monkeypatch, lambda request: pytest.fail("cached result should be reused"))
    result = await svc.fail2ban_reputation("8.8.8.8", user_id=1)
    assert result["from_cache"] is True and result["reputation"]["verdict"] == "block"
    assert store.usage == []


@pytest.mark.asyncio
async def test_fail2ban_reputation_looks_up_and_spends_from_the_fail2ban_share(store, monkeypatch):
    mock_shodan(monkeypatch, lambda request: httpx.Response(200, json={**HOST, "tags": ["tor"]}))
    result = await svc.fail2ban_reputation("8.8.8.8", user_id=1)
    assert result["from_cache"] is False and result["reputation"]["verdict"] == "review"
    assert store.usage[0]["purpose"] == "fail2ban"


@pytest.mark.asyncio
async def test_fail2ban_reputation_honours_exclusions_and_rejects_private_addresses(store):
    store.rules = [{"action": "exclude", "network": "8.8.8.0/24", "company_id": None}]
    with pytest.raises(svc.ShodanError, match="excluded"):
        await svc.fail2ban_reputation("8.8.8.8", user_id=1)
    with pytest.raises(svc.ShodanError, match="public"):
        await svc.fail2ban_reputation("192.168.1.1", user_id=1)
    with pytest.raises(ValueError):
        await svc.fail2ban_reputation("nope", user_id=1)


# --------------------------------------------------------------------------- #
# Pages
# --------------------------------------------------------------------------- #


def page_request(path: str):
    import app.main as main

    return Request({
        "type": "http", "method": "GET", "scheme": "https", "path": path, "root_path": "",
        "query_string": b"", "headers": [], "server": ("portal.test", 443),
        "app": main.app, "router": main.app.router,
    })


@pytest.fixture
def pages(monkeypatch, store):
    import app.main as main
    from app.features.assets import routes as asset_routes
    from app.repositories import companies as company_repo

    async def base_context(request, user, *, extra=None):
        context = await main._build_public_context(request, extra=extra)
        context.update(current_user=user, user=user, is_super_admin=True, has_admin_access=True,
                       menu_access={}, current_path=request.url.path)
        return context

    async def admin(request):
        return {"id": 1, "is_super_admin": True, "email": "admin@example.com"}, None

    async def asset_context(request, permission):
        return {"id": 1, "is_super_admin": True}, None, {"id": 7, "name": "Acme"}, 7, None

    async def detected(company_id=None):
        return [{"company_id": 7, "company_name": "Acme", "asset_id": 1, "asset_name": "PC1",
                 "wan_ipv4": "8.8.8.8", "wan_ipv6": None}]

    async def companies():
        return [{"id": 7, "name": "Acme"}]

    async def api_info():
        return {"plan": "dev", "query_credits": 90, "scan_credits": 0, "monitored_ips": 0,
                "limit_query_credits": 100, "limit_scan_credits": 100, "limit_monitored_ips": 16}

    monkeypatch.setattr(main, "_build_base_context", base_context)
    monkeypatch.setattr(main, "_require_super_admin_page", admin)
    monkeypatch.setattr(asset_routes, "_load_asset_context", asset_context)
    monkeypatch.setattr(repo, "detected_company_addresses", detected)
    monkeypatch.setattr(company_repo, "list_companies", companies)
    monkeypatch.setattr(svc, "api_info", api_info)
    store.results["8.8.8.8"] = {"ip": "8.8.8.8", "status": "found", "looked_up_at": NOW,
                                "summary": svc.summarise_host(HOST)}
    store.services.append({"id": 1, "company_id": 7, "ip_address": "8.8.8.8", "port": 3389, "transport": "tcp",
                           "product": None, "version": None, "first_seen_at": datetime.utcnow(),
                           "last_seen_at": NOW, "active": 1, "ticket_id": 12})
    return store


@pytest.mark.asyncio
async def test_company_page_shows_services_cves_and_risk(pages):
    from app.features.shodan import routes

    response = await routes.exposure_page(page_request("/shodan"))
    html = response.body.decode()
    assert response.status_code == 200
    assert "Internet exposure" in html and "<code>8.8.8.8</code>" in html
    assert "At risk" in html and "Remote Desktop (RDP)" in html
    assert "CVE-2021-23017" in html
    assert 'action="/shodan/check"' in html
    assert '/admin/tickets/12' in html


@pytest.mark.asyncio
async def test_company_api_returns_cached_exposure(pages):
    from app.features.shodan import routes

    data = await routes.api_exposure(page_request("/api/shodan/exposure"))
    assert data["totals"]["addresses"] == 1
    assert data["addresses"][0]["ip"] == "8.8.8.8"
    assert data["addresses"][0]["vulns"][0]["id"] == "CVE-2021-23017"
    json.dumps(data, default=str)


@pytest.mark.asyncio
async def test_admin_page_shows_credits_switches_and_rules(pages):
    from app.features.shodan import routes

    pages.rules = [{"id": 4, "action": "exclude", "network": "8.8.4.0/24", "company_id": None,
                    "company_name": None, "note": "Guest Wi-Fi"}]
    pages.usage.append({"credit_type": "query", "purpose": "fail2ban"})
    response = await routes.admin_page(page_request("/admin/shodan"))
    html = response.body.decode()
    assert response.status_code == 200
    assert "Credits this month" in html and "Fail2ban reputation" in html
    assert 'name="company_scanning_enabled" checked' in html
    assert 'name="fail2ban_lookups_enabled" checked' in html
    assert "8.8.4.0/24" in html and "Guest Wi-Fi" in html
    assert "Due this month" in html or "Done this month" in html


@pytest.mark.asyncio
async def test_company_targets_carry_when_a_device_last_reported_the_address(store, monkeypatch):
    async def detected(company_id=None):
        return [{"company_id": 7, "company_name": "Acme", "asset_id": 1, "asset_name": "PC1",
                 "wan_ipv4": "81.2.69.5", "wan_ipv6": None, "wan_ip_updated_at": NOW - timedelta(days=3)},
                {"company_id": 7, "company_name": "Acme", "asset_id": 2, "asset_name": "PC2",
                 "wan_ipv4": "81.2.69.5", "wan_ipv6": None, "wan_ip_updated_at": NOW - timedelta(days=9)}]

    monkeypatch.setattr(repo, "detected_company_addresses", detected)
    store.rules = [{"id": 1, "action": "include", "network": "81.2.70.9", "company_id": 7,
                    "company_name": "Acme", "note": None},
                   {"id": 2, "action": "include", "network": "81.2.70.10", "company_id": 7,
                    "company_name": "Acme", "note": None}]
    store.last_seen = {(7, "81.2.69.5"): "2026-12-09T08:30:00", (7, "81.2.70.9"): NOW - timedelta(days=40),
                       (8, "81.2.70.10"): NOW}
    targets = {t["ip"]: t for t in await svc.company_targets()}
    assert targets["81.2.69.5"]["last_seen_at"] == datetime(2026, 12, 9, 8, 30)
    assert targets["81.2.70.9"]["last_seen_at"] == NOW - timedelta(days=40)
    assert targets["81.2.70.10"]["last_seen_at"] is None


def test_latest_ignores_missing_and_unreadable_timestamps():
    from datetime import timezone

    aware = datetime(2026, 12, 1, 10, 0, tzinfo=timezone(timedelta(hours=10)))
    assert svc.latest(None, "", "not a date") is None
    assert svc.latest(aware, "2026-11-30T23:00:00Z") == datetime(2026, 12, 1, 0, 0)


@pytest.mark.asyncio
async def test_admin_page_lists_last_seen_with_sorting_and_filters(pages):
    from app.features.shodan import routes

    pages.last_seen = {(7, "8.8.8.8"): NOW - timedelta(days=2)}
    response = await routes.admin_page(page_request("/admin/shodan"))
    html = response.body.decode()
    seen = (NOW - timedelta(days=2)).isoformat() + "Z"
    assert 'data-column-key="last_seen"' in html and ">Last seen" in html
    assert f'data-shodan-seen="{seen}"' in html and f'<td data-value="{seen}"><span data-utc="{seen}">' in html
    assert 'id="shodan-targets" data-table data-table-id="shodan-targets" data-table-paginate' in html
    assert 'data-sort="date" data-column-key="last_seen"' in html
    for option in ('value="7">In the last 7 days', 'value="30">In the last 30 days', 'value="on">On a specific date'):
        assert option in html
    assert "/static/js/tables.js" in html and "/static/js/shodan.js" in html


@pytest.mark.asyncio
async def test_admin_overview_warns_when_the_plan_is_too_small(pages, monkeypatch):
    from app.features.shodan import routes

    monkeypatch.setattr(svc, "current_plan", lambda: plan(monitored_ips=0, query_credits=1))
    overview = await routes.admin_overview(NOW, include_api_info=False)
    assert any("monitored-IP limit" in warning for warning in overview["warnings"])


@pytest.mark.asyncio
async def test_fail2ban_page_shows_saved_reputation(monkeypatch):
    from app.features.fail2ban import handlers

    async def state():
        return {"enabled": True, "reason": None}

    async def cached(addresses):
        return {"8.8.8.8": {"verdict": "block", "level": "danger", "label": "Block", "reasons": ["scanner"]}}

    monkeypatch.setattr(svc, "fail2ban_state", state)
    monkeypatch.setattr(svc, "cached_reputations", cached)
    rows = [{"ip": "8.8.8.8", "private": False, "blockable": True},
            {"ip": "1.1.1.1", "private": False, "blockable": True},
            {"ip": "10.0.0.1", "private": True, "blockable": True}]
    result = await handlers._annotate_reputation(rows)
    assert result["enabled"] is True
    assert rows[0]["reputation_label"] == "Block"
    assert rows[1]["reputation_label"] == "Not checked" and rows[1]["reputation_checkable"] is True
    assert rows[2]["reputation_checkable"] is False


@pytest.mark.asyncio
async def test_fail2ban_reputation_endpoint_maps_errors(monkeypatch):
    import app.main as main
    from app.features.fail2ban import handlers

    async def admin(request):
        return {"id": 1, "is_super_admin": True}, None

    async def exhausted(ip, *, user_id, refresh=False):
        raise svc.BudgetExhausted("budget", detail="internal detail")

    monkeypatch.setattr(main, "_require_super_admin_page", admin)
    monkeypatch.setattr(svc, "fail2ban_reputation", exhausted)
    body = json.dumps({"ip": "8.8.8.8"}).encode()

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    request = Request({"type": "http", "method": "POST", "path": "/admin/fail2ban/reputation", "headers": [],
                       "query_string": b""}, receive)
    response = await handlers.admin_fail2ban_reputation(request)
    assert response.status_code == 429
    body = json.loads(response.body)
    assert body == {"detail": svc.ERROR_MESSAGES["budget"]}
    assert "internal detail" not in response.body.decode()


def test_pack_loads_and_reloads_cleanly(monkeypatch):
    import asyncio

    from fastapi import FastAPI

    from app.core.features import init_registry

    async def idle():
        await asyncio.sleep(3600)

    monkeypatch.setattr(svc, "schedule_job", idle)

    async def _run() -> None:
        test_app = FastAPI()
        registry = init_registry(test_app)
        await registry.load("shodan")
        paths = {getattr(route, "path", None) for route in test_app.router.routes}
        assert {"/shodan", "/admin/shodan", "/api/shodan/exposure"} <= paths
        await registry.reload("shodan")
        await registry.unload_all()

    asyncio.new_event_loop().run_until_complete(_run())
