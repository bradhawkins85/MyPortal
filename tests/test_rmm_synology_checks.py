"""Tests for Synology NAS RMM checks."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from starlette.datastructures import ImmutableMultiDict

from app.features.rmm import check_routes
from app.security.encryption import decrypt_secret, encrypt_secret
from app.services import rmm_checks, rmm_synology

SYNO = "1.3.6.1.4.1.6574"
GB = 1024 ** 3


def _form(**values):
    return ImmutableMultiDict([(key, str(value)) for key, value in values.items()])


def _nas(*, volumes=(("Volume 1", 400, 1000),), pools=(("Storage Pool 1", 0, 1000),), raid_status=None, disks=None,
         system=None):
    """What a NAS reports, as the agent sends it. Sizes are in GB."""

    values = {
        f"{SYNO}.1.1.0": 1, f"{SYNO}.1.2.0": 48, f"{SYNO}.1.3.0": 1, f"{SYNO}.1.4.1.0": 1, f"{SYNO}.1.4.2.0": 1,
        f"{SYNO}.1.5.1.0": "RS2212RP+", f"{SYNO}.1.5.3.0": "DSM 7.2-64570", f"{SYNO}.1.5.4.0": 2,
    }
    values.update({f"{SYNO}.1.{key}": value for key, value in (system or {}).items()})
    for index, (name, free, total) in enumerate([*volumes, *pools]):
        values[f"{SYNO}.3.1.1.2.{index}"] = name
        values[f"{SYNO}.3.1.1.3.{index}"] = (raid_status or {}).get(name, 1)
        values[f"{SYNO}.3.1.1.4.{index}"] = free * GB
        values[f"{SYNO}.3.1.1.5.{index}"] = total * GB
    for index, disk in enumerate(disks if disks is not None else [{}, {}]):
        values[f"{SYNO}.2.1.1.2.{index}"] = disk.get("name", f"Drive {index + 1}")
        values[f"{SYNO}.2.1.1.5.{index}"] = disk.get("status", 1)
        values[f"{SYNO}.2.1.1.6.{index}"] = disk.get("temperature", 40 + index)
        if disk.get("health", 1) is not None:
            values[f"{SYNO}.2.1.1.13.{index}"] = disk.get("health", 1)
    return [{"oid": oid, "value": str(value)} for oid, value in values.items()]


def _check(check_id=1, target="nas01.local", **settings):
    base = {"condition": "space", "volume": "*", "metric": "free_percent", "threshold": 15, "version": "v2c", "port": 161}
    return {"id": check_id, "check_type": "synology", "target": target, "settings": {**base, **settings},
            "duration_minutes": 0}


def _report(values=None, *, checks=(1,), host="nas01.local", port=161, error=None):
    return {"snmp_walks": [{"checks": list(checks), "host": host, "port": port, "values": values or [], "error": error}]}


def _result(values, **settings):
    return rmm_checks.evaluate(_check(**settings), _report(values))


# --- Low disk space ---------------------------------------------------------


def test_space_ignores_a_fully_allocated_storage_pool():
    assert _result(_nas()) == (False, "Volume 1: 400 GB free (40%)")


def test_space_fails_naming_the_volume_that_is_low():
    values = _nas(volumes=(("Volume 1", 90, 1000), ("Volume 2", 2048, 4096)))
    assert _result(values) == (True, "Volume 1: 90 GB free (9%)")
    assert _result(values, threshold=5) == (False, "Lowest: Volume 1: 90 GB free (9%)")


def test_space_by_gb_and_large_volumes():
    values = _nas(volumes=(("Volume 1", 5120, 102400),))
    assert _result(values, metric="free_gb", threshold=6000) == (True, "Volume 1: 5 TB free (5%)")
    assert _result(values, metric="free_gb", threshold=5000)[0] is False


def test_space_watches_one_named_volume():
    values = _nas(volumes=(("Volume 1", 10, 1000), ("Volume 2", 500, 1000)))
    assert _result(values, volume="volume 2") == (False, "Volume 2: 500 GB free (50%)")
    assert _result(values, volume="Volume 3") == (True, "Volume 3 was not found on the NAS")


def test_space_fails_for_a_volume_without_a_size():
    """A crashed volume can be listed with no size."""
    assert _result(_nas(volumes=(("Volume 1", 0, 0),))) == (True, "Volume 1: reports no size")


def test_space_without_any_volume_fails():
    assert _result(_nas(volumes=())) == (True, "No volumes were found on the NAS")


def test_space_gives_each_volume_its_own_row():
    values = _nas(volumes=(("Volume 1", 90, 1000), ("Volume 2", 500, 1000)))
    rows = rmm_checks.drive_results(_check(), _report(values))
    assert [(row["drive"], row["problem"], row["text"]) for row in rows] == [
        ("Volume 1", True, "90 GB free (9%)"), ("Volume 2", False, "500 GB free (50%)")]
    assert rmm_checks.drive_results(_check(condition="health"), _report(values)) is None


def test_an_unanswered_space_check_has_no_volume_rows():
    """So the asset page shows the failure, not the volumes' last results."""
    assert rmm_checks.drive_results(_check(), _report(error="request timeout")) == []


# --- Hardware health --------------------------------------------------------


def test_health_passes():
    assert _result(_nas(), condition="health") == (False, "RS2212RP+ healthy, 2 drives")


@pytest.mark.parametrize(("nas", "text"), [
    ({"raid_status": {"Volume 1": 11}}, "Volume 1: degraded"),
    ({"raid_status": {"Storage Pool 1": 12}}, "Storage Pool 1: crashed"),
    ({"disks": [{}, {"health": 2}]}, "Drive 2: health warning"),
    ({"disks": [{}, {"health": 3}]}, "Drive 2: health critical"),
    ({"disks": [{"health": 4}]}, "Drive 1: failing"),
    ({"disks": [{"status": 5, "health": None}]}, "Drive 1: crashed"),
    ({"disks": [{"status": 4}]}, "Drive 1: system partition failed"),
    ({"system": {"1.0": 2}}, "System fault"),
    ({"system": {"3.0": 2}}, "Power supply failed"),
    ({"system": {"4.1.0": 2}}, "System fan failed"),
    ({"system": {"4.2.0": 2}}, "CPU fan failed"),
])
def test_health_faults(nas, text):
    assert _result(_nas(**nas), condition="health") == (True, text)


def test_health_lists_every_fault():
    values = _nas(raid_status={"Volume 1": 11}, disks=[{}, {"status": 5, "health": 3}])
    assert _result(values, condition="health") == (True, "Volume 1: degraded; Drive 2: crashed, health critical")


@pytest.mark.parametrize(("status", "word"), [(2, "repairing"), (8, "parity checking"), (13, "scrubbing")])
def test_health_passes_during_maintenance(status, word):
    problem, text = _result(_nas(raid_status={"Volume 1": status}), condition="health")
    assert (problem, text) == (False, f"RS2212RP+ healthy, 2 drives; Volume 1 {word}")


def test_an_uninitialised_drive_is_not_a_fault():
    assert _result(_nas(disks=[{"status": 2}, {"status": 3}]), condition="health")[0] is False


# --- Temperature and DSM updates --------------------------------------------


def test_temperature():
    values = _nas(disks=[{"temperature": 44}, {"temperature": 63}])
    assert _result(values, condition="temperature", max_temperature_c=60) == (True, "Drive 2: 63 °C")
    assert _result(values, condition="temperature", max_temperature_c=65) == (False, "Hottest: Drive 2: 63 °C")
    hot = _nas(system={"2.0": 71})
    assert _result(hot, condition="temperature", max_temperature_c=60) == (True, "NAS: 71 °C")


def test_update():
    assert _result(_nas(), condition="update") == (False, "DSM 7.2-64570 is up to date")
    assert _result(_nas(system={"5.4.0": 1}), condition="update") == (
        True, "DSM update available (running DSM 7.2-64570)")
    assert _result(_nas(system={"5.4.0": 4}), condition="update") == (
        False, "DSM 7.2-64570; it could not check for updates")


# --- Answers that are missing -----------------------------------------------


@pytest.mark.parametrize("condition", list(rmm_synology.CONDITIONS))
def test_every_condition_fails_without_an_answer(condition):
    check = _check(condition=condition)
    assert rmm_checks.evaluate(check, _report(error="request timeout")) == (
        True, "No SNMP answer from nas01.local: request timeout")
    assert rmm_checks.evaluate(check, _report([])) == (
        True, "nas01.local answered, but without a Synology NAS's details")


@pytest.mark.parametrize("condition", ["health", "temperature", "update"])
def test_a_nas_that_leaves_the_details_out_does_not_pass(condition):
    values = [{"oid": f"{SYNO}.1.5.1.0", "value": "DS220+"}]
    assert _result(values, condition=condition)[0] is True


def test_waits_for_an_agent_that_can_read_a_nas():
    assert rmm_checks.evaluate(_check(), {"snmp": []}) is None
    assert rmm_checks.evaluate(_check(), {"snmp_walks": []}) is None
    assert rmm_checks.evaluate(_check(), _report(_nas(), checks=(2,))) is None
    # Still the address from before the check was edited.
    assert rmm_checks.evaluate(_check(), _report(_nas(), host="old-nas")) is None


def test_one_checks_wrong_password_is_not_hidden_by_anothers_right_one():
    report = {"snmp_walks": [*_report(_nas(), checks=(1,))["snmp_walks"],
                             *_report(checks=(2,), error="request timeout")["snmp_walks"]]}
    assert rmm_checks.evaluate(_check(1), report)[0] is False
    assert rmm_checks.evaluate(_check(2), report)[0] is True


# --- Settings ---------------------------------------------------------------


def _fields(**values):
    return _form(**{"snmp_host": "nas01.local", "snmp_version": "v2c", "synology_condition": "space",
                    "synology_threshold": "15", **values})


def test_parse_space():
    target, settings, duration, errors = rmm_checks.parse_settings(
        "synology", _fields(synology_volume="2", duration_minutes="5"))
    assert errors == {}
    assert (target, duration) == ("nas01.local", 5)
    assert settings == {"condition": "space", "volume": "Volume 2", "metric": "free_percent", "threshold": 15.0,
                        "version": "v2c", "port": 161}
    assert rmm_checks.parse_settings("synology", _fields())[1]["volume"] == "*"


def test_parse_temperature_keeps_only_its_own_settings():
    _target, settings, _duration, errors = rmm_checks.parse_settings(
        "synology", _fields(synology_condition="temperature", synology_temperature="55", synology_threshold=""))
    assert errors == {}
    assert settings == {"condition": "temperature", "max_temperature_c": 55.0, "version": "v2c", "port": 161}


@pytest.mark.parametrize(("fields", "error"), [
    ({"snmp_host": "bad host!"}, "snmp_host"),
    ({"snmp_version": "v1"}, "snmp_version"),
    ({"snmp_port": "0"}, "snmp_port"),
    ({"snmp_version": "v3"}, "snmp_username"),
    ({"synology_condition": "colour"}, "synology_condition"),
    ({"synology_threshold": "101"}, "synology_threshold"),
    ({"synology_threshold": ""}, "synology_threshold"),
    ({"synology_metric": "inodes"}, "synology_metric"),
    ({"synology_volume": "x" * 129}, "synology_volume"),
    ({"synology_condition": "temperature", "synology_temperature": "hot"}, "synology_temperature"),
])
def test_parse_rejects_bad_fields(fields, error):
    assert error in rmm_checks.parse_settings("synology", _fields(**fields))[3]


def test_override_key_separates_what_is_watched():
    key = rmm_checks.override_key
    assert key(_check()) == key(_check(2, threshold=5, target="NAS01.local"))
    others = [_check(volume="Volume 2"), _check(condition="health"), _check(target="nas02"), _check(port=1161)]
    assert len({key(check) for check in [_check(), *others]}) == 5


def test_describe():
    assert rmm_checks.describe(_check()) == "Free space on any volume of nas01.local is below 15%"
    assert rmm_checks.describe({**_check(volume="Volume 2", metric="free_gb", threshold=200), "duration_minutes": 5}) == (
        "Free space on Volume 2 of nas01.local is below 200 GB for 5 minutes")
    assert rmm_checks.describe(_check(condition="health")) == "nas01.local has a RAID, drive, fan, power or system fault"
    assert rmm_checks.describe(_check(condition="temperature", max_temperature_c=60)) == (
        "nas01.local or one of its drives is above 60 °C")
    assert rmm_checks.describe(_check(condition="update")) == "nas01.local has a DSM update available"


# --- What the agent is asked for --------------------------------------------


def _with_secret(check, community="s3cret"):
    check["settings"]["secret_encrypted"] = encrypt_secret(json.dumps({"snmp_community": community}))
    return check


def test_config_reads_a_nas_once_for_checks_that_share_its_details():
    config = rmm_checks.agent_config_for([
        _with_secret(_check(1)), _with_secret(_check(2, condition="health")),
        _with_secret(_check(3, condition="update"), community="other"),
    ])
    assert config["enabled"] is True
    assert config["snmp"] == []
    first, second = config["snmp_walks"]
    assert (first["checks"], first["community"], first["host"], first["port"]) == ([1, 2], "s3cret", "nas01.local", 161)
    assert (second["checks"], second["community"]) == ([3], "other")
    assert set(first["roots"]) == set(rmm_synology.roots("space")) | set(rmm_synology.roots("health"))
    assert len(first["roots"]) == len(set(first["roots"]))


def test_roots_cover_what_each_condition_reads():
    """Judging only what was walked gives the same answer as judging everything."""
    values = _nas(volumes=(("Volume 1", 90, 1000),), raid_status={"Volume 1": 11}, disks=[{"health": 3, "temperature": 70}],
                  system={"5.4.0": 1, "3.0": 2})
    for condition in rmm_synology.CONDITIONS:
        walked = [item for item in values
                  if any(item["oid"].startswith(root + ".") for root in rmm_synology.roots(condition))]
        settings = {"condition": condition, "max_temperature_c": 60}
        assert _result(walked, **settings) == _result(values, **settings)


def test_report_model_accepts_walks():
    payload = check_routes.AgentCheckReport(**_report(_nas()))
    assert rmm_checks.evaluate(_check(), payload.model_dump())[0] is False
    assert check_routes.AgentCheckReport(snmp_walks=None).snmp_walks == []


# --- Saving -----------------------------------------------------------------


@pytest.fixture
def saved(monkeypatch):
    create = AsyncMock(return_value=11)
    monkeypatch.setattr(rmm_checks.repo, "create_check", create)
    monkeypatch.setattr(rmm_checks.repo, "get_check", AsyncMock(return_value=None))
    monkeypatch.setattr(rmm_checks.assets_repo, "get_asset_by_id", AsyncMock(return_value={"id": 5, "company_id": 3}))
    return create


async def _save(is_super_admin=False, **fields):
    form = _fields(**{"name": "NAS space", "scope": "asset", "asset_id": "5", "check_type": "synology",
                      "target_mode": "all", "action": "none", "is_enabled": "1", **fields})
    return await rmm_checks.save_check(check_id=None, company_id=3, form=form, user_id=1, is_super_admin=is_super_admin)


def _source(**values):
    check = {"id": 8, "company_id": 3, "check_type": "synology", "name": "NAS health", "target": "nas01.local", "settings": {
        "condition": "health", "version": "v3", "port": 1161, "username": "mon", "security_level": "authPriv",
        "auth_protocol": "SHA", "priv_protocol": "AES",
        "secret_encrypted": encrypt_secret(json.dumps(
            {"snmp_auth_password": "authpass1", "snmp_priv_password": "privpass1"})),
    }}
    return {**check, **values}


@pytest.mark.asyncio
async def test_save_encrypts_the_community(saved):
    await _save(snmp_community="s3cret")
    values = saved.await_args.args[0]
    assert values["target"] == "nas01.local"
    assert "s3cret" not in json.dumps(values["settings"])
    assert json.loads(decrypt_secret(values["settings"]["secret_encrypted"])) == {"snmp_community": "s3cret"}


@pytest.mark.asyncio
async def test_save_needs_a_device_or_rules(saved):
    with pytest.raises(rmm_checks.CheckError) as raised:
        await _save(scope="company", snmp_community="s3cret")
    assert "scope" in raised.value.errors


@pytest.mark.asyncio
async def test_copied_details_bring_their_own_address(saved):
    """A saved password is only ever sent to the device it was saved for."""
    rmm_checks.repo.get_check.return_value = _source()
    await _save(snmp_same_as="8", snmp_host="attacker.example", snmp_community="typed")
    rmm_checks.repo.get_check.assert_awaited_with(8, with_secrets=True)
    values = saved.await_args.args[0]
    settings = values["settings"]
    assert values["target"] == "nas01.local"
    assert (settings["version"], settings["port"], settings["username"]) == ("v3", 1161, "mon")
    assert (settings["condition"], settings["volume"]) == ("space", "*")
    assert json.loads(decrypt_secret(settings["secret_encrypted"])) == {
        "snmp_auth_password": "authpass1", "snmp_priv_password": "privpass1"}


@pytest.mark.parametrize("source", [
    None,
    _source(company_id=4),
    _source(company_id=None),
    _source(check_type="ping"),
])
@pytest.mark.asyncio
async def test_details_are_not_copied_from_a_check_the_user_cannot_edit(saved, source):
    rmm_checks.repo.get_check.return_value = source
    with pytest.raises(rmm_checks.CheckError) as raised:
        await _save(snmp_same_as="8", snmp_community="typed")
    assert set(raised.value.errors) == {"snmp_same_as"}
    saved.assert_not_awaited()


@pytest.mark.asyncio
async def test_details_that_do_not_suit_are_explained_on_the_picker(saved):
    settings = {"oid": "1.3.6.1.2.1.1.3.0", "version": "v1", "port": 161,
                "secret_encrypted": encrypt_secret(json.dumps({"snmp_community": "s3cret"}))}
    rmm_checks.repo.get_check.return_value = _source(check_type="snmp", settings=settings)
    with pytest.raises(rmm_checks.CheckError) as raised:
        await _save(snmp_same_as="8")
    assert set(raised.value.errors) == {"snmp_same_as"}


# --- Pages ------------------------------------------------------------------


def test_form_values_round_trip():
    check = _with_secret({**_check(volume="Volume 2", metric="free_gb", threshold=200, port=1161), "company_id": 3,
                          "is_enabled": True, "actions": []})
    values = check_routes.form_values(check)
    assert (values["snmp_host"], values["snmp_port"], values["synology_condition"]) == ("nas01.local", "1161", "space")
    assert (values["synology_volume"], values["synology_metric"], values["synology_threshold"]) == (
        "Volume 2", "free_gb", "200")
    assert values["snmp_saved"]["snmp_community"] is True
    assert "s3cret" not in json.dumps(values, default=str)
    assert rmm_checks.parse_settings("synology", _form(**values))[:2] == (
        "nas01.local", {key: value for key, value in check["settings"].items() if key != "secret_encrypted"})


def test_a_new_check_starts_with_the_defaults():
    values = check_routes._blank_check(5, "synology")
    assert (values["synology_threshold"], values["synology_temperature"], values["duration_minutes"]) == ("15", "60", 5)


def test_asset_page_rows_describe_their_own_volume():
    check = _check()
    state = {"status": "failing", "drives": [
        {"drive": "Volume 1", "status": "failing", "value_text": "90 GB free (9%)", "problem_since": None, "changed_at": None}]}
    rows = check_routes._drive_rows(check, {"id": 1}, state)
    assert rows[0]["description"] == "Free space on Volume 1 of nas01.local is below 15%"


def test_migration_column_fits_the_type():
    assert len("synology") <= 16
    assert "check_type VARCHAR(16)" in Path("migrations/478_rmm_checks.sql").read_text()


# --- NAS devices found by the network scanner -------------------------------


def _discovered(device_id=1, **values):
    return {"id": device_id, "hostname": "nas01", "ip_address": "192.168.1.20", "mac_vendor": "Synology Incorporated",
            "os_details": None, "device_type_name": None, "scanner_asset_id": 5, "scanner_asset_name": "SERVER01",
            "scanner_hostname": "server01", **values}


@pytest.mark.parametrize(("values", "expected"), [
    ({}, True),
    ({"mac_vendor": None, "hostname": "DiskStation"}, True),
    ({"mac_vendor": "Intel Corporate", "hostname": "RackStation.local"}, True),
    ({"mac_vendor": None, "hostname": None, "os_details": "Synology DiskStation Manager 7"}, True),
    ({"mac_vendor": None, "device_type_name": "Synology NAS"}, True),
    ({"mac_vendor": "QNAP Systems, Inc."}, False),
    ({"mac_vendor": None, "hostname": None}, False),
])
def test_recognises_a_synology_found_by_the_scanner(values, expected):
    assert rmm_synology.is_synology(_discovered(**values)) is expected


@pytest.fixture
def network(monkeypatch):
    """A company with two discovered NAS devices; only SERVER01 has an RMM agent."""

    class Main:
        allowed = True

        async def _get_effective_company_membership(self, request, user_id, company_id):
            return {}

        def _membership_menu_can(self, user, membership, key, write=False):
            assert (key, write) == ("menu.network_devices", False)
            return self.allowed

    main = Main()
    monkeypatch.setattr(check_routes, "_assets_routes", lambda: type("Routes", (), {"_main": staticmethod(lambda: main)}))
    monkeypatch.setattr(check_routes.network_devices_repo, "list_for_company", AsyncMock(return_value=[
        _discovered(1), _discovered(2, hostname=None, ip_address="192.168.9.9", scanner_asset_id=6, scanner_asset_name="OLD-PC"),
        _discovered(3, hostname="printer", mac_vendor="Brother"),
    ]))
    monkeypatch.setattr(check_routes.rmm_repo, "list_company_agents", AsyncMock(return_value=[{"asset_id": 5}]))
    return main


@pytest.mark.asyncio
async def test_form_lists_the_nas_devices_the_scanner_found(network):
    checks = [{"check_type": "synology", "target": "192.168.9.9"}, {"check_type": "ping", "target": "192.168.1.20"}]
    found = await check_routes.discovered_nas(None, {"id": 1}, 3, checks=checks)
    assert found == [
        {"id": 1, "host": "192.168.1.20", "asset_id": 5, "label": "nas01 (192.168.1.20), seen by SERVER01"},
        {"id": 2, "host": "192.168.9.9", "asset_id": None, "label": "192.168.9.9, seen by OLD-PC, already has a check"},
    ]
    check_routes.network_devices_repo.list_for_company.assert_awaited_with(3)


@pytest.mark.asyncio
async def test_discovered_devices_need_permission_to_see_network_devices(network):
    network.allowed = False
    assert await check_routes.discovered_nas(None, {"id": 1}, 3) == []
    assert len(await check_routes.discovered_nas(None, {"id": 1, "is_super_admin": True}, 3)) == 2


@pytest.mark.asyncio
async def test_opening_the_form_from_network_devices_fills_it_in(network, monkeypatch):
    monkeypatch.setattr(check_routes, "_load", AsyncMock(return_value=({"id": 1}, {}, 3, True)))
    render = AsyncMock()
    monkeypatch.setattr(check_routes, "_render", render)

    async def opened(device_id):
        await check_routes.checks_page(None, check=None, new=True, asset_id=None, check_type="synology", copy_of=None,
                                       metric=None, discovered=device_id)
        return render.await_args.kwargs["editing"]

    editing = await opened(1)
    assert (editing["check_type"], editing["snmp_host"], editing["scope"], editing["asset_id"]) == (
        "synology", "192.168.1.20", "asset", 5)
    # Its scanner has no RMM agent to poll it with, so the technician chooses a device.
    editing = await opened(2)
    assert (editing["snmp_host"], editing["scope"], editing["asset_id"]) == ("192.168.9.9", "asset", None)
    for unknown in (3, 99):
        with pytest.raises(check_routes.HTTPException) as raised:
            await opened(unknown)
        assert raised.value.status_code == 404


def test_network_devices_offers_the_check_only_for_a_synology():
    template = Path("app/templates/devices/index.html").read_text(encoding="utf-8")
    link = template.index("/rmm/checks?new=1&amp;type=synology&amp;discovered={{ device.id }}")
    assert "{% if device.id in synology_ids %}" in template[link - 200:link]
