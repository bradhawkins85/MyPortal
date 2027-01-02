"""Linux and macOS log monitoring: which files are collected, and rules per system."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from starlette.datastructures import FormData

from app.core.config import Settings
from app.features.rmm import event_log_routes as routes
from app.repositories import rmm_event_log_rules as rules_repo
from app.repositories import rmm_event_logs as event_log_repo
from app.services import rmm_event_log_rules as rules
from app.services import rmm_event_logs as event_logs
from tests.test_rmm_event_logs import event_db  # noqa: F401 - fixture
from tests.test_rmm_scripts import _enrol, _environment, anyio_backend, sqlite_db  # noqa: F401 - fixtures

ROOT = Path(__file__).resolve().parents[1]
MESSAGE = [{"field": "message", "operator": "contains", "value": "failed"}]


def _line(record_id, *, log="/var/log/auth.log", level=2, provider="sshd", message="Failed password for root"):
    return {"log_name": log, "record_id": record_id, "event_id": 0, "level": level, "provider": provider,
            "computer": "web01", "message": message, "time_created": datetime.now(timezone.utc) - timedelta(minutes=1)}


def _windows(record_id, message="Backup failed"):
    return {**_line(record_id, log="System", provider="SCM", message=message), "event_id": 7}


async def _save(form, *, rule_id=None, conditions=MESSAGE, company_id=1, super_admin=True):
    return await rules.save_rule(rule_id=rule_id, company_id=company_id, form=form, conditions=conditions,
                                 user_id=9, is_super_admin=super_admin)


async def _three_devices(db):
    _r, windows = await _enrol(db)
    _r, linux = await _enrol(db, tray_id=6, asset_id=11, uid="agent-uid-0002", os_name="linux")
    _r, mac = await _enrol(db, tray_id=7, asset_id=12, uid="agent-uid-0003", os_name="darwin")
    return windows, linux, mac


def test_migration_makes_existing_rules_windows_only():
    sql = (ROOT / "migrations/706_rmm_log_monitoring_platforms.sql").read_text()
    assert sql.startswith("-- phase: expand")
    assert "ADD COLUMN IF NOT EXISTS platforms VARCHAR(64) NOT NULL DEFAULT 'windows'" in sql
    assert "ADD COLUMN IF NOT EXISTS extra_files TEXT NULL" in sql


@pytest.mark.anyio
async def test_a_rule_saved_before_the_upgrade_works_on_windows_only(sqlite_db, event_db):
    windows, linux, mac = await _three_devices(sqlite_db)
    # Inserted without platforms, as the earlier release did; for every company.
    await sqlite_db.execute(
        "INSERT INTO rmm_event_log_rules (name, action, conditions_json, is_enabled) VALUES "
        "('Old', 'drop', '[{\"field\": \"message\", \"operator\": \"contains\", \"value\": \"failed\"}]', 1)")
    [rule] = await rules_repo.list_rules_for_device(1, 11)
    assert rule["platforms"] == ["windows"] and rules.describe_platforms(rule) == "Windows"
    assert (await event_logs.ingest(windows, [_windows(1)]))["dropped"] == 1
    for agent in (linux, mac):
        log = event_logs.default_logs(rules.platform_of(agent))[-1]
        stats = await event_logs.ingest(agent, [_line(1, log=log)])
        assert (stats["dropped"], stats["stored"]) == (0, 1)
    assert [r["name"] for r in (await _asset(10, "windows"))["rules"]] == ["Old"]
    assert (await _asset(11, "linux"))["rules"] == [] and (await _asset(12, "darwin"))["rules"] == []


async def _asset(asset_id, platform):
    return await routes.asset_event_log_context(1, asset_id, can_edit=True, is_super_admin=True, platform=platform)


@pytest.mark.parametrize("path", ["/var/log/syslog", "/var/log/nginx/*.log", "/Library/Logs/My App/a_b-1.log", "journal", "unified"])
def test_log_files_accepted(path):
    assert event_logs.parse_log_files(f"\n {path} \n{path}") == [path]


@pytest.mark.parametrize("path", [
    "var/log/syslog", "/syslog", "/var/log/", "/var/*/x.log", "/var/log/../../etc/shadow", "/var/log/..", "/proc/kmsg",
    "/dev/sda", "/sys/kernel/x", "/var/log/a.log;b", "/var/log/$(id)", "/var/log/syslog.2.gz", "System", "//var/log/x",
    "/var/log/" + "a" * 250,
])
def test_log_files_refused(path):
    with pytest.raises(event_logs.EventLogSettingsError):
        event_logs.parse_log_files([path])


def test_default_files_come_from_the_environment(monkeypatch):
    settings = event_logs.get_settings()
    linux, mac = (event_logs.default_logs(name) for name in ("linux", "darwin"))
    assert {"journal", "/var/log/syslog", "/var/log/messages", "/var/log/auth.log", "/var/log/secure"} <= set(linux)
    assert {"unified", "/var/log/system.log", "/var/log/install.log"} <= set(mac)
    assert "journal" not in mac and "unified" not in linux
    monkeypatch.setattr(settings, "event_log_default_logs_linux", "/srv/App/App.log; /srv/app/app.log,/proc/kmsg;")
    assert event_logs.default_logs("linux") == ["/srv/App/App.log", "/srv/app/app.log"]  # case matters
    for empty in ("", " ; ", "/proc/kmsg"):
        monkeypatch.setattr(settings, "event_log_default_logs_linux", empty)
        assert event_logs.default_logs("linux") == linux
    monkeypatch.setattr(settings, "event_log_default_logs_linux", "None")
    assert event_logs.default_logs("linux") == []
    assert event_logs.default_logs() == ["Application", "System"]


def test_the_example_environment_lists_the_built_in_files():
    example = dict(line.split("=", 1) for line in (ROOT / ".env.example").read_text().splitlines()
                   if line.startswith("EVENT_LOG_DEFAULT_LOGS"))
    for attribute, variable in event_logs._FILE_SETTINGS.values():
        default = Settings.model_fields[attribute].default
        assert example[variable] == default
        assert all(event_logs.valid_log_file(path) for path in default.split(";"))
        assert len(default.split(";")) <= event_logs.MAX_EXTRA_LOGS


@pytest.mark.anyio
async def test_each_system_collects_its_own_logs(sqlite_db, event_db):
    windows, linux, mac = await _three_devices(sqlite_db)
    await event_logs.save_extra_logs("Security", company_id=1)
    await event_logs.save_extra_files("/var/log/nginx/*.log", company_id=1)
    await event_logs.save_extra_files("/srv/app.log", asset_id=11)
    assert (await event_logs.agent_config(windows))["logs"] == ["Application", "System", "Security"]
    assert (await event_logs.agent_config(linux))["logs"] == [
        *event_logs.default_logs("linux"), "/var/log/nginx/*.log", "/srv/app.log"]
    assert (await event_logs.agent_config(mac))["logs"] == [*event_logs.default_logs("darwin"), "/var/log/nginx/*.log"]

    stats = await event_logs.ingest(linux, [
        _line(1), _line(2, log="/var/log/nginx/error.log"), _line(3, log="journal"),
        _line(4, log="/var/log/nginx/sub/error.log"), _line(5, log="/etc/shadow"), _line(6, log="System"),
        _line(7, log="/var/log/nginx/*.log"), _line(8, log="/var/log/AUTH.log"),
    ])
    # A pattern allows the files it names, in its own folder only.
    assert (stats["stored"], stats["skipped"]) == (4, 4)
    rows = await event_log_repo.list_entries(company_id=1, log_name="/var/log/nginx/*.log")
    assert {row["log_name"] for row in rows} == {"/var/log/nginx/error.log", "/var/log/nginx/*.log"}

    # Clearing one list keeps the other, and a row with nothing chosen goes.
    await event_logs.save_extra_logs("", company_id=1)
    assert (await event_log_repo.get_settings(company_id=1))["extra_files"] == ["/var/log/nginx/*.log"]
    await event_logs.save_extra_files("", company_id=1)
    assert await sqlite_db.fetch_one("SELECT * FROM rmm_event_log_settings WHERE company_id = 1") is None


@pytest.mark.anyio
async def test_rules_act_only_on_their_systems(sqlite_db, event_db):
    windows, linux, mac = await _three_devices(sqlite_db)
    rule_id = await _save(FormData([("name", "Sign-ins"), ("scope", "global"), ("action", "drop"), ("is_enabled", "1"),
                                    ("platform_choice", "1"), ("platform", "darwin"), ("platform", "linux")]))
    assert (await rules_repo.get_rule(rule_id))["platforms"] == ["linux", "darwin"]
    assert (await event_logs.ingest(linux, [_line(1)]))["dropped"] == 1
    assert (await event_logs.ingest(mac, [_line(1, log="/var/log/system.log")]))["dropped"] == 1
    assert (await event_logs.ingest(windows, [_windows(1)]))["dropped"] == 0
    # Editing through a form without the choice keeps it.
    await _save({"name": "Renamed", "scope": "global", "action": "drop"}, rule_id=rule_id)
    assert (await rules_repo.get_rule(rule_id))["platforms"] == ["linux", "darwin"]


@pytest.mark.anyio
async def test_save_rule_checks_the_systems(sqlite_db):
    await _three_devices(sqlite_db)
    await sqlite_db.execute("INSERT INTO assets (id, company_id, name) VALUES (12, 1, 'MAC-01')")
    form = {"name": "x", "scope": "company", "action": "drop", "platform_choice": "1"}
    with pytest.raises(rules.RuleError) as exc:
        await _save(form)
    assert set(exc.value.errors) == {"platforms"}  # every box cleared is not a Windows rule
    event_ids = [{"field": "event_id", "operator": "is", "value": "7"}]
    with pytest.raises(rules.RuleError) as exc:
        await _save({**form, "platform": "linux"}, conditions=event_ids)
    assert "no event IDs" in exc.value.errors["conditions"]
    await _save({**form, "platform": ["linux", "windows"]}, conditions=event_ids)
    # A rule for one device follows that device, whatever was ticked.
    rule_id = await _save({**form, "scope": "asset", "asset_id": "12", "platform": "windows"})
    assert (await rules_repo.get_rule(rule_id))["platforms"] == ["darwin"]


@pytest.mark.anyio
async def test_run_now_deletes_only_the_rules_systems(sqlite_db, event_db):
    windows, linux, mac = await _three_devices(sqlite_db)
    await event_logs.ingest(windows, [_windows(1)])
    await event_logs.ingest(linux, [_line(1), _line(2, log="journal")])
    await event_logs.ingest(mac, [_line(1, log="/var/log/system.log")])
    form = {"name": "x", "scope": "company", "action": "drop", "platform_choice": "1"}

    async def count(*platforms):
        rule = await rules_repo.get_rule(await _save({**form, "platform": list(platforms)}))
        return rule, await rules.drop_stored(rule, delete=False)

    assert (await count("windows"))[1] == 1
    assert (await count("darwin"))[1] == 1
    assert (await count("linux", "darwin", "windows"))[1] == 4
    rule, matched = await count("linux")
    assert matched == 2 and await rules.drop_stored(rule, delete=True) == 2
    left = await event_log_repo.list_entries(company_id=1)
    assert {row["log_name"] for row in left} == {"System", "/var/log/system.log"}


def test_asset_platform_prefers_the_agent_then_the_os_name():
    assert routes.asset_platform({"os": "linux"}, {"os_name": "Windows 11"}) == "linux"
    assert routes.asset_platform(None, {"os_name": "macOS 15.1"}) == "darwin"
    assert routes.asset_platform(None, {"os_name": "Ubuntu 24.04 LTS"}) == "linux"
    assert routes.asset_platform(None, {"os_name": None}) == "windows" == routes.asset_platform(None, None)


def _asset_sections(elog) -> str:
    """The two log sections of the asset page, rendered on their own."""

    env = _environment()
    source = env.loader.get_source(env, "assets/detail.html")[0]
    start = source.index("{% if rmm and rmm.event_logs %}{% set elog")
    end = source.index("{% if health_check %}{% set hcx")
    return env.from_string('{% import "rmm/_macros.html" as rmm_ui %}' + source[start:end]).render(
        rmm={"event_logs": elog}, asset={"id": 11}, csrf_token="tok")


@pytest.mark.anyio
async def test_asset_page_shows_the_assets_own_system(sqlite_db, event_db, monkeypatch):
    windows, linux, _mac = await _three_devices(sqlite_db)
    monkeypatch.setattr(routes.event_log_db, "status",
                        lambda: {"configured": True, "connected": True, "error": None}, raising=False)
    await event_logs.ingest(linux, [_line(1, message="Failed <b>password</b>")])
    await event_logs.save_extra_logs("Security", company_id=1)
    await _save({"name": "Windows rule", "scope": "company", "action": "drop"})
    await _save({"name": "Linux rule", "scope": "company", "action": "drop", "platform_choice": "1", "platform": "linux"})
    html = _asset_sections(await _asset(11, "linux"))
    assert ">Logs</h2>" in html and ">Log automations</h2>" in html and "/var/log/auth.log" in html
    assert "Linux rule" in html and "Windows rule" not in html
    assert 'name="extra_files"' in html and 'name="extra_logs"' not in html
    for wrong in ("Event ID", "Event Viewer", "Security", "Event log automations", "<b>password</b>"):
        assert wrong not in html, wrong
    html = _asset_sections(await _asset(10, "windows"))
    assert ">Event logs</h2>" in html and "Event ID" in html and "Windows rule" in html and "Linux rule" not in html


def test_rule_form_offers_the_systems():
    env = _environment()
    env.globals["static_url"] = lambda path: path
    html = env.get_template("rmm/event_log_rules.html").render(
        company={"name": "Contoso"}, can_edit=True, errors={"platforms": "Choose at least one system."},
        rules=[{"id": 3, "name": "r", "action": "drop", "scope_label": "Every company", "platforms_label": "Linux, macOS",
                "action_label": "Drop", "conditions_text": [], "is_enabled": True, "cooldown_minutes": 60}],
        editing={"id": 3, "name": "r", "scope": "company", "platforms": ["linux"], "action": "drop", "actions": []},
        conditions=[], fields=rules.FIELDS, operators=rules.OPERATORS, actions={}, devices=[], scripts=[], variables=[],
        blank_actions={}, step_scripts={}, schedule_modes={}, max_actions=10, csrf_token="tok")
    assert "Linux, macOS" in html and "Choose at least one system." in html
    assert 'name="platform" value="linux" checked' in html and 'name="platform" value="windows" >' in html


def test_event_logs_page_shows_files_for_linux_devices():
    env = _environment()
    env.globals["static_url"] = lambda path: path
    html = env.get_template("rmm/event_logs.html").render(
        company={"name": "Contoso"}, database={"configured": True, "connected": True, "error": None},
        default_logs=["System"], company_logs=[], company_files=["/srv/app.log"],
        default_files={"Linux": ["journal", "/var/log/syslog"], "macOS": []},
        devices=[{"asset_id": 11, "asset_name": "web01", "os": "linux", "platform": "linux", "platform_label": "Linux",
                  "extra_logs": ["Security"], "extra_files": ["/srv/web.log"]}],
        log_choices=[], level_filters=[],
        entries=[{"asset_id": 11, "log_name": "/var/log/syslog", "level_label": "Error", "provider": "cron",
                  "event_id": 0, "is_file_log": True, "message": "x", "time_created": "2026-10-11T10:00:00"}],
        filters={"asset_id": None, "log": "", "level": "", "event_id": "", "q": "", "limit": 200},
        can_edit=True, retention_days=30, csrf_token="tok")
    assert "/srv/app.log</textarea>" in html and "/srv/web.log</textarea>" in html and "Security</textarea>" not in html
    assert "<code>0</code>" not in html and "<code>/var/log/syslog</code>" in html


@pytest.mark.parametrize("os_name,version,too_old", [
    ("linux", "0.12.26", True), ("darwin", "v0.12.38", True), ("linux", "0.12.39", False),
    ("darwin", "0.12.39", True), ("darwin", "0.12.40", False),
    ("windows", "0.12.26", False), ("linux", None, False), ("linux", "0.0.0-dev", False),
])
def test_agents_too_old_to_send_log_files(os_name, version, too_old):
    assert event_logs.agent_too_old({"os": os_name, "agent_version": version}) is too_old


@pytest.mark.anyio
async def test_asset_page_says_when_the_agent_is_too_old_to_send_logs(sqlite_db, event_db, monkeypatch):
    await _three_devices(sqlite_db)
    monkeypatch.setattr(routes.event_log_db, "status",
                        lambda: {"configured": True, "connected": True, "error": None}, raising=False)

    async def page(version, *, super_admin=True):
        return _asset_sections(await routes.asset_event_log_context(
            1, 11, can_edit=True, is_super_admin=super_admin, platform="linux",
            agent={"os": "linux", "agent_version": version}))

    html = await page("0.12.26")
    assert "RMM agent 0.12.26" in html and "0.12.39 or later" in html and 'href="/admin/tray' in html
    html = await page("0.12.26", super_admin=False)
    assert "0.12.39 or later" in html and "/admin/tray" not in html
    html = await page("0.12.39")
    # A healthy device can be quiet: say which lines it sends.
    assert "0.12.39 or later" not in html and "Warning or worse" in html


def test_event_logs_page_names_devices_whose_agent_is_too_old():
    env = _environment()
    env.globals["static_url"] = lambda path: path

    def page(**extra):
        return env.get_template("rmm/event_logs.html").render(
            company={"name": "Contoso"}, database={"configured": True, "connected": True, "error": None},
            default_logs=["System"], company_logs=[], entries=[], log_choices=[], level_filters=[], filters={},
            devices=[{"asset_id": 11, "asset_name": "web<1>", "platform": "linux", "platform_label": "Linux",
                      "agent_version": "0.12.26", "extra_files": [], "agent_too_old": bool(extra)}],
            can_edit=True, retention_days=30, csrf_token="tok", **extra)

    html = page(log_agent_versions={"linux": "0.12.39", "darwin": "0.12.40"}, outdated_devices=1, can_publish_agent=True)
    assert "1 Linux or macOS device has an RMM agent too old" in html and "macOS 0.12.40 or later" in html and 'href="/admin/tray' in html
    assert "RMM agent 0.12.26 is too old" in html and "web<1>" not in html
    assert "too old" not in page()


@pytest.mark.anyio
async def test_macs_send_their_unified_log(sqlite_db, event_db):
    _windows_agent, linux, mac = await _three_devices(sqlite_db)
    fault = _line(1, log="unified", provider="kernel", message="Failed to sync")
    await _save({"name": "Mac faults", "scope": "company", "action": "drop", "is_enabled": "1", "platform_choice": "1", "platform": "darwin"},
                conditions=[{"field": "log_name", "operator": "is", "value": "unified"},
                            {"field": "provider", "operator": "is", "value": "syncd"}])
    stats = await event_logs.ingest(mac, [fault, {**fault, "record_id": 2, "provider": "syncd"}])
    assert (stats["stored"], stats["dropped"]) == (1, 1)
    assert (await event_logs.ingest(linux, [fault]))["skipped"] == 1  # not one of its logs
    html = _asset_sections({**await _asset(12, "darwin"), "database": {"configured": True, "connected": True}})
    assert "Failed to sync" in html and "serious event from its unified log" in html and "Event ID" not in html
