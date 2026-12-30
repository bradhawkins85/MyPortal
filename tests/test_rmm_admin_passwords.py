"""Local admin passwords: making one, never losing one, who can see it, and the pages."""

from __future__ import annotations

import base64
import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api.routes import vault as vault_routes
from app.core.config import get_settings
from app.core.database import Database
from app.features.rmm import PACK, admin_password_routes as routes, vault_access
from app.repositories import credential_features, rmm as rmm_repo, rmm_admin_passwords as repo, vault as vault_repo
from app.services import rmm_admin_passwords as service, rmm_automation, rmm_scripts
from app.services.rmm_scripts import RunRequestError
from tests.test_rmm_recovery_keys import VAULT_TABLES, request as make_request
from tests.test_rmm_scripts import _enrol, anyio_backend, sqlite_db  # noqa: F401 - fixtures

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 30, 9)
SETTINGS = {**repo.DEFAULTS, "is_enabled": True}


def request(path="/rmm/admin-passwords", method="GET", body=b"", state=None):
    return make_request(path, method, body, state)


@pytest.fixture
async def portal(sqlite_db, monkeypatch):
    await sqlite_db.conn.executescript(VAULT_TABLES)
    sql = (ROOT / "migrations" / "694_rmm_admin_passwords.sql").read_text()
    await sqlite_db.conn.executescript(Database()._adapt_sql_for_sqlite(sql))
    for module in (repo, vault_repo, credential_features):
        monkeypatch.setattr(module, "db", sqlite_db)
    settings = get_settings()
    monkeypatch.setattr(settings, "vault_keys", "one:" + base64.b64encode(b"k" * 32).decode())
    monkeypatch.setattr(settings, "vault_active_key_id", "one")
    clock = {"now": NOW}
    monkeypatch.setattr(service, "utcnow", lambda: clock["now"])
    _result, agent = await _enrol(sqlite_db)
    await sqlite_db.execute("UPDATE rmm_agents SET last_seen_utc = %s", (NOW,))
    await credential_features.set_enabled(1, enabled=True, actor_id=None)
    await service.save_settings(1, SETTINGS, user_id=None)
    portal = SimpleNamespace(db=sqlite_db, agent=agent, clock=clock, settings=settings)

    async def advance(**time):
        clock["now"] += timedelta(**time)
        await sqlite_db.execute("UPDATE rmm_agents SET last_seen_utc = %s", (clock["now"],))

    portal.advance = advance
    yield portal


async def queue(portal):
    """Queue a change; return its run id and the password it carries."""
    run_id = await service.queue_change(portal.agent)
    run = await portal.db.fetch_one("SELECT * FROM rmm_script_runs WHERE id = %s", (run_id,))
    env = json.loads(rmm_scripts.decrypt_secret(run["payload_encrypted"], allow_plaintext=False))["env"]
    return run_id, env["MYPORTAL_ADMIN_PASSWORD"]


async def finish(portal, run_id, status="set", run_status="completed", **report):
    """End a run the way its device reported it. ``status=None`` is a run without a result."""
    await portal.db.execute("UPDATE rmm_script_runs SET status = %s WHERE id = %s", (run_status, run_id))
    if status is None:
        return None
    payload = {"status": status, "account": "MyPortalAdmin", "disabled": False, "message": "", **report}
    stdout = "Working\n" + service.MARKER + base64.b64encode(json.dumps(payload).encode()).decode() + "\nDone\n"
    return await service.capture(portal.agent, {"id": run_id, "run_source": service.RUN_SOURCE, "company_id": 1}, stdout)


async def change(portal):
    run_id, password = await queue(portal)
    await finish(portal, run_id)
    return password


async def account(company_id=1):
    [row] = await repo.list_accounts(company_id)
    return row


async def shown(portal):
    revealed = await service.reveal(1, (await account())["id"], user_id=1)
    return revealed["passwords"]


async def due(portal):
    agents = await repo.list_agents_due(run_source=service.RUN_SOURCE, now=portal.clock["now"],
                                        seen_after=portal.clock["now"] - timedelta(minutes=5), limit=10)
    return [int(agent["id"]) for agent in agents]


# --------------------------------------------------------------------------- #
# Passwords and settings
# --------------------------------------------------------------------------- #


def test_generated_passwords_are_strong_and_readable():
    passwords = {service.generate_password() for _ in range(300)}
    assert len(passwords) == 300
    for password in passwords:
        assert [len(group) for group in password.split("-")] == [4] * 5
        assert any(c.isupper() for c in password) and any(c.islower() for c in password) and any(c.isdigit() for c in password)
        assert not set(password) & set("0O1lIio")


@pytest.mark.parametrize("change,message", [
    ({"account_kind": "root"}, "Choose which account"), ({"account_name": "Administrator"}, "account name"),
    ({"account_name": "a" * 21}, "account name"), ({"account_name": "bad name"}, "account name"),
    ({"account_name": 'x"\\y'}, "account name"), ({"account_name": "name\n"}, None), ({"change_days": "1"}, "when passwords change"),
    ({"after_view_hours": "x"}, "when passwords change"), ({}, None),
    ({"account_kind": "builtin", "account_name": "Administrator"}, None)])
def test_settings_are_checked(change, message):
    form = {"is_enabled": "1", "account_kind": "managed", "account_name": "ITadmin", "change_days": "30", "after_view_hours": "8", **change}
    if message:
        with pytest.raises(ValueError, match=message):
            service.clean_settings(form)
    else:
        assert "\n" not in service.clean_settings(form)["account_name"]


@pytest.mark.anyio
async def test_a_shorter_schedule_applies_to_current_passwords(portal):
    await change(portal)
    assert str((await account())["change_after"]).startswith("2027-01-29")
    await service.save_settings(1, {**SETTINGS, "change_days": 7}, user_id=None)
    assert str((await account())["change_after"]).startswith("2027-01-06")
    await service.save_settings(1, {**SETTINGS, "change_days": 90}, user_id=None)
    assert str((await account())["change_after"]).startswith("2027-01-06")


# --------------------------------------------------------------------------- #
# Changing a password
# --------------------------------------------------------------------------- #


@pytest.mark.anyio
async def test_the_password_is_saved_before_its_sent_and_only_in_the_vault(portal):
    run_id, password = await queue(portal)
    row = await account()
    assert await vault_repo.reveal(1, row["credential_id"]) == (1, password)
    assert row["confirmed_version"] is None and not (await service.company_report(1))["rows"][0]["can_show"]
    assert await service.queue_change(portal.agent) is None  # one at a time

    assert await finish(portal, run_id) == "Working\nDone\n"
    row = await account()
    assert (row["confirmed_version"], row["last_result"], row["account_name"]) == (1, "set", "MyPortalAdmin")
    assert await shown(portal) == [password]
    await portal.db.execute("UPDATE rmm_script_runs SET payload_encrypted = NULL", ())
    tables = await portal.db.fetch_all("SELECT name FROM sqlite_master WHERE type = 'table'")
    assert password not in str([await portal.db.fetch_all(f'SELECT * FROM "{table["name"]}"') for table in tables])


@pytest.mark.anyio
async def test_a_lost_result_keeps_both_passwords(portal):
    old = await change(portal)
    run_id, new = await queue(portal)
    assert await shown(portal) == [old]  # still in the queue, so the device can't have it
    await portal.db.execute("UPDATE rmm_script_runs SET status = 'dispatched' WHERE id = %s", (run_id,))
    assert await shown(portal) == [old, new]
    await finish(portal, run_id, None, "timed_out")
    assert await shown(portal) == [old, new]
    assert (await service.company_report(1))["rows"][0]["label"] == "Not confirmed"

    # The next try sends the same password again, so there's never a third.
    again, resent = await queue(portal)
    assert resent == new
    await finish(portal, again)
    assert await shown(portal) == [new] and (await account())["confirmed_version"] == 2


@pytest.mark.anyio
async def test_a_late_result_still_counts(portal):
    old = await change(portal)
    first, new = await queue(portal)
    await finish(portal, first, None, "timed_out")
    second, _ = await queue(portal)
    await finish(portal, first)
    assert await shown(portal) == [new]
    await finish(portal, second)  # its attempt is already settled
    assert await shown(portal) == [new] and old != new


@pytest.mark.anyio
@pytest.mark.parametrize("run_status", ["expired", "cancelled"])
async def test_a_change_the_device_never_collected_isnt_offered(portal, run_status):
    old = await change(portal)
    run_id, _new = await queue(portal)
    await finish(portal, run_id, None, run_status)
    assert await shown(portal) == [old]


@pytest.mark.anyio
async def test_a_refused_change_keeps_the_old_password(portal):
    old = await change(portal)
    run_id, _new = await queue(portal)
    await finish(portal, run_id, "unchanged", "failed", message="Policy says no")
    [row] = (await service.company_report(1))["rows"]
    assert (row["label"], row["problem"]) == ("Change failed", "Policy says no")
    assert await shown(portal) == [old]
    _again, newer = await queue(portal)
    assert newer != _new


@pytest.mark.anyio
async def test_output_without_a_result_is_treated_as_unknown(portal):
    old = await change(portal)
    run_id, new = await queue(portal)
    await portal.db.execute("UPDATE rmm_script_runs SET status = 'failed' WHERE id = %s", (run_id,))
    run = {"id": run_id, "run_source": service.RUN_SOURCE, "company_id": 1}
    assert await service.capture(portal.agent, run, service.MARKER + "!!!\n") == ""
    assert await shown(portal) == [old, new] and (await account())["last_result"] == "unknown"


@pytest.mark.anyio
async def test_other_runs_and_devices_cant_confirm_a_password(portal):
    run_id, _password = await queue(portal)
    text = service.MARKER + base64.b64encode(b'{"status": "set"}').decode() + "\n"
    assert await service.capture(portal.agent, {"id": run_id, "run_source": "manual"}, text) == text
    await service.capture({**portal.agent, "id": 999}, {"id": run_id, "run_source": service.RUN_SOURCE, "company_id": 1}, text)
    assert (await account())["confirmed_version"] is None
    assert await service.strip_live_output(portal.agent, 1, "a\n" + text) == "a\n"


@pytest.mark.anyio
async def test_viewing_brings_the_change_forward(portal):
    await change(portal)
    await portal.advance(days=2)
    assert await due(portal) == []
    await shown(portal)
    viewed = portal.clock["now"]
    await portal.advance(hours=4)
    await shown(portal)  # a second view doesn't push it back
    assert str((await account())["change_after"])[:19] == str(viewed + timedelta(hours=8))
    await portal.advance(hours=5)
    assert await due(portal) == [int(portal.agent["id"])]


@pytest.mark.anyio
async def test_a_password_seen_before_it_was_confirmed_also_changes_soon(portal):
    run_id, password = await queue(portal)
    await finish(portal, run_id, None, "timed_out")
    assert await shown(portal) == [password]
    viewed = portal.clock["now"]
    await portal.advance(hours=1)
    again, _ = await queue(portal)
    await finish(portal, again)
    assert str((await account())["change_after"])[:19] == str(viewed + timedelta(hours=8))


@pytest.mark.anyio
async def test_when_the_next_change_is_due(portal):
    agent_id = int(portal.agent["id"])
    assert await due(portal) == [agent_id]
    run_id, _ = await queue(portal)
    assert await due(portal) == []
    await finish(portal, run_id, "skipped", message="Windows LAPS already manages this account.")
    assert (await service.company_report(1))["rows"][0]["label"] == "Skipped"
    await portal.advance(days=6)
    assert await due(portal) == []
    await service.save_settings(1, {**SETTINGS, "include_servers": True}, user_id=None)  # new settings try again now
    assert await due(portal) == [agent_id]
    await change(portal)
    await portal.advance(days=29)
    assert await due(portal) == []
    await portal.advance(days=2)
    assert await due(portal) == [agent_id]
    await service.tick()
    assert await rmm_repo.has_active_source_run(agent_id, run_source=service.RUN_SOURCE)
    assert service.tick in rmm_automation._TICK_JOBS


@pytest.mark.anyio
async def test_nothing_changes_when_its_off(portal):
    await credential_features.set_enabled(1, enabled=False, actor_id=None)
    assert await due(portal) == []
    with pytest.raises(RunRequestError):
        await service.queue_change(portal.agent)
    with pytest.raises(ValueError, match="credential vault"):
        await service.save_settings(1, SETTINGS, user_id=None)
    await credential_features.set_enabled(1, enabled=True, actor_id=None)
    await service.save_settings(1, {**SETTINGS, "is_enabled": False}, user_id=None)
    assert await due(portal) == []
    with pytest.raises(RunRequestError):
        await service.queue_change(portal.agent)
    for other in ({**portal.agent, "os": "linux"}, {**portal.agent, "status": "revoked"}, None):
        with pytest.raises(RunRequestError):
            await service.queue_change(other)


@pytest.mark.anyio
async def test_changing_the_account_keeps_the_previous_one(portal):
    old = await change(portal)
    await service.save_settings(1, {**SETTINGS, "account_kind": "builtin"}, user_id=None)
    assert await due(portal) == [int(portal.agent["id"])]
    run_id, new = await queue(portal)
    run = await portal.db.fetch_one("SELECT * FROM rmm_script_runs WHERE id = %s", (run_id,))
    env = json.loads(rmm_scripts.decrypt_secret(run["payload_encrypted"], allow_plaintext=False))["env"]
    assert env["MYPORTAL_ADMIN_ACCOUNT"] == "" and env["MYPORTAL_INCLUDE_SERVERS"] == "0"
    await finish(portal, run_id, account="Administrateur", disabled=True)
    rows = (await service.company_report(1))["rows"]
    assert [(row["account"], row["label"]) for row in rows] == [
        ("Administrateur", "Account disabled"), ("MyPortalAdmin", "No longer managed")]
    assert [(await service.reveal(1, row["account_id"], user_id=1))["passwords"] for row in rows] == [[new], [old]]


@pytest.mark.anyio
async def test_an_archived_secret_is_replaced(portal):
    await change(portal)
    first = (await account())["credential_id"]
    await portal.db.execute("UPDATE credentials SET archived_at = CURRENT_TIMESTAMP WHERE id = %s", (first,))
    assert await service.reveal(1, (await account())["id"], user_id=1) is None
    new = await change(portal)
    assert (await account())["credential_id"] != first and await shown(portal) == [new]


# --------------------------------------------------------------------------- #
# Pages, permissions and audit
# --------------------------------------------------------------------------- #


@pytest.fixture
def pages(portal, monkeypatch):
    import app.main as main

    state = {"company": 1, "can_run": True, "vault": True, "audit": []}

    async def context(request, *, write=False, api=False, asset_id=None):
        if write and not state["can_run"]:
            raise HTTPException(403)
        return {"id": 7}, {"id": state["company"], "name": "Example"}, state["company"], state["can_run"]

    async def authorize(user, company_id, *, write=False, permission_key="menu.credentials"):
        await vault_routes._require_enabled(company_id)
        if not (write and state["vault"]):
            raise HTTPException(403, "Vault access denied")

    async def record(**entry):
        state["audit"].append(entry)

    async def base_context(request, user, *, extra=None):
        values = await main._build_public_context(request, extra=extra)
        values.update(current_user=user, user=user, is_super_admin=False, csrf_token="token",
                      menu_access={"menu.rmm_scripts": "read"}, current_path=request.url.path)
        return values

    monkeypatch.setattr(routes, "_context", context)
    monkeypatch.setattr(vault_routes, "_authorize", authorize)
    monkeypatch.setattr(routes.audit_service, "record", record)
    monkeypatch.setattr(routes, "_view_limiter", routes.SimpleRateLimiter(3, 60, namespace="test-admin-password"))
    monkeypatch.setattr(main, "_build_base_context", base_context)
    return state


@pytest.mark.anyio
async def test_list_page_never_holds_a_password(portal, pages):
    password = await change(portal)
    html = (await routes.admin_passwords_page(request())).body.decode()
    row = await account()
    assert password not in html and f'/rmm/admin-passwords/{row["id"]}/show' in html and "Password set" in html
    assert "adp-settings-modal" in html
    listing = await routes.admin_passwords_api(request())
    assert password not in listing.model_dump_json() and listing.accounts[0].account == "MyPortalAdmin"
    pages["vault"] = False
    html = (await routes.admin_passwords_page(request())).body.decode()
    assert "/show" not in html and "adp-settings-modal" not in html and "needs edit access to the credential vault" in html
    pages["company"] = 2
    assert "MyPortalAdmin" not in (await routes.admin_passwords_page(request())).body.decode()


@pytest.mark.anyio
async def test_viewing_is_checked_recorded_and_not_cached(portal, pages):
    password = await change(portal)
    account_id = (await account())["id"]
    path = f"/rmm/admin-passwords/{account_id}/show"
    response = await routes.show_password(account_id, request(path, "POST"))
    assert "isn't listed on the Windows sign-in screen" in response.body.decode()
    html = response.body.decode()
    assert password in html and response.headers["cache-control"] == "no-store, private" and "didn't confirm" not in html
    [entry] = pages["audit"]
    assert (entry["action"], entry["user_id"], entry["metadata"]["account"]) == ("rmm.admin_password.reveal", 7, "MyPortalAdmin")
    assert password not in str(entry)
    for values, code in (({"vault": False}, 403), ({"company": 2}, 404)):
        before = dict(pages)
        pages.update(values)
        with pytest.raises(HTTPException) as caught:
            await routes.show_password(account_id, request(path, "POST"))
        assert caught.value.status_code == code
        pages.update(before)
    with pytest.raises(HTTPException, match="impersonating"):
        await routes.show_password(account_id, request(path, "POST", state={"impersonator_user_id": 1}))
    assert len(pages["audit"]) == 1


@pytest.mark.anyio
async def test_the_page_says_when_a_password_may_not_work(portal, pages):
    run_id, first = await queue(portal)
    await finish(portal, run_id, None, "timed_out")
    account_id = (await account())["id"]
    html = (await routes.show_password(account_id, request(method="POST"))).body.decode()
    assert first in html and "hasn't confirmed this password" in html
    await change(portal)
    run_id, second = await queue(portal)
    html = (await routes.show_password(account_id, request(method="POST"))).body.decode()
    assert "on its way to this device" in html and second not in html
    await finish(portal, run_id, None, "timed_out")
    html = (await routes.show_password(account_id, request(method="POST"))).body.decode()
    assert html.index(first) < html.index(second) and "didn't confirm its last change" in html


@pytest.mark.anyio
async def test_api_reveal_and_rate_limit(portal, pages):
    from starlette.responses import Response

    password = await change(portal)
    account_id = (await account())["id"]
    response = Response()
    for _ in range(3):
        result = await routes.reveal_password_api(account_id, request(method="POST"), response)
        assert result.passwords == [password] and result.confirmed
    assert response.headers["cache-control"] == "no-store, private"
    with pytest.raises(HTTPException) as caught:
        await routes.reveal_password_api(account_id, request(method="POST"), response)
    assert caught.value.status_code == 429 and len(pages["audit"]) == 3


@pytest.mark.anyio
async def test_settings_and_empty_states(portal, pages):
    async def html():
        return (await routes.admin_passwords_page(request())).body.decode()

    assert "Not set yet" in await html()
    body = b"account_kind=managed&account_name=ITadmin&change_days=14&after_view_hours=4"
    await routes.save_settings(request(method="POST", body=body))
    assert "Set up admin passwords" in await html()
    settings = await repo.get_settings(1)
    assert (settings["is_enabled"], settings["account_name"], settings["change_days"]) == (False, "ITadmin", 14)
    response = await routes.save_settings(request(method="POST", body=body.replace(b"ITadmin", b"Guest") + b"&is_enabled=1"))
    assert not (await repo.get_settings(1))["is_enabled"] and response.status_code == 303 and len(pages["audit"]) == 1
    pages["vault"] = False
    with pytest.raises(HTTPException):
        await routes.save_settings(request(method="POST", body=body + b"&is_enabled=1"))
    assert "Set up admin passwords" not in await html()
    pages["vault"] = True
    await credential_features.set_enabled(1, enabled=False, actor_id=None)
    assert "vault is off for this company" in await html()


@pytest.mark.anyio
async def test_asset_section_and_change_now(portal, pages, monkeypatch):
    agent = await rmm_repo.get_agent(int(portal.agent["id"]))
    asset_id = int(agent["asset_id"])

    async def company_agent(company_id, asset):
        return await rmm_repo.get_agent(int(portal.agent["id"]))

    monkeypatch.setattr(routes, "_company_agent", company_agent)
    section = await routes.asset_admin_password_context({"id": 7}, 1, asset_id, can_run=True)
    assert [row["label"] for row in section["rows"]] == ["Not set yet"] and section["can_run"] and section["can_view"]
    assert await routes.asset_admin_password_context({"id": 7}, 2, asset_id, can_run=True) is None
    for _ in range(2):
        response = await routes.change_password(asset_id, request(method="POST"))
        assert response.headers["location"].startswith(f"/assets/{asset_id}")
    assert [entry["action"] for entry in pages["audit"]] == ["rmm.admin_password.rotate"]
    await service.save_settings(1, {**SETTINGS, "is_enabled": False}, user_id=None)
    assert await routes.asset_admin_password_context({"id": 7}, 1, asset_id, can_run=True) is None
    [run] = await portal.db.fetch_all("SELECT id FROM rmm_script_runs", ())
    await finish(portal, run["id"])
    section = await routes.asset_admin_password_context({"id": 7}, 1, asset_id, can_run=True)
    assert section["rows"][0]["can_show"] and not section["can_run"]


def test_registered():
    assert len(service.RUN_SOURCE) <= 16  # rmm_script_runs.run_source is VARCHAR(16)
    paths = {route.path for router in PACK.routers for route in router.routes}
    assert {"/rmm/admin-passwords", "/api/rmm/admin-passwords/{account_id:int}/reveal"} <= paths
    script = (ROOT / "app/services/rmm_builtin/admin_password.ps1").read_text()
    assert service.MARKER in script and "MYPORTAL_ADMIN_PASSWORD" in script
    # Only the account MyPortal creates is hidden from the sign-in screen.
    assert "SpecialAccounts\\UserList', $Account, 0" in script
    assert script.index("if ($name) {\n") < script.index("try { Hide-Account $name }") and script.count("Hide-Account $") == 1
    assert vault_access.require_view
