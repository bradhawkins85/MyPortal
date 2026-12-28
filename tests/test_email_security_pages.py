"""Email domain security: access, company scoping, pages, download and menu."""

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.features.email_security import PACK, routes
from app.services import email_security_rules as rules
from app.services.email_security_advice import lockdown

ROOT = Path(__file__).resolve().parent.parent
POLICY = rules.build_sts_policy("testing", ["mx.example.com"])


def _check(key, status, records=()):
    return {"key": key, "name": rules.CHECK_NAMES[key], "status": status, "label": rules.STATUS_LABELS[status],
            "summary": f"{key} summary", "details": ["<script>alert(1)</script>"], "found": ["v=x"], "records": list(records)}


ROWS = [
    {"domain": "good.test", "status": "pass", "checked_at": datetime(2026, 12, 28, 6, 0),
     "result": {"checks": [_check("mx", "pass")], "policy": None}},
    {"domain": "bad.test", "status": "fail", "checked_at": "2026-12-28 06:00:00",
     "result": {"checks": [
         _check("spf", "fail", [rules._record("bad.test", "TXT", "bad.test", "v=spf1 mx ~all", "add", "Note")]),
         _check("mta_sts", "na", [rules._record("bad.test", "TXT", "_mta-sts.bad.test", "v=STSv1; id=1", "published")]),
     ], "policy": {"url": rules.policy_url("bad.test"), "text": POLICY, "state": "add", "mode": "testing"}}},
    {"domain": "new.test", "status": None, "checked_at": None, "result": None},
]
LOOKALIKES = [
    {"id": 5, "domain": "good.test", "lookalike": "g00d.test", "receives_mail": 1, "ignored": 0,
     "first_seen_at": "2026-12-28 06:00:00"},
    {"id": 6, "domain": "good.test", "lookalike": "goood.test", "receives_mail": 0, "ignored": 1,
     "first_seen_at": datetime(2026, 12, 28, 6, 0)},
]


def _request(path="/email-security", query=""):
    return Request({"type": "http", "method": "GET", "path": path, "headers": [], "query_string": query.encode(),
                    "client": ("127.0.0.1", 1), "server": ("test", 80), "scheme": "http"})


@pytest.fixture
def portal(monkeypatch):
    """The real pages and permission rules, with the signed-in user and data faked."""
    import app.main as main

    state = {"access": "write", "user": {"id": 7, "company_id": 42, "is_super_admin": False}, "checked": [], "audit": [],
             "settings": {"ticket_on_fail": True, "watch_lookalikes": True}, "scanned": "2026-12-28 06:00:00"}

    async def authenticated(request):
        return state["user"], None

    async def membership(request, user_id, company_id):
        return {"menu_permissions": {"menu.email_security": state["access"]} if state["access"] else {}}

    async def base_context(request, user, *, extra=None):
        context = await main._build_public_context(request, extra=extra)
        context.update(current_user=user, user=user, is_super_admin=False, csrf_token="token",
                       menu_access={"menu.email_security": "read"}, current_path=request.url.path)
        return context

    async def list_domains(company_id):
        return [dict(row) for row in ROWS] if company_id == 42 else []

    async def check_company(company_id, domains=None):
        state["checked"].append((company_id, domains))

    async def record(**kwargs):
        state["audit"].append((kwargs["action"], kwargs["entity_id"], kwargs["metadata"]))

    monkeypatch.setattr(main, "_require_authenticated_user", authenticated)
    monkeypatch.setattr(main, "_get_effective_company_membership", membership)
    monkeypatch.setattr(main, "_build_base_context", base_context)
    async def get_settings(company_id):
        return dict(state["settings"])

    async def save_settings(company_id, *, now, **settings):
        state["settings"] = settings

    async def list_company_lookalikes(company_id):
        return [dict(row) for row in LOOKALIKES] if company_id == 42 and state["scanned"] else []

    async def last_scan(company_id):
        return state["scanned"]

    async def set_lookalike_ignored(company_id, lookalike_id, ignored):
        return next((row["lookalike"] for row in LOOKALIKES if company_id == 42 and row["id"] == lookalike_id), None)

    for function in (get_settings, save_settings, list_company_lookalikes, last_scan, set_lookalike_ignored):
        monkeypatch.setattr(routes.repo, function.__name__, function)
    monkeypatch.setattr(routes.repo, "list_domains", list_domains)
    monkeypatch.setattr(routes.service, "check_company", check_company)
    monkeypatch.setattr(routes.service, "start_company_check",
                        lambda company_id: state["checked"].append((company_id, None)) or True)
    monkeypatch.setattr(routes.audit_service, "record", record)
    return state


@pytest.mark.asyncio
async def test_list_shows_the_worst_domain_first(portal):
    html = (await routes.domains_page(_request())).body.decode()
    positions = [html.index(f'data-eds-item="{name}"') for name in ("bad.test", "new.test", "good.test")]
    assert positions == sorted(positions)
    assert "SPF: Fail" in html and "MTA-STS: Not needed" in html and "Not checked yet" in html
    assert "Not checked</" in html
    assert 'action="/email-security/check"' in html
    assert 'data-utc="2026-12-28T06:00:00Z"' in html
    assert 'href="/email-security" aria-current="page"' in html
    assert "data-eds-checking" not in html


@pytest.mark.asyncio
async def test_domain_page_shows_records_and_policy_and_escapes_dns_text(portal):
    html = (await routes.domain_page(_request("/email-security/bad.test"), "bad.test")).body.decode()
    assert html.index("v=spf1 mx ~all") < html.index("v=STSv1; id=1")
    assert "1 to publish or fix." in html
    assert "https://mta-sts.bad.test/.well-known/mta-sts.txt" in html
    assert "mx: mx.example.com" in html
    assert "<script>alert(1)" not in html and "&lt;script&gt;" in html


@pytest.mark.asyncio
async def test_unchecked_domain_page(portal):
    html = (await routes.domain_page(_request("/email-security/new.test"), "new.test")).body.decode()
    assert "hasn&#39;t been checked yet" in html or "hasn't been checked yet" in html


@pytest.mark.asyncio
async def test_empty_company(portal):
    portal["user"]["company_id"] = 43
    html = (await routes.domains_page(_request())).body.decode()
    assert "No email domains yet" in html and "/email-security/check" not in html


@pytest.mark.asyncio
async def test_read_access_views_but_cannot_check(portal):
    portal["access"] = "read"
    html = (await routes.domains_page(_request())).body.decode()
    assert 'action="/email-security/check"' not in html
    for call in (routes.check_all(_request()), routes.check_one(_request(), "bad.test"),
                 routes.api_check(_request(), "bad.test")):
        with pytest.raises(HTTPException) as error:
            await call
        assert error.value.status_code == 403
    assert portal["checked"] == []


@pytest.mark.asyncio
async def test_no_access(portal):
    portal["access"] = None
    for call in (routes.domains_page(_request()), routes.api_domains(_request()),
                 routes.download_policy(_request(), "bad.test")):
        with pytest.raises(HTTPException) as error:
            await call
        assert error.value.status_code == 403


@pytest.mark.asyncio
async def test_domains_of_other_companies_are_not_found(portal):
    for call in (routes.domain_page(_request(), "other.test"), routes.check_one(_request(), "other.test"),
                 routes.download_policy(_request(), "other.test"), routes.api_domain(_request(), "other.test"),
                 routes.api_check(_request(), "other.test")):
        with pytest.raises(HTTPException) as error:
            await call
        assert error.value.status_code == 404
    assert portal["checked"] == []


@pytest.mark.asyncio
async def test_checks_run_for_the_selected_company_and_are_audited(portal):
    everything = await routes.check_all(_request())
    assert everything.headers["location"].startswith("/email-security?checking=")
    one = await routes.check_one(_request(), "BAD.test")
    assert one.headers["location"] == "/email-security/bad.test"
    assert portal["checked"] == [(42, None), (42, ["bad.test"])]
    assert portal["audit"] == [("email_security.check", 42, {"domain": "all"}),
                               ("email_security.check", 42, {"domain": "bad.test"})]


@pytest.mark.asyncio
async def test_policy_download(portal):
    response = await routes.download_policy(_request(), "bad.test")
    assert response.body.decode() == POLICY
    assert response.media_type == "text/plain"
    assert response.headers["content-disposition"] == 'attachment; filename="mta-sts.txt"'
    with pytest.raises(HTTPException) as error:
        await routes.download_policy(_request(), "good.test")
    assert error.value.status_code == 404


@pytest.mark.asyncio
async def test_api_lists_results(portal):
    items = (await routes.api_domains(_request()))["items"]
    assert [item["domain"] for item in items] == ["good.test", "bad.test", "new.test"]
    assert items[1]["checked_at"] == items[0]["checked_at"] == "2026-12-28T06:00:00Z"
    json.dumps(items)


def _form(path, **fields):
    request = _request(path)
    request._form = fields
    return request


@pytest.mark.asyncio
async def test_alert_settings_are_saved_and_audited(portal):
    html = (await routes.domains_page(_request())).body.decode()
    assert 'data-modal-open="eds-settings-modal"' in html and 'action="/email-security/settings"' in html
    await routes.save_settings(_form("/email-security/settings", watch_lookalikes="on"))
    assert portal["settings"] == {"ticket_on_fail": False, "watch_lookalikes": True}
    assert portal["audit"] == [("email_security.settings", 42, portal["settings"])]
    assert (await routes.api_settings(_request())).model_dump() == portal["settings"]


@pytest.mark.asyncio
async def test_lookalikes_page(portal):
    html = (await routes.lookalikes_page(_request("/email-security/lookalikes"))).body.decode()
    assert html.index("g00d.test") < html.index("Ignored</h2>") < html.index("goood.test")
    assert "Can receive email" in html and 'action="/email-security/lookalikes/5"' in html
    portal["scanned"] = None
    assert "The first scan hasn" in (await routes.lookalikes_page(_request())).body.decode()
    portal["settings"]["watch_lookalikes"] = False
    assert "Turn on watching" in (await routes.lookalikes_page(_request())).body.decode()


@pytest.mark.asyncio
async def test_lookalikes_can_be_ignored_only_by_their_own_company(portal):
    response = await routes.update_lookalike(_form("/x", ignored="1"), 5)
    assert response.headers["location"] == "/email-security/lookalikes"
    assert portal["audit"] == [("email_security.lookalike", 42, {"lookalike": "g00d.test", "ignored": True})]
    portal["user"]["company_id"] = 43
    for call in (routes.update_lookalike(_form("/x", ignored="1"), 5),
                 routes.api_update_lookalike(_request(), 5, routes.LookalikeUpdate(ignored=True))):
        with pytest.raises(HTTPException) as error:
            await call
        assert error.value.status_code == 404


@pytest.mark.asyncio
async def test_read_access_cannot_change_settings_or_lookalikes(portal):
    portal["access"] = "read"
    html = (await routes.lookalikes_page(_request())).body.decode()
    assert "/email-security/settings" not in html and "/email-security/lookalikes/5" not in html
    settings = routes.AlertSettings(ticket_on_fail=False, watch_lookalikes=False)
    for call in (routes.save_settings(_form("/x")), routes.update_lookalike(_form("/x"), 5),
                 routes.api_save_settings(_request(), settings),
                 routes.api_update_lookalike(_request(), 5, routes.LookalikeUpdate(ignored=True))):
        with pytest.raises(HTTPException) as error:
            await call
        assert error.value.status_code == 403


@pytest.mark.asyncio
async def test_lockdown_records_are_listed_once(portal, monkeypatch):
    spf = rules._record("park.test", "TXT", "park.test", "v=spf1 -all", "add", "Note")
    dmarc = rules._record("park.test", "TXT", "_dmarc.park.test", "v=DMARC1; p=none", "add", "Note")
    parked = lockdown("park.test", rules.ABSENT, rules.ABSENT, rules.ABSENT, None, rules.ABSENT, addresses=[])

    async def list_domains(company_id):
        return [{"domain": "park.test", "status": "fail", "checked_at": None,
                 "result": {"checks": [_check("spf", "fail", [spf]), _check("dmarc", "fail", [dmarc])], "policy": None, "lockdown": parked}}]

    monkeypatch.setattr(routes.repo, "list_domains", list_domains)
    html = (await routes.domain_page(_request("/email-security/park.test"), "park.test")).body.decode()
    assert "Is this domain used for email?" in html
    assert html.count("<code>v=spf1 -all</code>") == 1
    # It may still be in use, so the gentler policy is offered too.
    assert "instead of the records below" in html and "<code>v=DMARC1; p=none</code>" in html
    parked["declared"] = True
    html = (await routes.domain_page(_request("/email-security/park.test"), "park.test")).body.decode()
    assert "Finish locking down" in html and "DNS records</h2>" not in html


def test_fixed_paths_come_before_the_domain_path():
    paths = [(method, route.path) for route in routes.router.routes for method in route.methods]
    for prefix, names in (("/email-security", ("lookalikes",)), ("/api/email-security", ("lookalikes", "settings"))):
        for name in names:
            assert paths.index(("GET", f"{prefix}/{name}")) < paths.index(("GET", f"{prefix}/{{domain}}"))


def test_progress_only_follows_a_check_that_just_started():
    now = int(datetime.now(timezone.utc).timestamp())
    assert routes._checking_since(_request(query=f"checking={now - 5}"))
    for value in ("", "x", str(now - 9999), str(now + 999), "9" * 40):
        assert routes._checking_since(_request(query=f"checking={value}")) is None


def test_every_status_and_record_state_can_be_shown():
    assert set(routes.STATUS_VARIANTS) == set(rules.STATUS_LABELS)
    assert set(routes.CHECK_PURPOSES) == set(rules.CHECK_NAMES)


def test_pack_menu_and_permission():
    from app.repositories.sidebar_preferences import build_default_sidebar_preferences
    from app.security.menu_permissions import menu_has_access
    from app.services import email_security as service

    declared = {(method, route.path) for router in PACK.routers for route in router.routes for method in route.methods}
    assert {("GET", "/email-security"), ("POST", "/email-security/check"), ("GET", "/email-security/{domain}"),
            ("POST", "/email-security/{domain}/check"), ("GET", "/email-security/{domain}/mta-sts.txt"),
            ("GET", "/api/email-security"), ("POST", "/api/email-security/{domain}/check")} <= declared
    assert PACK.background_jobs == (service.schedule_job,)
    assert "/email-security" in json.dumps(build_default_sidebar_preferences())
    assert menu_has_access({"menu.email_security": "read"}, "menu.email_security")
    assert not menu_has_access({"menu.email_security": "read"}, "menu.email_security", write=True)
