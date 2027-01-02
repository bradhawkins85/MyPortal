"""Microsoft 365 apps: access, company scoping, the pages, API and menu."""

from datetime import datetime

import pytest
from fastapi import HTTPException
from starlette.datastructures import FormData
from starlette.requests import Request

from app.core.features import FeaturePack
from app.features.m365_apps import PACK, alert_list_routes, routes
from app.repositories import m365_apps as repo
from app.security.menu_permissions import MENU_PERMISSIONS

PAGE = "/m365/apps"
LIST_PAGE = f"{PAGE}/alert-list"
BAD_ID = "99999999-9999-9999-9999-999999999999"


def _row(row_id, name="Mail Sync", **changes):
    return {"id": row_id, "company_id": 42, "object_id": f"object-{row_id}", "app_id": f"app-{row_id}", "name": name,
            "publisher": None, "origin": "external", "enabled": 1, "microsoft_disabled": 0, "already_there": 1,
            "first_seen_at": "2027-01-01 06:00:00", "removed_at": None, "reported_at": "2027-01-01 06:00:00",
            "ticket_id": None, **changes}


def _request(path=PAGE, query="", form=None):
    request = Request({"type": "http", "method": "GET", "path": path, "headers": [], "query_string": query.encode(),
                       "client": ("127.0.0.1", 1), "server": ("test", 80), "scheme": "http"})
    if form is not None:
        request._form = FormData(form)
    return request


@pytest.fixture
def portal(monkeypatch):
    """The real pages and permission rules, with the signed-in user and data faked."""
    import app.main as main

    bad = _row(1, "Bad <script>alert(1)</script>", app_id=BAD_ID, already_there=0, ticket_id=101,
               first_seen_at=datetime(2027, 1, 2, 6, 5))
    state = {"access": "write", "user": {"id": 7, "company_id": 42, "is_super_admin": False}, "connected": True,
             "new_apps": "ticket", "check": {"state": "ok", "checked_at": datetime(2027, 1, 2, 7), "read_at": "2027-01-02 07:00:00"},
             "apps": [_row(3, "Aaa", origin="microsoft", publisher="Microsoft"), _row(4, "Zed", enabled=0), bad,
                      _row(5, "Gone", removed_at="2027-01-02 06:00:00")],
             "listed": [{**bad, "entry_id": 9, "company_name": "Acme & Co", "alert_ticket_id": 101}],
             "entries": [{"id": 9, "match_type": "app_id", "match_value": BAD_ID, "reason": "Stolen <b>key</b>",
                          "created_at": "2027-01-02 06:00:00"}],
             "started": [], "applied": 0, "audit": [], "saved": []}

    async def authenticated(request):
        return state["user"], None

    async def membership(request, user_id, company_id):
        return {"menu_permissions": {routes.PERMISSION: state["access"]} if state["access"] else {}}

    async def base_context(request, user, *, extra=None):
        context = await main._build_public_context(request, extra=extra)
        context.update(current_user=user, user=user, is_super_admin=user["is_super_admin"], csrf_token="token",
                       menu_access={routes.PERMISSION: "read"}, current_path=request.url.path)
        return context

    async def list_apps(company_id, *, include_removed=False):
        return [dict(row) for row in state["apps"] if include_removed or not row["removed_at"]] if company_id == 42 else []

    async def list_listed_apps_of(company_id):
        return state["listed"] if company_id == 42 else []

    async def list_listed_apps():
        return state["listed"]

    async def list_entries():
        return state["entries"]

    async def get_entry(entry_id):
        return next((entry for entry in state["entries"] if entry["id"] == entry_id), None)

    async def find_entry(match_type, match_value):
        return next((entry for entry in state["entries"]
                     if (entry["match_type"], entry["match_value"]) == (match_type, match_value)), None)

    async def add_entry(match_type, match_value, reason, *, created_by, now):
        state["saved"].append((None, match_type, match_value, reason))
        return 10

    async def update_entry(entry_id, match_type, match_value, reason):
        state["saved"].append((entry_id, match_type, match_value, reason))

    async def delete_entry(entry_id):
        state["saved"].append((entry_id, "deleted"))

    async def find_matches(match_type, match_value, *, limit=500):
        state["looked_for"] = match_type, match_value
        return state["listed"]

    async def search_all_companies(query, *, limit=500):
        state["looked_for"] = query
        return state["listed"]

    async def get_check(company_id):
        return state["check"]

    async def get_new_apps_setting(company_id):
        return state["new_apps"]

    async def save_new_apps_setting(company_id, new_apps, now):
        state["saved"].append((company_id, new_apps))

    async def is_connected(company_id):
        return state["connected"]

    async def record(**kwargs):
        state["audit"].append((kwargs["action"], kwargs["entity_id"]))

    monkeypatch.setattr(main, "_require_authenticated_user", authenticated)
    monkeypatch.setattr(main, "_get_effective_company_membership", membership)
    monkeypatch.setattr(main, "_build_base_context", base_context)
    for function in (list_apps, list_listed_apps_of, list_listed_apps, list_entries, get_entry, find_entry, add_entry,
                     update_entry, delete_entry, find_matches, search_all_companies, get_check, get_new_apps_setting,
                     save_new_apps_setting, is_connected):
        monkeypatch.setattr(repo, function.__name__, function)
    monkeypatch.setattr(routes.service, "start_company_check", lambda company_id: state["started"].append(company_id) or True)
    monkeypatch.setattr(routes.service, "start_alert_list_check", lambda: state.update(applied=state["applied"] + 1))
    monkeypatch.setattr(routes.audit_service, "record", record)
    return state


async def _html(query=""):
    return (await routes.apps_page(_request(query=query))).body.decode()


# ------------------------------------------------------------- company's apps


@pytest.mark.asyncio
async def test_page_lists_the_apps(portal):
    html = await _html("q=zed")
    assert "Bad &lt;script&gt;" in html and "<script>alert(1)" not in html
    assert f"<code>{BAD_ID}</code>" in html and 'href="/tickets/101"' in html
    # On the alert list first, then other apps, Microsoft's own, and removed ones.
    names = [html.index(f'data-value="{name}') for name in ("Bad", "Zed", "Aaa", "Gone")]
    assert names == sorted(names)
    assert "On the alert list" in html and "Sign-in off" in html and "At the first check" in html
    assert 'data-utc="2027-01-02T06:05:00Z"' in html and 'value="zed"' in html
    assert f'href="{PAGE}" aria-current="page"' in html
    # The list for all companies is for super admins.
    assert LIST_PAGE not in html and "Stolen" not in html
    # Searching, sorting and paging need the shared table script.
    assert "/static/js/tables.js" in html


@pytest.mark.asyncio
async def test_super_admins_can_add_an_app_to_the_alert_list(portal):
    portal["user"]["is_super_admin"] = True
    html = await _html()
    assert f'href="{LIST_PAGE}?add=app-4"' in html and f"{LIST_PAGE}?add={BAD_ID}" not in html


@pytest.mark.asyncio
@pytest.mark.parametrize("changes,text", [
    ({"connected": False, "check": None}, "Microsoft 365 isn't connected"),
    ({"check": None}, "The first check hasn't finished"),
    ({"check": {"state": "blocked", "checked_at": "2027-01-02 07:00:00", "read_at": None}}, "Application.Read.All"),
])
async def test_without_apps(portal, changes, text):
    portal.update(apps=[], listed=[], **changes)
    assert text in (await _html()).replace("&#39;", "'")


@pytest.mark.asyncio
async def test_a_link_for_another_company_offers_to_switch(portal, monkeypatch):
    async def accessible(user):
        return [{"company_id": 42, "company_name": "Acme"}, {"company_id": 43, "company_name": "Other <b>Co</b>"}]

    monkeypatch.setattr(routes.company_access, "list_accessible_companies", accessible)
    html = await _html("company=43")
    assert "These apps are for Other &lt;b&gt;Co&lt;/b&gt;" in html and 'name="companyId" value="43"' in html
    assert f'name="returnUrl" value="{PAGE}"' in html and BAD_ID not in html
    assert (await routes.apps_page(_request(query="company=42"))).status_code == 303
    assert BAD_ID in await _html("company=99")


@pytest.mark.asyncio
async def test_api_finds_apps_by_name_or_id(portal):
    async def names(**options):
        return [item["name"][:3] for item in (await routes.api_apps(_request(), **options))["items"]]

    assert await names() == ["Bad", "Zed", "Aaa"]
    assert await names(include_removed=True) == ["Bad", "Zed", "Aaa", "Gon"]
    assert await names(q=" ZE ") == ["Zed"] and await names(q="99999999-") == ["Bad"] and await names(q="object-3") == ["Aaa"]
    body = await routes.api_apps(_request())
    assert body["state"] == "ok" and body["checked_at"] == body["read_at"] == "2027-01-02T07:00:00Z"
    portal["user"]["company_id"] = 43
    assert await names() == []


@pytest.mark.asyncio
async def test_read_access_views_but_cannot_change(portal):
    portal["access"] = "read"
    html = await _html()
    assert "m365-app-settings" not in html and f'action="{PAGE}/check"' not in html
    for call in (routes.check_now(_request()), routes.save_settings(_request()), routes.api_check(_request()),
                 routes.api_save_settings(_request(), routes.AppSettings(new_apps="off"))):
        with pytest.raises(HTTPException) as error:
            await call
        assert error.value.status_code == 403
    assert portal["started"] == [] and portal["saved"] == []


@pytest.mark.asyncio
async def test_no_access(portal):
    portal["access"] = None
    for call in (routes.apps_page(_request()), routes.api_apps(_request()), routes.api_settings(_request())):
        with pytest.raises(HTTPException) as error:
            await call
        assert error.value.status_code == 403


@pytest.mark.asyncio
async def test_settings_and_check_now(portal):
    await routes.save_settings(_request(form={"new_apps": "notify"}))
    await routes.save_settings(_request(form={"new_apps": "email"}))
    assert portal["saved"] == [(42, "notify")]
    location = (await routes.check_now(_request())).headers["location"]
    assert location.startswith(f"{PAGE}?checking=") and portal["started"] == [42]
    assert "data-mapp-checking=" in await _html(location.partition("?")[2])
    assert "data-mapp-checking=" not in await _html("checking=1")
    assert portal["audit"] == [("m365_apps.settings", 42), ("m365_apps.check", 42)]


# ----------------------------------------------------------------- alert list


@pytest.mark.asyncio
async def test_the_alert_list_is_for_super_admins(portal):
    payload = alert_list_routes.AlertListEntry(match_type="name", match_value="Bad")
    request = _request(LIST_PAGE, form={})
    for call in (alert_list_routes.alert_list_page(request), alert_list_routes.add_entry(request),
                 alert_list_routes.update_entry(request, 9), alert_list_routes.delete_entry(request, 9),
                 alert_list_routes.api_list(request), alert_list_routes.api_search(request, q="bad"),
                 alert_list_routes.api_preview(request, "name", "Bad"), alert_list_routes.api_add(request, payload),
                 alert_list_routes.api_update(request, 9, payload), alert_list_routes.api_delete(request, 9)):
        with pytest.raises(HTTPException) as error:
            await call
        assert error.value.status_code == 403
    assert portal["saved"] == [] and portal["audit"] == []


@pytest.fixture
def admin(portal):
    portal["user"]["is_super_admin"] = True
    return portal


@pytest.mark.asyncio
async def test_alert_list_page(admin):
    html = (await alert_list_routes.alert_list_page(_request(LIST_PAGE))).body.decode()
    assert "Active at 1 company" in html and "Acme &amp; Co" in html and "Stolen &lt;b&gt;key" in html
    assert 'href="/tickets/101"' in html and "data-modal-autoopen" not in html
    html = (await alert_list_routes.alert_list_page(_request(LIST_PAGE), add='"><b>')).body.decode()
    assert "data-modal-autoopen" in html and 'value="&#34;&gt;&lt;b&gt;"' in html
    assert " more.</li>" not in html
    admin.update(listed=admin["listed"] * 27)
    html = (await alert_list_routes.alert_list_page(_request(LIST_PAGE))).body.decode()
    assert f"And {len(admin['listed']) - 25} more.</li>" in html
    admin.update(entries=[], listed=[])
    assert "No apps on the alert list" in (await alert_list_routes.alert_list_page(_request(LIST_PAGE))).body.decode()


@pytest.mark.asyncio
async def test_changing_the_alert_list(admin):
    form = {"match_type": "contains", "match_value": " Evil  app ", "reason": " "}
    response = await alert_list_routes.add_entry(_request(LIST_PAGE, form=form))
    assert response.headers["location"] == LIST_PAGE
    await alert_list_routes.update_entry(_request(LIST_PAGE, form={"match_type": "app_id", "match_value": BAD_ID.upper()}), 9)
    await alert_list_routes.delete_entry(_request(LIST_PAGE), 9)
    assert admin["saved"] == [(None, "contains", "Evil app", None), (9, "app_id", BAD_ID, None), (9, "deleted")]
    assert admin["applied"] == 2
    assert admin["audit"] == [
        ("m365_apps.alert_list.add", 10), ("m365_apps.alert_list.update", 9), ("m365_apps.alert_list.remove", 9)]
    with pytest.raises(HTTPException) as error:
        await alert_list_routes.update_entry(_request(LIST_PAGE, form=form), 77)
    assert error.value.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("match_type,value,problem", [
    ("app_id", "not-an-id", "Enter the whole app ID"), ("app_id", BAD_ID, "already on the alert list"),
    ("name", "  ", "Enter the app&#39;s name"), ("contains", "ab", "at least 3 characters"),
    ("other", "abc", "Check the app ID or name"), ("name", "x" * 256, "Check the app ID or name"),
])
async def test_an_entry_that_cannot_be_saved_keeps_what_was_typed(admin, match_type, value, problem):
    form = {"match_type": match_type, "match_value": value, "reason": "Because <b>"}
    response = await alert_list_routes.add_entry(_request(LIST_PAGE, form=form))
    html = response.body.decode()
    assert response.status_code == 422 and problem in html and "data-modal-autoopen" in html
    assert "Because &lt;b&gt;</textarea>" in html and admin["saved"] == [] and admin["applied"] == 0


@pytest.mark.asyncio
async def test_alert_list_api(admin):
    request = _request(LIST_PAGE)
    entry, = (await alert_list_routes.api_list(request))["items"]
    assert entry["active_companies"] == 1 and entry["apps"][0]["company"] == "Acme & Co"
    preview = await alert_list_routes.api_preview(request, "app_id", BAD_ID.upper())
    assert admin["looked_for"] == ("app_id", BAD_ID) and preview["companies"] == 1 and preview["items"][0]["active"]
    with pytest.raises(HTTPException) as error:
        await alert_list_routes.api_preview(request, "contains", "ab")
    assert error.value.status_code == 422 and "at least 3" in error.value.detail
    assert (await alert_list_routes.api_search(request, q=" bad "))["companies"] == 1 and admin["looked_for"] == "bad"
    payload = alert_list_routes.AlertListEntry(match_type="app_id", match_value=BAD_ID, reason="Same one")
    with pytest.raises(HTTPException) as error:
        await alert_list_routes.api_add(request, payload)
    assert error.value.status_code == 409
    assert (await alert_list_routes.api_update(request, 9, payload))["reason"] == "Same one"
    await alert_list_routes.api_delete(request, 9)
    with pytest.raises(HTTPException) as error:
        await alert_list_routes.api_delete(request, 8)
    assert error.value.status_code == 404


def test_pack_and_permission():
    assert isinstance(PACK, FeaturePack) and PACK.slug == "m365_apps" and len(PACK.background_jobs) == 1
    assert routes.PERMISSION in {permission.key for permission in MENU_PERMISSIONS}
