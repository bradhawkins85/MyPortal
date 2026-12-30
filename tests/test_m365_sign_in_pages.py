"""Microsoft 365 sign-in alerts: access, company scoping, the page, API and menu."""

from datetime import datetime

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from starlette.datastructures import FormData
from starlette.requests import Request

from app.core.features import FeaturePack
from app.features.m365_sign_in_alerts import PACK, routes
from app.repositories import m365_sign_in_alerts as repo
from app.security.menu_permissions import MENU_PERMISSIONS

PAGE = "/m365/sign-in-alerts"


def _row(alert_id, kind="new_country", **changes):
    return {"id": alert_id, "company_id": 42, "kind": kind, "user_name": "Ann <script>alert(1)</script>",
            "principal_name": "ann@example.com", "summary": "Signed in from Nigeria for the first time.",
            "details": {"IP address": "203.0.113.5"}, "occurred_at": datetime(2026, 12, 30, 6, 5), "ended_at": None,
            "ticket_id": 101, "reviewed_at": None, **changes}


def _request(query="", form=None):
    request = Request({"type": "http", "method": "GET", "path": PAGE, "headers": [], "query_string": query.encode(),
                       "client": ("127.0.0.1", 1), "server": ("test", 80), "scheme": "http"})
    if form is not None:
        request._form = FormData(form)
    return request


@pytest.fixture
def portal(monkeypatch):
    """The real page and permission rules, with the signed-in user and data faked."""
    import app.main as main

    state = {"access": "write", "user": {"id": 7, "company_id": 42, "is_super_admin": False}, "connected": True,
             "settings": {"enabled": True, "open_tickets": True, "expected_countries": ["AU"]}, "started": [], "audit": [],
             "alerts": [_row(1), _row(2, "forwarding", ended_at="2026-12-30 07:00:00")],
             "reviewed": [_row(3, reviewed_at="2026-12-30 08:00:00")],
             "checks": {"sign_ins": {"state": "blocked", "checked_at": "2026-12-30 06:00:00"},
                        "changes": {"state": "ok", "checked_at": datetime(2026, 12, 30, 6, 0)}}}

    async def authenticated(request):
        return state["user"], None

    async def membership(request, user_id, company_id):
        return {"menu_permissions": {routes.PERMISSION: state["access"]} if state["access"] else {}}

    async def base_context(request, user, *, extra=None):
        context = await main._build_public_context(request, extra=extra)
        context.update(current_user=user, user=user, is_super_admin=False, csrf_token="token",
                       menu_access={routes.PERMISSION: "read"}, current_path=request.url.path)
        return context

    async def list_alerts(company_id, *, reviewed, limit=500):
        return [dict(row) for row in state["reviewed" if reviewed else "alerts"]] if company_id == 42 else []

    async def list_checks(company_id):
        return state["checks"] if company_id == 42 else {}

    async def get_settings(company_id):
        return dict(state["settings"])

    async def save_settings(company_id, *, now, **settings):
        state["saved"] = company_id, settings

    async def known_countries(company_id):
        return {"ann": {"NZ": "2026-12-30 06:00:00"}}

    async def is_connected(company_id):
        return state["connected"]

    async def set_reviewed(company_id, alert_id, *, user_id, now):
        state["reviewed_at"] = now
        return "Ann" if company_id == 42 and alert_id == 1 else None

    async def record(**kwargs):
        state["audit"].append((kwargs["action"], kwargs["entity_id"], kwargs["metadata"]))

    monkeypatch.setattr(main, "_require_authenticated_user", authenticated)
    monkeypatch.setattr(main, "_get_effective_company_membership", membership)
    monkeypatch.setattr(main, "_build_base_context", base_context)
    for function in (list_alerts, list_checks, get_settings, save_settings, known_countries, is_connected, set_reviewed):
        monkeypatch.setattr(repo, function.__name__, function)
    monkeypatch.setattr(routes.service, "start_company_check", lambda company_id: state["started"].append(company_id) or True)
    monkeypatch.setattr(routes.audit_service, "record", record)
    return state


async def _html(query=""):
    return (await routes.alerts_page(_request(query))).body.decode()


@pytest.mark.asyncio
async def test_page_shows_alerts_and_what_could_be_read(portal):
    html = await _html()
    assert "Ann &lt;script&gt;" in html and "<script>alert(1)" not in html
    assert 'href="/tickets/101"' in html and 'data-utc="2026-12-30T06:05:00Z"' in html
    assert "No longer there" in html and "Undo review" in html
    assert "This tenant needs Microsoft Entra ID P1" in html and "Not checked yet" in html
    assert "which never count as new: Australia." in html
    assert f'href="{PAGE}" aria-current="page"' in html
    # Countries that are chosen or in use come first.
    assert html.index('value="AU" checked') < html.index('value="NZ"') < html.index('value="AF"')
    assert "data-msa-checking" not in html


@pytest.mark.asyncio
@pytest.mark.parametrize("changes,text", [
    ({"connected": False}, "Microsoft 365 isn&#39;t connected"),
    ({"settings": {"enabled": False, "open_tickets": True, "expected_countries": []}}, "Sign-in alerts are off"),
    ({"checks": {}}, "The first check hasn&#39;t finished"),
    ({}, "Nothing to review"),
])
async def test_empty_states(portal, changes, text):
    portal.update(alerts=[], reviewed=[], **changes)
    assert text in (await _html()).replace("isn't", "isn&#39;t").replace("hasn't", "hasn&#39;t")


@pytest.fixture
def companies(monkeypatch):
    async def accessible(user):
        return [{"company_id": 42, "company_name": "Acme"}, {"company_id": 43, "company_name": "Other <b>Co</b>"}]

    monkeypatch.setattr(routes.company_access, "list_accessible_companies", accessible)


@pytest.mark.asyncio
async def test_a_link_for_another_company_offers_to_switch(portal, companies):
    html = await _html("company=43")
    assert "These alerts are for Other &lt;b&gt;Co&lt;/b&gt;" in html and "Switch to Other &lt;b&gt;Co&lt;/b&gt;" in html
    assert 'action="/switch-company"' in html and 'name="companyId" value="43"' in html
    assert f'name="returnUrl" value="{PAGE}"' in html and 'name="_csrf"' in html
    # Nothing of the selected company, which isn't the one the link is about.
    assert "Mark reviewed" not in html and f'action="{PAGE}/check"' not in html and "ann@example.com" not in html


@pytest.mark.asyncio
async def test_a_link_for_the_selected_company_opens_its_alerts(portal, companies):
    response = await routes.alerts_page(_request("company=42"))
    assert response.status_code == 303 and response.headers["location"] == PAGE


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["company=99", "company=x", "company="])
async def test_a_link_for_an_unknown_company_shows_the_selected_one(portal, companies, query):
    html = await _html(query)
    assert "Mark reviewed" in html and "These alerts are for" not in html


@pytest.mark.asyncio
async def test_read_access_views_but_cannot_change(portal):
    portal["access"] = "read"
    html = await _html()
    assert "Mark reviewed" not in html and "msa-settings-modal" not in html and f'action="{PAGE}/check"' not in html
    settings = routes.AlertSettings(enabled=False, open_tickets=False)
    for call in (routes.check_now(_request()), routes.review_alert(_request(), 1), routes.save_settings(_request()),
                 routes.api_check(_request()), routes.api_review(_request(), 1, routes.ReviewUpdate(reviewed=True)),
                 routes.api_save_settings(_request(), settings)):
        with pytest.raises(HTTPException) as error:
            await call
        assert error.value.status_code == 403
    assert portal["started"] == [] and portal["audit"] == [] and "saved" not in portal


@pytest.mark.asyncio
async def test_no_access(portal):
    portal["access"] = None
    for call in (routes.alerts_page(_request()), routes.api_alerts(_request()), routes.api_settings(_request())):
        with pytest.raises(HTTPException) as error:
            await call
        assert error.value.status_code == 403


@pytest.mark.asyncio
async def test_reviewing(portal):
    response = await routes.review_alert(_request(form={"reviewed": "1"}), 1)
    assert response.headers["location"] == PAGE and portal["reviewed_at"] is not None
    await routes.api_review(_request(), 1, routes.ReviewUpdate(reviewed=False))
    assert portal["reviewed_at"] is None
    assert [entry[2]["reviewed"] for entry in portal["audit"]] == [True, False]
    portal["user"]["company_id"] = 43
    with pytest.raises(HTTPException) as error:
        await routes.review_alert(_request(form={"reviewed": "1"}), 1)
    assert error.value.status_code == 404


@pytest.mark.asyncio
async def test_settings_are_validated_and_audited(portal):
    form = [("enabled", "on"), ("expected_countries", "nz"), ("expected_countries", "AU")]
    await routes.save_settings(_request(form=form))
    expected = {"enabled": True, "open_tickets": False, "expected_countries": ["AU", "NZ"]}
    assert portal["saved"] == (42, expected)
    assert portal["audit"] == [("m365_sign_in_alerts.settings", 42, expected)]
    del portal["saved"]
    await routes.save_settings(_request(form=[("expected_countries", "Atlantis")]))
    assert "saved" not in portal
    with pytest.raises(ValidationError):
        routes.AlertSettings(enabled=True, open_tickets=True, expected_countries=["ZZ"])


@pytest.mark.asyncio
async def test_check_now(portal):
    response = await routes.check_now(_request())
    location = response.headers["location"]
    assert location.startswith(f"{PAGE}?checking=") and portal["started"] == [42]
    assert "data-msa-checking=" in await _html(location.partition("?")[2])
    for query in ("checking=1", "checking=x", "checking=99999999999999999999"):
        assert "data-msa-checking=" not in await _html(query)


@pytest.mark.asyncio
async def test_api_lists_alerts_and_sources(portal):
    body = await routes.api_alerts(_request())
    assert [item["id"] for item in body["items"]] == [1, 2] and body["items"][1]["ended_at"] == "2026-12-30T07:00:00Z"
    assert [source["state"] for source in body["sources"]] == ["blocked", "ok", None, None, None]
    assert [item["id"] for item in (await routes.api_alerts(_request(), reviewed=True))["items"]] == [3]


def test_pack_and_permission():
    assert isinstance(PACK, FeaturePack) and PACK.slug == "m365_sign_in_alerts" and len(PACK.background_jobs) == 1
    assert routes.PERMISSION in {permission.key for permission in MENU_PERMISSIONS}
    assert set(routes.SOURCES) == set(routes.service.READERS)
    assert set(routes.KIND_VARIANTS) == set(routes.rules.KIND_LABELS)
