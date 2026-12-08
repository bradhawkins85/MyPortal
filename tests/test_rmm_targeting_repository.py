"""Inventory loading must preserve company boundaries and unknown values."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest

from app.repositories import chocolatey_catalog as catalog_repo, rmm_targeting as targeting
from app.services import asset_presence


class _Database:
    def __init__(self, connection):
        self.connection = connection
        self.calls = []

    async def fetch_all(self, sql, params=()):
        self.calls.append((sql, params))
        cursor = self.connection.execute(sql.replace("%s", "?"), params)
        return [dict(row) for row in cursor.fetchall()]

    async def fetch_one(self, sql, params=()):
        rows = await self.fetch_all(sql, params)
        return rows[0] if rows else None


@pytest.fixture
def inventory_db(monkeypatch):
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.executescript("""
        CREATE TABLE companies (id INTEGER PRIMARY KEY, name TEXT, archived INT, is_vip INT,
                                trello_token TEXT);
        CREATE TABLE rmm_agents (id INTEGER PRIMARY KEY, company_id INT, asset_id INT, status TEXT,
            hostname TEXT, os TEXT, os_version TEXT, arch TEXT, agent_version TEXT,
            last_ip TEXT, last_seen_utc TEXT);
        CREATE TABLE assets (id INTEGER PRIMARY KEY, company_id INT, name TEXT,
            archived_at TEXT, type TEXT, asset_type TEXT, motherboard_manufacturer TEXT,
            ram_gb INT, hdd_size TEXT);
        CREATE TABLE company_variable_definitions (id INTEGER PRIMARY KEY, name TEXT, is_secret INT DEFAULT 0);
        CREATE TABLE company_variable_values (company_id INT, variable_id INT, value TEXT);
        CREATE TABLE asset_custom_field_definitions (id INTEGER PRIMARY KEY, name TEXT, field_type TEXT);
        CREATE TABLE asset_custom_field_values (asset_id INT, field_definition_id INT,
            value_text TEXT, value_date TEXT, value_boolean INT);
        CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT);
        CREATE TABLE asset_tags (asset_id INT, tag_id INT);
        CREATE TABLE company_tags (company_id INT, tag_id INT);
        CREATE TABLE asset_tag_blocks (asset_id INT, tag_id INT);
        CREATE TABLE ip_addresses (id INTEGER PRIMARY KEY, company_id INT, asset_id INT, address TEXT);
        CREATE TABLE asset_interfaces (asset_id INT, company_id INT, ip_address_id INT);
        CREATE TABLE rmm_device_inventory (agent_id INTEGER PRIMARY KEY, company_id INT, asset_id INT,
            received_at TEXT, manufacturer TEXT, model TEXT, cpu_model TEXT, cpu_cores INT,
            cpu_logical_processors INT, ram_bytes INT, disk_total_bytes INT,
            system_disk_free_bytes INT, os_name TEXT, os_version TEXT, os_build TEXT,
            bios_version TEXT, domain TEXT, arch TEXT, hostname TEXT, last_boot_at TEXT, details_json TEXT);
        CREATE TABLE rmm_device_software (agent_id INT, name TEXT, version TEXT, publisher TEXT,
            source TEXT);
        CREATE TABLE rmm_chocolatey_packages (package_id TEXT PRIMARY KEY, title TEXT, version TEXT);
        CREATE TABLE rmm_chocolatey_software_matches (name TEXT PRIMARY KEY, package_id TEXT);
        CREATE TABLE vuln_findings (id INTEGER PRIMARY KEY, agent_id INT, company_id INT, cve_id TEXT,
            software_name TEXT, status TEXT);
        INSERT INTO companies VALUES (1, 'VIP', 0, 1, 'private-token'), (2, 'Other', 0, 0, NULL),
                                     (3, 'Archived', 1, 1, NULL);
        INSERT INTO rmm_agents (id, company_id, asset_id, status, hostname, os_version, arch,
                               agent_version, last_ip)
            VALUES (1, 1, 10, 'active', 'VIP-SERVER', '10.0.20348', 'amd64', '1.2.3', '198.51.100.1'),
                   (2, 1, 30, 'active', NULL, NULL, NULL, NULL, NULL),
                   (3, 1, 10, 'revoked', NULL, NULL, NULL, NULL, NULL),
                   (4, 2, 20, 'active', NULL, NULL, NULL, NULL, NULL),
                   (5, 3, NULL, 'active', NULL, NULL, NULL, NULL, NULL);
        INSERT INTO assets VALUES (10, 1, 'Server', NULL, 'Server', 'server', 'Dell', 32, '1 TB'),
                                  (20, 2, 'Other device', NULL, 'Workstation', 'workstation', NULL, 16, 'Disk model 512GB'),
                                  (30, 1, 'Archived device', '2026-10-01', 'Server', 'server', NULL, NULL, NULL);
        INSERT INTO company_variable_definitions VALUES (1, 'Tier', 0), (2, 'API key', 1), (3, 'Missing', 0);
        INSERT INTO company_variable_values VALUES (1, 1, 'Gold'), (1, 2, 'company-secret'), (2, 1, 'Other tier');
        INSERT INTO asset_custom_field_definitions VALUES (1, 'VPN required', 'checkbox'),
                                                          (2, 'Site', 'text'), (3, 'Renewal', 'date');
        INSERT INTO asset_custom_field_values VALUES (10, 1, NULL, NULL, 0),
                                                     (10, 2, 'Brisbane', NULL, NULL),
                                                     (10, 3, NULL, '2027-01-02', NULL),
                                                     (20, 2, 'Private site', NULL, NULL);
        INSERT INTO tags VALUES (1, 'Managed'), (2, 'Local'), (3, 'Blocked');
        INSERT INTO company_tags VALUES (1, 1), (1, 3), (2, 2);
        INSERT INTO asset_tags VALUES (10, 2);
        INSERT INTO asset_tag_blocks VALUES (10, 3);
        INSERT INTO ip_addresses VALUES (1, 1, 10, '10.1.2.3'), (2, 1, NULL, '2001:db8::1'),
                                        (3, 2, 10, '192.0.2.99'), (4, 1, 10, 'invalid');
        INSERT INTO asset_interfaces VALUES (10, 1, 2), (10, 1, 3);
    """)
    adapter = _Database(connection)
    monkeypatch.setattr(targeting, "db", adapter)
    monkeypatch.setattr(catalog_repo, "db", adapter)
    # Tactical RMM on: synced asset values are used as stored (no tray overlay).
    async def module_on(_slug):
        return True

    monkeypatch.setattr(asset_presence, "module_enabled", module_on)
    yield adapter
    connection.close()


def _agent(agent_id=1, *, company_id=1, asset_id=10):
    return {"id": agent_id, "company_id": company_id, "asset_id": asset_id,
            "hostname": "VIP-SERVER", "arch": "amd64", "agent_version": "1.2.3",
            "os_version": "10.0.20348", "last_ip": "198.51.100.1", "status": "active",
            "auth_token_hash": "private-hash"}


def _snapshot(inventory_db, *, agent_id=1, company_id=1, asset_id=10, received_at="2026-10-12",
              details=None):
    inventory_db.connection.execute(
        "INSERT INTO rmm_device_inventory (agent_id, company_id, asset_id, received_at, details_json) "
        "VALUES (?, ?, ?, ?, ?)", (agent_id, company_id, asset_id, received_at, json.dumps(details or {})),
    )


@pytest.mark.asyncio
async def test_context_loads_inventory_and_preserves_typed_fields(inventory_db):
    _snapshot(inventory_db, details={"network_adapters": [{"addresses": ["10.2.3.4/24", "invalid"]}]})
    inventory_db.connection.execute("""
        UPDATE rmm_device_inventory SET manufacturer='HP', model='ProLiant', cpu_model='Xeon',
            cpu_cores=12, cpu_logical_processors=24, ram_bytes=?, disk_total_bytes=?,
            system_disk_free_bytes=?, os_name='Windows Server', os_version='10.0.20348',
            os_build='20348', bios_version='2.1', domain='example.test' WHERE agent_id=1
    """, (64 * 1024 ** 3, 512 * 1024 ** 3, 20 * 1024 ** 3))
    inventory_db.connection.execute("INSERT INTO rmm_device_software (agent_id, name, version, publisher) "
                                    "VALUES (1, 'WireGuard', '1.0', 'WireGuard Project')")
    contexts = await targeting.contexts_for_agents([_agent()])
    context = contexts[1]
    assert context["company"]["vip"] is True
    assert context["company"]["pending_approval"] is None
    assert context["company"]["is_demo"] is None
    assert context["company"]["agent_count"] == 2
    assert context["asset"]["catalogue_type"] == "server"
    assert context["asset"]["manufacturer"] == "HP"
    assert context["asset"]["model"] == "ProLiant"
    assert context["asset"]["ram_gb"] == 64
    assert context["asset"]["cpu_cores"] == 12
    assert context["asset"]["cpu_logical_processors"] == 24
    assert context["asset"]["hdd_size"] == "1 TB"
    assert context["asset"]["disk_gb"] == 512
    assert context["asset"]["disk_free_gb"] == 20
    assert context["asset"]["os_version"] == "10.0.20348"
    assert context["agent"]["architecture"] == "amd64"
    assert context["agent"]["version"] == "1.2.3"
    assert context["software"] == ["WireGuard"]
    assert context["software_versions"] == {"WireGuard": ["1.0"]}
    assert context["software_publishers"] == {"WireGuard": ["WireGuard Project"]}
    assert context["asset_custom"]["VPN required"] is False
    assert context["asset_custom"]["1"] is False
    assert context["asset_custom"]["Site"] == "Brisbane"
    assert context["asset_custom"]["Renewal"] == "2027-01-02"
    assert context["company_variables"] == {"Tier": "Gold", "1": "Gold"}
    assert context["asset_tags"] == ["Local", "Managed"]
    assert context["company_tags"] == ["Blocked", "Managed"]
    assert set(context["asset"]["ip_address"]) == {"10.1.2.3", "2001:db8::1", "10.2.3.4"}
    assert "trello_token" not in context["company"]
    assert "auth_token_hash" not in context["agent"]
    assert "198.51.100.1" not in context["asset"]["ip_address"]


@pytest.mark.asyncio
async def test_missing_cross_company_and_archived_records_are_not_used(inventory_db):
    inventory_db.connection.execute("UPDATE rmm_agents SET asset_id=20 WHERE id=1")
    inventory_db.connection.execute("INSERT INTO rmm_agents (id, company_id, status) VALUES (7, 1, 'active')")
    contexts = await targeting.contexts_for_agents([
        _agent(1, asset_id=20), _agent(2, asset_id=30),
        _agent(5, company_id=3, asset_id=None), _agent(6, company_id=99, asset_id=None),
        _agent(7, asset_id=None),
    ])
    assert set(contexts) == {1, 2, 7}
    for context in contexts.values():
        assert context["asset"] is None
        assert context["asset_custom"] is None
        assert context["asset_tags"] is None
        assert context["company_variables"] == {"Tier": "Gold", "1": "Gold"}
    assert contexts[1]["software"] is None
    assert contexts[2]["software"] is None


@pytest.mark.asyncio
async def test_batch_loading_has_bounded_queries_and_does_not_read_unrelated_data(inventory_db, monkeypatch):
    monkeypatch.setattr(targeting, "_BATCH_SIZE", 2)
    inventory_db.connection.execute("UPDATE rmm_agents SET asset_id=NULL WHERE id=2")
    await targeting.contexts_for_agents([
        _agent(1), _agent(2, asset_id=None), _agent(4, company_id=2, asset_id=20),
    ])
    # One global query for custom field definitions (defaults); the rest are batched.
    assert len(inventory_db.calls) == 14
    assert max(len(params) for _, params in inventory_db.calls) <= 4
    for sql, params in inventory_db.calls:
        if "FROM asset_custom_field_definitions d" in sql and "JOIN" not in sql:
            assert params == ()
            continue
        assert " IN (" in sql
        assert 3 not in params


@pytest.mark.asyncio
async def test_software_distinguishes_unknown_empty_failed_and_reassigned_inventory(inventory_db):
    _snapshot(inventory_db, agent_id=1, company_id=2)
    _snapshot(inventory_db, agent_id=2, asset_id=30)
    _snapshot(inventory_db, agent_id=4, company_id=2, asset_id=20,
              details={"errors": ["software: permission denied"]})
    contexts = await targeting.contexts_for_agents([
        _agent(1), _agent(2, asset_id=30), _agent(4, company_id=2, asset_id=20),
    ])
    assert contexts[1]["software"] is None
    assert contexts[2]["software"] == []
    assert contexts[2]["software_versions"] == {}
    assert contexts[4]["software"] is None
    assert contexts[4]["software_versions"] is None


@pytest.mark.asyncio
async def test_inventory_without_canonical_asset_exposes_only_device_facts(inventory_db):
    inventory_db.connection.execute("UPDATE rmm_agents SET asset_id=NULL WHERE id=1")
    _snapshot(inventory_db, asset_id=None)
    inventory_db.connection.execute("UPDATE rmm_device_inventory SET manufacturer='Dell', ram_bytes=?", (16 * 1024 ** 3,))
    context = (await targeting.contexts_for_agents([_agent(asset_id=None)]))[1]
    assert context["asset"]["manufacturer"] == "Dell"
    assert context["asset"]["ram_gb"] == 16
    assert context["asset"]["id"] is None
    assert context["asset"]["name"] is None
    assert context["asset_tags"] is None
    assert context["asset_custom"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("error,known", [
    ("software: permission denied", False), ("powershell: process failed", False),
    ("system_profiler: invalid JSON", False), ("gpus: permission denied", True),
])
async def test_software_collector_failures_do_not_become_known_empty(inventory_db, error, known):
    _snapshot(inventory_db, details={"errors": [error]})
    context = (await targeting.contexts_for_agents([_agent()]))[1]
    assert context["software"] == ([] if known else None)
    assert context["software_versions"] == ({} if known else None)
    assert context["software_publishers"] == ({} if known else None)


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", ["broken JSON", "[]", "null",
    '{"errors":"software: failed"}', '{"errors":{"powershell":"failed"}}',
    '{"errors":[null]}', '{"errors":null}'])
async def test_invalid_inventory_details_leave_software_and_unrecorded_ips_unknown(inventory_db, raw):
    _snapshot(inventory_db)
    inventory_db.connection.execute("UPDATE rmm_device_inventory SET details_json=?", (raw,))
    inventory_db.connection.execute("DELETE FROM ip_addresses WHERE asset_id=10")
    inventory_db.connection.execute("DELETE FROM asset_interfaces WHERE asset_id=10")
    context = (await targeting.contexts_for_agents([_agent()]))[1]
    assert context["software"] is None
    assert context["software_versions"] is None
    assert context["asset"]["ip_address"] is None


@pytest.mark.asyncio
async def test_unrecorded_canonical_ips_are_unknown_without_native_collection(inventory_db):
    inventory_db.connection.execute("DELETE FROM ip_addresses WHERE asset_id=10")
    inventory_db.connection.execute("DELETE FROM asset_interfaces WHERE asset_id=10")
    context = (await targeting.contexts_for_agents([_agent()]))[1]
    assert context["asset"]["ip_address"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("error,expected", [(None, []), ("network: failed", None),
    ("powershell: failed", None), ("system_profiler: failed", None), ("gpus: failed", [])])
async def test_native_empty_network_inventory_requires_successful_collection(inventory_db, error, expected):
    inventory_db.connection.execute("DELETE FROM ip_addresses WHERE asset_id=10")
    inventory_db.connection.execute("DELETE FROM asset_interfaces WHERE asset_id=10")
    _snapshot(inventory_db, details={"network_adapters": [], "errors": [error] if error else []})
    context = (await targeting.contexts_for_agents([_agent()]))[1]
    assert context["asset"]["ip_address"] == expected


@pytest.mark.asyncio
async def test_recorded_ips_remain_available_when_native_collection_failed(inventory_db):
    from app.services.rmm_targeting import matches_rules

    _snapshot(inventory_db, details={"network_adapters": [], "errors": ["powershell: failed"]})
    context = (await targeting.contexts_for_agents([_agent()]))[1]
    assert set(context["asset"]["ip_address"]) == {"10.1.2.3", "2001:db8::1"}
    assert context["incomplete_fields"] == ["asset.ip_address"]
    assert matches_rules({"operator": "and", "children": [
        {"field": "asset.ip_address", "operator": "in_subnet", "value": "10.0.0.0/8"},
    ]}, context)
    assert not matches_rules({"operator": "and", "children": [
        {"field": "asset.ip_address", "operator": "not_in_subnet", "value": "192.168.0.0/16"},
    ]}, context)


@pytest.mark.asyncio
async def test_agent_reassignment_after_input_snapshot_is_excluded(inventory_db):
    assert await targeting.contexts_for_agents([_agent(asset_id=20)]) == {}


@pytest.mark.asyncio
async def test_numeric_names_cannot_impersonate_other_definition_ids(inventory_db):
    inventory_db.connection.executescript("""
        INSERT INTO asset_custom_field_definitions VALUES (15, '16', 'text'), (16, 'Absent field', 'text');
        INSERT INTO asset_custom_field_values VALUES (10, 15, 'numeric field name', NULL, NULL);
        INSERT INTO company_variable_definitions VALUES (15, '16', 0), (16, 'Absent variable', 0);
        INSERT INTO company_variable_values VALUES (1, 15, 'numeric variable name');
    """)
    context = (await targeting.contexts_for_agents([_agent()]))[1]
    assert context["asset_custom"]["15"] == "numeric field name"
    # ID 16 is a defined field with no value: known empty, never field "16"'s value.
    assert context["asset_custom"]["16"] is None
    assert context["company_variables"]["15"] == "numeric variable name"
    assert "16" not in context["company_variables"]
    inventory_db.connection.executescript("""
        INSERT INTO asset_custom_field_values VALUES (10, 16, 'actual field value', NULL, NULL);
        INSERT INTO company_variable_values VALUES (1, 16, 'actual variable value');
    """)
    context = (await targeting.contexts_for_agents([_agent()]))[1]
    assert context["asset_custom"]["16"] == "actual field value"
    assert context["company_variables"]["16"] == "actual variable value"


@pytest.mark.asyncio
async def test_nullable_company_flags_stay_unknown_and_explicit_false_is_preserved(inventory_db):
    inventory_db.connection.executescript("""
        ALTER TABLE companies ADD COLUMN pending_approval TEXT;
        ALTER TABLE companies ADD COLUMN is_demo TEXT;
        UPDATE companies SET pending_approval='false', is_demo='0' WHERE id=1;
        UPDATE companies SET is_vip=NULL, is_demo='1' WHERE id=2;
    """)
    contexts = await targeting.contexts_for_agents([_agent(), _agent(4, company_id=2, asset_id=20)])
    assert contexts[1]["company"]["vip"] is True
    assert contexts[1]["company"]["pending_approval"] is False
    assert contexts[1]["company"]["is_demo"] is False
    assert contexts[4]["company"]["vip"] is None
    assert contexts[4]["company"]["pending_approval"] is None
    assert contexts[4]["company"]["is_demo"] is True


@pytest.mark.parametrize("raw,expected", [(None, None), ("unknown", None), (2, None),
    (0, False), (1, True), (False, False), (True, True), ("false", False), ("true", True)])
def test_company_boolean_conversion_preserves_unknown_flags(raw, expected):
    assert targeting._boolean(raw) is expected


@pytest.mark.parametrize("raw,expected", [("512 GB", 512), ("1.5 TiB", 1536),
    ("256", 256), ("Disk model 512GB", None), ("512 GB | 1 TB", None), (None, None)])
def test_disk_capacity_only_uses_unambiguous_values(raw, expected):
    assert targeting._capacity_gb(raw) == expected


@pytest.mark.asyncio
async def test_empty_or_invalid_agents_do_not_query(inventory_db):
    assert await targeting.contexts_for_agents([]) == {}
    assert await targeting.contexts_for_agents([{"id": True, "company_id": 1}]) == {}
    assert inventory_db.calls == []


@pytest.mark.asyncio
async def test_asset_context_without_rmm_agent_uses_asset_company_and_device_facts(inventory_db):
    context = await targeting.context_for_asset(
        1, 10, agent={"hostname": "TRAY-PC", "os": "windows", "os_version": "10.0.22631",
                      "last_ip": "203.0.113.5", "auth_token_hash": "private"},
    )
    assert context["company"]["name"] == "VIP" and context["company"]["vip"] is True
    assert context["company"]["agent_count"] == 2
    assert context["company_variables"] == {"Tier": "Gold", "1": "Gold"}
    assert context["company_tags"] == ["Blocked", "Managed"]
    assert context["asset_tags"] == ["Local", "Managed"]
    assert context["asset_custom"]["Site"] == "Brisbane"
    assert context["asset"]["ip_address"] == ["10.1.2.3", "2001:db8::1"]
    assert context["asset"]["os_version"] == "10.0.22631"
    assert context["agent"]["hostname"] == "TRAY-PC" and context["agent"]["id"] is None
    assert "auth_token_hash" not in json.dumps(context, default=str)
    assert context["software"] is None  # unknown, so software rules never match


@pytest.mark.asyncio
async def test_asset_context_keeps_company_boundaries(inventory_db):
    assert await targeting.context_for_asset(3, None) is None  # archived company
    assert await targeting.context_for_asset(None, 10) is None
    other = await targeting.context_for_asset(2, 10)  # asset belongs to company 1
    assert other["company"]["name"] == "Other"
    assert other["asset"] is None and other["asset_custom"] is None and other["asset_tags"] is None
    archived_asset = await targeting.context_for_asset(1, 30)
    assert archived_asset["asset"] is None


@pytest.mark.asyncio
async def test_without_tactical_rmm_asset_status_follows_the_tray_agent(inventory_db, monkeypatch):
    async def only_trmm_off(slug):
        return slug != "tacticalrmm"

    seen = datetime.now(timezone.utc)
    monkeypatch.setattr(asset_presence, "module_enabled", only_trmm_off)
    monkeypatch.setattr(asset_presence.tray_repo, "list_active_devices_by_asset_ids", AsyncMock(
        return_value={10: {"last_seen_utc": seen, "console_user": "CORP\\alice"}}))

    contexts = await targeting.contexts_for_agents([_agent()])
    single = await targeting.context_for_asset(1, 10)

    for asset in (contexts[1]["asset"], single["asset"]):
        assert asset["status"] == "online"
        assert asset["last_sync"] == seen
        assert asset["last_user"] == "CORP\\alice"


@pytest.mark.asyncio
async def test_open_vulnerability_findings_follow_known_software_and_company(inventory_db):
    _snapshot(inventory_db, agent_id=1)
    _snapshot(inventory_db, agent_id=4, company_id=2, asset_id=20)
    inventory_db.connection.executescript("""
        INSERT INTO rmm_device_software (agent_id, name, version, publisher)
            VALUES (1, 'Google Chrome', '120.0', 'Google');
        INSERT INTO vuln_findings (agent_id, company_id, cve_id, software_name, status) VALUES
            (1, 1, 'CVE-2026-0001', 'Google Chrome', 'open'),
            (1, 1, 'CVE-2026-0002', 'Google Chrome', 'open'),
            (1, 1, 'CVE-2026-0003', '7-Zip', 'accepted'),
            (1, 1, 'CVE-2026-0004', 'WinRAR', 'resolved'),
            (1, 2, 'CVE-2026-0005', 'Other company app', 'open'),
            (2, 1, 'CVE-2026-0006', 'Unknown inventory app', 'open');
    """)
    contexts = await targeting.contexts_for_agents([
        _agent(1), _agent(2, asset_id=30), _agent(4, company_id=2, asset_id=20),
    ])
    assert contexts[1]["vulnerable_software"] == ["Google Chrome"]
    # Not Windows: no update MyPortal can apply, so the vulnerable app has none.
    assert contexts[1]["vulnerability"] == {"has_vulnerable_software": True,
                                            "has_updatable_vulnerable_software": False}
    assert contexts[4]["vulnerable_software"] == []
    assert contexts[4]["vulnerability"] == {"has_vulnerable_software": False,
                                            "has_updatable_vulnerable_software": False}
    # Agent 2 has no inventory snapshot, so its software (and findings) are unknown.
    assert contexts[2]["vulnerable_software"] is None
    assert contexts[2]["vulnerability"] == {"has_vulnerable_software": None,
                                            "has_updatable_vulnerable_software": None}


@pytest.mark.asyncio
async def test_missing_vulnerability_table_leaves_findings_unknown(inventory_db):
    _snapshot(inventory_db, agent_id=1)
    inventory_db.connection.execute("DROP TABLE vuln_findings")
    context = (await targeting.contexts_for_agents([_agent(1)]))[1]
    assert context["software"] == []
    assert context["vulnerable_software"] is None
    assert context["vulnerability"] == {"has_vulnerable_software": None,
                                        "has_updatable_vulnerable_software": None}


@pytest.mark.asyncio
async def test_asset_context_without_agent_has_unknown_vulnerabilities(inventory_db):
    context = await targeting.context_for_asset(1, 10)
    assert context["vulnerable_software"] is None
    assert context["updatable_software"] is None
    assert context["vulnerability"] == {"has_vulnerable_software": None,
                                        "has_updatable_vulnerable_software": None}


def _updatable_fixture(inventory_db):
    _snapshot(inventory_db, agent_id=1)
    _snapshot(inventory_db, agent_id=4, company_id=2, asset_id=20)
    inventory_db.connection.executescript("""
        UPDATE rmm_agents SET os = 'windows' WHERE id IN (1, 4);
        INSERT INTO rmm_chocolatey_packages VALUES ('googlechrome', 'Google Chrome', '131.0.1'),
            ('7zip', '7-Zip', '24.08'), ('notepadplusplus', 'Notepad++', '8.7'),
            ('vlc', 'VLC media player', '3.0.21'), ('vlc-nightly', 'VLC Nightly', '4.0');
        INSERT INTO rmm_chocolatey_software_matches VALUES ('7-Zip 23.01 (x64)', '7zip'),
            ('VLC', 'vlc'), ('VLC Nightly Alias', 'vlc-nightly');
        INSERT INTO rmm_device_software (agent_id, name, version, publisher, source) VALUES
            (1, 'Google Chrome', '120.0', 'Google', 'registry'),
            (1, '7-Zip 23.01 (x64)', '23.01', 'Igor Pavlov', 'registry'),
            (1, 'Notepad++', '8.7', 'Notepad++ Team', 'registry'),
            (1, 'Zoom', '5.0', 'Zoom', 'user'),
            (1, 'Paint.NET', '4.0', 'dotPDN', 'registry'),
            (4, 'Google Chrome', '120.0', 'Google', 'registry'),
            (4, 'Google Chrome', '131.0', 'Google', 'registry');
        INSERT INTO vuln_findings (agent_id, company_id, cve_id, software_name, status) VALUES
            (1, 1, 'CVE-2026-0001', 'Google Chrome', 'open'),
            (4, 2, 'CVE-2026-0002', 'Google Chrome', 'open');
    """)


@pytest.mark.asyncio
async def test_installed_apps_with_newer_catalogue_version_are_updatable(inventory_db):
    _updatable_fixture(inventory_db)
    contexts = await targeting.contexts_for_agents([_agent(1), _agent(4, company_id=2, asset_id=20)])
    # Newer catalogue version via title and saved match; same version, per-user
    # installs and unmatched apps are not updatable.
    assert contexts[1]["updatable_software"] == ["7-Zip 23.01 (x64)", "Google Chrome"]
    assert contexts[1]["vulnerability"]["has_updatable_vulnerable_software"] is True
    # Two installations of one app are ambiguous, as for the one-off upgrade.
    assert contexts[4]["updatable_software"] == []
    assert contexts[4]["vulnerability"] == {"has_vulnerable_software": True,
                                            "has_updatable_vulnerable_software": False}


@pytest.mark.asyncio
async def test_catalogue_failure_leaves_update_availability_unknown(inventory_db):
    _updatable_fixture(inventory_db)
    inventory_db.connection.execute("DROP TABLE rmm_chocolatey_packages")
    context = (await targeting.contexts_for_agents([_agent(1)]))[1]
    assert context["software"]
    assert context["updatable_software"] is None
    assert context["vulnerability"] == {"has_vulnerable_software": True,
                                        "has_updatable_vulnerable_software": None}


@pytest.mark.asyncio
async def test_asset_wan_details_are_available_to_device_rules(inventory_db):
    for column in ("wan_ipv4", "wan_ipv6", "wan_country", "wan_region_code", "wan_city"):
        inventory_db.connection.execute(f"ALTER TABLE assets ADD COLUMN {column} TEXT")
    inventory_db.connection.execute(
        "UPDATE assets SET wan_ipv4='203.0.113.10', wan_ipv6='2001:db8:1::5', wan_country='AU', "
        "wan_region_code='QLD', wan_city='Brisbane' WHERE id=10")
    expected = {"wan_ipv4": "203.0.113.10", "wan_ipv6": "2001:db8:1::5", "wan_country": "AU",
                "wan_region_code": "QLD", "wan_city": "Brisbane"}
    agent_asset = (await targeting.contexts_for_agents([_agent()]))[1]["asset"]
    tray_asset = (await targeting.context_for_asset(1, 10))["asset"]
    for asset in (agent_asset, tray_asset):
        assert {key: asset[key] for key in expected} == expected
