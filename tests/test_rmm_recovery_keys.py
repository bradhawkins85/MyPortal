"""BitLocker recovery keys: the scan, the vault, who can see a key, and the pages."""

from __future__ import annotations

import base64
import gzip
import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.api.routes import vault as vault_routes
from app.core.config import get_settings
from app.core.database import Database
from app.features.rmm import PACK, recovery_key_routes as routes
from app.repositories import credential_features, rmm as rmm_repo, rmm_recovery_keys as repo, vault as vault_repo
from app.security import vault as vault_crypto
from app.services import rmm_automation, rmm_recovery_keys as service, rmm_scripts
from app.services.rmm_scripts import RunRequestError
from tests.test_rmm_scripts import _enrol, anyio_backend, sqlite_db  # noqa: F401 - fixtures

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 30, 9)
KEY = "000011-000022-000033-000044-000055-000066-000077-720885"
OTHER_KEY = "000022-000022-000033-000044-000055-000066-000077-720885"
ID = "AAAAAAAA-1111-2222-3333-444444444444"
OTHER_ID = "BBBBBBBB-1111-2222-3333-444444444444"
# The vault's own migrations use MySQL column types SQLite can't read.
VAULT_TABLES = """
CREATE TABLE credentials (
  id INTEGER PRIMARY KEY AUTOINCREMENT, company_id INT NOT NULL, name TEXT NOT NULL, username TEXT, credential_class TEXT,
  owner TEXT, intended_recipient TEXT, expires_on DATE, review_on DATE, current_version INT NOT NULL DEFAULT 1,
  last_rotated_at DATETIME, archived_at DATETIME, revoked_at DATETIME, created_by INT, workflow_execution_id INT,
  workflow_step_identity TEXT, created_at DATETIME DEFAULT CURRENT_TIMESTAMP, updated_at DATETIME DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE credential_secret_versions (
  id INTEGER PRIMARY KEY AUTOINCREMENT, credential_id INT NOT NULL, version INT NOT NULL, key_id TEXT NOT NULL,
  nonce BLOB NOT NULL, ciphertext BLOB NOT NULL, created_by INT, UNIQUE (credential_id, version));
CREATE TABLE credential_links (
  id INTEGER PRIMARY KEY AUTOINCREMENT, credential_id INT NOT NULL, company_id INT NOT NULL, target_type TEXT NOT NULL,
  target_id INT NOT NULL);
CREATE TABLE credential_grants (credential_id INT, company_id INT, revoked_at DATETIME, consumed_at DATETIME);
CREATE TABLE company_credential_features (
  company_id INT PRIMARY KEY, enabled INT NOT NULL, enabled_at DATETIME, enabled_by_user_id INT, updated_at DATETIME);
"""


def drive(name="C:", state="on", keys=None, protected=True, **extra):
    return {"name": name, "state": state, "protected": protected, "system": name == "C:", "removable": False,
            "keys": [{"id": protector, "key": key} if key else {"id": protector} for protector, key in (keys or {}).items()],
            **extra}


def scan(*drives, supported=True, errors=()):
    payload = json.dumps({"supported": supported, "drives": list(drives), "errors": list(errors)}).encode()
    return "Checking\n" + service.MARKER + base64.b64encode(gzip.compress(payload)).decode() + "\nDrives checked: 1\n"


@pytest.fixture
async def portal(sqlite_db, monkeypatch):
    await sqlite_db.conn.executescript(VAULT_TABLES)
    sql = (ROOT / "migrations" / "693_rmm_recovery_keys.sql").read_text()
    await sqlite_db.conn.executescript(Database()._adapt_sql_for_sqlite(sql))
    for module in (repo, vault_repo, credential_features):
        monkeypatch.setattr(module, "db", sqlite_db)
    settings = get_settings()
    monkeypatch.setattr(settings, "vault_keys", "one:" + base64.b64encode(b"k" * 32).decode())
    monkeypatch.setattr(settings, "vault_active_key_id", "one")
    clock = {"now": NOW}
    monkeypatch.setattr(service, "utcnow", lambda: clock["now"])
    _result, agent = await _enrol(sqlite_db)
    await credential_features.set_enabled(1, enabled=True, actor_id=None)
    await service.set_enabled(1, True, user_id=None)
    yield SimpleNamespace(db=sqlite_db, agent=agent, clock=clock, settings=settings)


async def report_scan(portal, *drives, **options):
    return await service.capture(portal.agent, {"id": 1, "run_source": service.RUN_SOURCE}, scan(*drives, **options))


async def dump(db):
    """Every value in the database, to look for a key that shouldn't be there."""
    tables = await db.fetch_all("SELECT name FROM sqlite_master WHERE type = 'table'")
    return str([await db.fetch_all(f'SELECT * FROM "{table["name"]}"') for table in tables])


# --------------------------------------------------------------------------- #
# Scans
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("value,valid", [
    (KEY, True), (KEY.replace("000011", "000012"), False), (KEY.replace("720885", "720896"), False),
    (KEY[:-7], False), (KEY + "\n", False), (None, False), (KEY.replace("0", "\u0660"), False)])
def test_recovery_key_checksum(value, valid):
    assert service.valid_key(value) is valid


@pytest.mark.anyio
async def test_a_key_goes_to_the_vault_and_nowhere_else(portal):
    output = await report_scan(portal, drive(keys={ID: KEY}))
    assert output == "Checking\nDrives checked: 1\nMyPortal saved 1 new recovery key.\n"
    assert KEY not in await dump(portal.db)
    [row] = await repo.list_keys(1)
    assert (row["protector_id"], row["drive"], row["is_current"]) == (ID, "C:", 1)
    credential = await vault_repo.get_metadata(1, row["credential_id"])
    assert (credential["credential_class"], credential["username"]) == ("device", ID)
    assert await vault_repo.reveal(1, row["credential_id"]) == (1, KEY)

    # The same key again isn't stored twice, with or without its value.
    assert "No new recovery keys" in await report_scan(portal, drive(keys={ID: KEY}))
    assert "No new recovery keys" in await report_scan(portal, drive(keys={ID: None}))
    assert len(await repo.list_keys(1)) == 1


@pytest.mark.anyio
async def test_a_replaced_key_is_kept_as_old(portal):
    await report_scan(portal, drive(keys={ID: KEY}))
    await report_scan(portal, drive(keys={OTHER_ID: OTHER_KEY}))
    rows = (await service.company_report(1))["rows"]
    assert [(row["protector_id"], row["status"]) for row in rows] == [(OTHER_ID, "saved"), (ID, "old")]
    assert (await service.reveal(1, rows[1]["key_id"], user_id=1))["key"] == KEY

    await report_scan(portal, drive(keys={ID: None}))  # an old image was restored
    assert [row["protector_id"] for row in (await service.company_report(1))["rows"] if row["status"] == "saved"] == [ID]


@pytest.mark.anyio
async def test_a_partial_scan_doesnt_retire_keys(portal):
    await report_scan(portal, drive(keys={ID: KEY}), drive("D:", keys={OTHER_ID: OTHER_KEY}))
    await report_scan(portal, drive(keys={ID: None}), errors=["D: failed"])
    report = await service.company_report(1)
    assert [(row["drive"], row["status"]) for row in report["rows"]] == [("C:", "saved"), ("D:", "saved")]
    assert report["problems"][0]["problem"] == "D: failed"
    await report_scan(portal, errors=["drives: Access denied"])
    assert (await service.company_report(1))["counts"]["saved"] == 2


@pytest.mark.anyio
async def test_unusable_reports_save_nothing(portal):
    run = {"id": 1, "run_source": service.RUN_SOURCE}
    for text, note in ((service.MARKER + "!!!\n", "could not read the scan"),
                       (scan(drive(keys={ID: "123456-1", "not-an-id": KEY})), "No new recovery keys")):
        output = await service.capture(portal.agent, run, text)
        assert note in output and service.MARKER not in output
    assert await repo.list_keys(1) == []
    # Another run's output can't add keys, and a scan that arrives after saving stops is dropped.
    text = scan(drive(keys={ID: KEY}))
    assert await service.capture(portal.agent, {"id": 2, "run_source": "manual"}, text) == text
    await service.set_enabled(1, False, user_id=None)
    assert "is off for this company" in await service.capture(portal.agent, run, text)
    assert await repo.list_keys(1) == []


@pytest.mark.anyio
async def test_a_device_cant_fill_the_vault(portal, monkeypatch):
    monkeypatch.setattr(service, "MAX_KEYS_PER_DEVICE", 2)
    keys = {f"{number:08X}-1111-2222-3333-444444444444": KEY for number in range(5)}
    assert "saved 2 new" in await report_scan(portal, drive(keys=keys))
    assert "No new" in await report_scan(portal, drive(keys=keys))
    assert len(await repo.list_keys(1)) == 2


@pytest.mark.anyio
async def test_a_vault_failure_doesnt_leak_or_stop_the_run(portal, monkeypatch):
    async def fail(**kwargs):
        raise RuntimeError(f"cannot store {kwargs['plaintext']}")

    warnings = []
    monkeypatch.setattr(service.vault_repo, "create_credential", fail)
    monkeypatch.setattr(service, "log_warning", lambda message, **extra: warnings.append(str(extra)))
    output = await report_scan(portal, drive(keys={ID: KEY}))
    assert "The next scan tries again" in output and KEY not in output + "".join(warnings) and warnings


@pytest.mark.anyio
async def test_live_output_never_shows_a_key(portal):
    text = scan(drive(keys={ID: KEY}))
    assert await service.strip_live_output(portal.agent, 1, text) == "Checking\nDrives checked: 1\n"
    assert await service.strip_live_output(portal.agent, 1, "x " + service.MARKER + "abc") == "x "


@pytest.mark.parametrize("value,saved,status", [
    (drive(state="off", protected=False), set(), "off"), (drive(state="decrypting", keys={ID: None}), {ID}, "off"),
    (drive(), set(), "missing"), (drive(state="encrypting"), set(), "missing"), (drive(protected=False), set(), "paused"),
    (drive(keys={ID: None}), {ID}, "saved"), (drive(keys={ID: None}), set(), "unsaved"),
    (drive(state="locked", protected=False, keys={ID: None}), {ID}, "saved"),
    (drive(protected=False, keys={ID: None}), {ID}, "paused")])
def test_drive_status(value, saved, status):
    [item] = service.normalise({"drives": [value]})["drives"]
    assert service.drive_status(item, saved) == status


# --------------------------------------------------------------------------- #
# Queueing
# --------------------------------------------------------------------------- #


@pytest.mark.anyio
async def test_scan_tells_the_device_which_keys_are_saved(portal):
    await report_scan(portal, drive(keys={ID: KEY}))
    run_id = await service.queue_scan(portal.agent)
    run = await portal.db.fetch_one("SELECT * FROM rmm_script_runs WHERE id = %s", (run_id,))
    payload = json.loads(rmm_scripts.decrypt_secret(run["payload_encrypted"], allow_plaintext=False))
    assert payload["env"] == {"MYPORTAL_KNOWN_KEYS": ID} and run["run_source"] == "recovery_scan"
    assert await service.queue_scan(portal.agent) is None  # one at a time


@pytest.mark.anyio
async def test_daily_scan_only_where_its_on(portal, monkeypatch):
    queued = []

    async def queue_scan(agent, **_options):
        queued.append(int(agent["id"]))

    monkeypatch.setattr(service, "queue_scan", queue_scan)
    await portal.db.execute("UPDATE rmm_agents SET os = 'windows', last_seen_utc = %s, status = 'active'", (NOW,))
    await service.tick()
    assert queued == [int(portal.agent["id"])]
    await report_scan(portal, drive(keys={ID: KEY}))
    await service.tick()
    assert len(queued) == 1  # scanned today
    portal.clock["now"] = NOW + timedelta(hours=25)
    await portal.db.execute("UPDATE rmm_agents SET last_seen_utc = %s", (portal.clock["now"],))
    await service.tick()
    assert len(queued) == 2
    await credential_features.set_enabled(1, enabled=False, actor_id=None)
    await service.tick()
    await credential_features.set_enabled(1, enabled=True, actor_id=None)
    await service.set_enabled(1, False, user_id=None)
    await service.tick()
    assert len(queued) == 2
    assert service.tick in rmm_automation._TICK_JOBS


@pytest.mark.anyio
async def test_every_company_saves_keys_unless_it_was_turned_off(portal, monkeypatch):
    await portal.db.execute("DELETE FROM company_credential_features", ())
    await portal.db.execute("DELETE FROM rmm_recovery_key_settings", ())
    await portal.db.execute("UPDATE rmm_agents SET os = 'windows', last_seen_utc = %s", (NOW,))
    queued = []

    async def queue(agent, **options):
        queued.append(agent["id"])

    monkeypatch.setattr(service, "queue_scan", queue)
    assert await service.is_on(1) and await credential_features.is_enabled(1)
    keys, portal.settings.vault_keys = portal.settings.vault_keys, ""
    await service.tick()  # The server has nowhere to keep keys.
    assert queued == []
    portal.settings.vault_keys = keys
    await service.tick()
    assert queued == [portal.agent["id"]]
    await service.set_enabled(1, False, user_id=None)
    await service.tick()
    assert len(queued) == 1 and not await service.is_on(1)


@pytest.mark.anyio
async def test_page_without_server_keys_says_what_to_set(portal, pages):
    portal.settings.vault_keys = ""
    page = (await routes.recovery_keys_page(request())).body.decode()
    assert "VAULT_KEYS" in page and "No drives scanned yet" not in page


@pytest.mark.anyio
async def test_turning_on_needs_the_vault(portal):
    await service.set_enabled(1, False, user_id=None)
    with pytest.raises(RunRequestError, match=""):
        await service.queue_scan(portal.agent)
    await credential_features.set_enabled(1, enabled=False, actor_id=None)
    assert await service.vault_problem(1) == "company"
    with pytest.raises(ValueError, match="credential vault"):
        await service.set_enabled(1, True, user_id=None)
    portal.settings.vault_keys = ""
    assert await service.vault_problem(1) == "server"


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
    monkeypatch.setattr(routes, "_view_limiter", routes.SimpleRateLimiter(3, 60, namespace="test-recovery"))
    monkeypatch.setattr(main, "_build_base_context", base_context)
    return state


def request(path="/rmm/recovery-keys", method="GET", body=b"", state=None):
    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    return Request({"type": "http", "method": method, "path": path, "query_string": b"", "state": state or {},
                    "headers": [(b"content-type", b"application/x-www-form-urlencoded")], "client": ("127.0.0.1", 1),
                    "server": ("test", 80), "scheme": "http"}, receive)


@pytest.mark.anyio
async def test_list_page_never_holds_a_key(portal, pages):
    await report_scan(portal, drive(keys={ID: KEY}), drive("D:"), drive("E:", state="off"))
    html = (await routes.recovery_keys_page(request())).body.decode()
    [row] = await repo.list_keys(1)
    assert KEY not in html and "<strong>AAAAAAAA</strong>-1111" in html
    assert "No recovery key" in html and "Not encrypted" in html and f'/rmm/recovery-keys/{row["id"]}/show' in html
    assert KEY not in (await routes.recovery_keys_api(request())).model_dump_json()
    pages["vault"] = False
    html = (await routes.recovery_keys_page(request())).body.decode()
    assert "/show" not in html and "needs edit access to the credential vault" in html
    pages["company"] = 2
    assert ID[:8] not in (await routes.recovery_keys_page(request())).body.decode()


@pytest.mark.anyio
async def test_viewing_a_key_is_checked_recorded_and_not_cached(portal, pages):
    await portal.db.execute("INSERT INTO users (id, email) VALUES (7, 'tech@msp.example')", ())
    await report_scan(portal, drive(keys={ID: KEY}))
    [row] = await repo.list_keys(1)
    path = f"/rmm/recovery-keys/{row['id']}/show"
    response = await routes.show_key(row["id"], request(path, "POST"))
    assert "".join(f"<span>{group}</span>" for group in KEY.split("-")) in response.body.decode()
    assert response.headers["cache-control"] == "no-store, private"
    [entry] = pages["audit"]
    assert (entry["action"], entry["user_id"], entry["metadata"]["protector_id"]) == ("rmm.recovery_key.reveal", 7, ID)
    assert KEY not in str(entry)
    assert (await repo.list_keys(1))[0]["last_viewed_by"] == "tech@msp.example"
    assert "tech@msp.example" in (await routes.recovery_keys_page(request())).body.decode()

    for change, code in (({"vault": False}, 403), ({"company": 2}, 404)):
        before = dict(pages)
        pages.update(change)
        with pytest.raises(HTTPException) as caught:
            await routes.show_key(row["id"], request(path, "POST"))
        assert caught.value.status_code == code
        pages.update(before)
    with pytest.raises(HTTPException, match="impersonating"):
        await routes.show_key(row["id"], request(path, "POST", state={"impersonator_user_id": 1}))
    assert len(pages["audit"]) == 1


@pytest.mark.anyio
async def test_api_reveal_and_rate_limit(portal, pages):
    from starlette.responses import Response

    await report_scan(portal, drive(keys={ID: KEY}))
    [row] = await repo.list_keys(1)
    response = Response()
    for _ in range(3):
        assert (await routes.reveal_key_api(row["id"], request(method="POST"), response)).key == KEY
    assert response.headers["cache-control"] == "no-store, private"
    with pytest.raises(HTTPException) as caught:
        await routes.reveal_key_api(row["id"], request(method="POST"), response)
    assert caught.value.status_code == 429 and len(pages["audit"]) == 3


@pytest.mark.anyio
async def test_a_key_archived_in_the_vault_isnt_shown(portal, pages):
    await report_scan(portal, drive(keys={ID: KEY}))
    [row] = await repo.list_keys(1)
    await portal.db.execute("UPDATE credentials SET archived_at = CURRENT_TIMESTAMP WHERE id = %s", (row["credential_id"],))
    with pytest.raises(HTTPException) as caught:
        await routes.show_key(row["id"], request(method="POST"))
    assert caught.value.status_code == 404 and pages["audit"] == []


@pytest.mark.anyio
async def test_settings_and_empty_states(portal, pages):
    html = (await routes.recovery_keys_page(request())).body.decode()
    assert "No drives scanned yet" in html or "Drives appear here once" in html
    await routes.save_settings(request(method="POST"))
    assert not await repo.is_enabled(1)
    assert "Start saving keys" in (await routes.recovery_keys_page(request())).body.decode()
    pages["vault"] = False
    assert "Start saving keys" not in (await routes.recovery_keys_page(request())).body.decode()
    with pytest.raises(HTTPException):
        await routes.save_settings(request(method="POST", body=b"enabled=1"))
    pages["vault"] = True
    await routes.save_settings(request(method="POST", body=b"enabled=1"))
    assert await repo.is_enabled(1)
    assert [entry["after"]["enabled"] for entry in pages["audit"]] == [False, True]
    await credential_features.set_enabled(1, enabled=False, actor_id=None)
    await repo.set_enabled(1, False, user_id=None, now=NOW)
    assert "vault is off for this company" in (await routes.recovery_keys_page(request())).body.decode()


@pytest.mark.anyio
async def test_keys_outlive_the_device(portal, pages):
    await report_scan(portal, drive(keys={ID: KEY}))
    await portal.db.execute("UPDATE rmm_agents SET status = 'revoked'", ())
    [row] = (await service.company_report(1))["rows"]
    assert row["status"] == "saved" and (await service.reveal(1, row["key_id"], user_id=7))["key"] == KEY


@pytest.mark.anyio
async def test_asset_section(portal, pages):
    agent = await rmm_repo.get_agent(int(portal.agent["id"]))
    asset_id = int(agent["asset_id"])
    await portal.db.execute("UPDATE rmm_agents SET os = 'windows'", ())
    await report_scan(portal, drive(keys={ID: KEY}))
    section = await routes.asset_recovery_keys_context({"id": 7}, 1, asset_id, can_run=True)
    assert [row["protector_id"] for row in section["rows"]] == [ID] and section["can_run"] and section["can_view"]
    assert await routes.asset_recovery_keys_context({"id": 7}, 2, asset_id, can_run=True) is None
    await service.set_enabled(1, False, user_id=None)
    section = await routes.asset_recovery_keys_context({"id": 7}, 1, asset_id, can_run=True)
    assert section["rows"] and not section["can_run"]


def test_registered():
    assert len(service.RUN_SOURCE) <= 16  # rmm_script_runs.run_source is VARCHAR(16)
    paths = {route.path for router in PACK.routers for route in router.routes}
    assert {"/rmm/recovery-keys", "/api/rmm/recovery-keys/{key_id:int}/reveal"} <= paths
    script = (ROOT / "app/services/rmm_builtin/recovery_keys.ps1").read_text()
    assert service.MARKER in script and "MYPORTAL_KNOWN_KEYS" in script
    assert vault_crypto.ensure_configured  # the vault's own key domain, never the TOTP key
