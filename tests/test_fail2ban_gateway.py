"""Fail2ban blocks on a UniFi gateway: planning, the API client, syncing, releases and the page."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

import httpx
import pytest
from starlette.requests import Request

from app.core.database import Database
from app.features.fail2ban import gateway, gateway_plan, handlers, release, service, unifi_firewall
from app.repositories import fail2ban_gateway as repo
from app.repositories import wan_ip_history

ROOT = Path(__file__).resolve().parents[1]
KEY = "secret-key-123"
V4, V6 = "MyPortal blocked IPv4", "MyPortal blocked IPv6"


def nets(*values):
    return [gateway_plan.parse_network(value) for value in values]


def ban(ip, jail="myportal-auth", at="2026-12-31T10:00:00+00:00", permanent=False):
    return {"ip": ip, "jail": jail, "banned_at": at, "permanent": permanent}


# --------------------------------------------------------------------------- #
# Planning
# --------------------------------------------------------------------------- #


def test_plan_splits_families_and_removes_duplicates():
    plan = gateway_plan.build_plan([
        ban("45.9.1.1"), ban("45.9.1.1", "sshd"), ban("::ffff:45.9.1.2"), ban("2A00:1450:0::5"), ban("45.9.2.0/24"),
        ban("45.9.2.7"),
    ])
    assert sorted(plan.ipv4) == ["45.9.1.1", "45.9.1.2", "45.9.2.0/24"]
    assert plan.ipv6 == ["2a00:1450::5"]
    assert plan.skipped == {}


@pytest.mark.parametrize("ip, reason", [
    ("10.0.0.5", gateway_plan.REASON_PRIVATE), ("127.0.0.1", gateway_plan.REASON_PRIVATE),
    ("100.64.1.1", gateway_plan.REASON_PRIVATE), ("fe80::1", gateway_plan.REASON_PRIVATE),
    ("192.0.2.1", gateway_plan.REASON_PRIVATE), ("172.0.0.0/8", gateway_plan.REASON_PRIVATE),
    ("0.0.0.0/0", gateway_plan.REASON_WIDE), ("45.0.0.0/7", gateway_plan.REASON_WIDE), ("::/0", gateway_plan.REASON_WIDE),
    ("45.9.1.0/24", gateway_plan.REASON_NEVER), ("45.9.1.9", gateway_plan.REASON_NEVER),
    ("81.2.69.1", gateway_plan.REASON_TRUSTED), ("nonsense", gateway_plan.REASON_INVALID),
])
def test_plan_refuses_addresses_that_must_not_be_blocked(ip, reason):
    plan = gateway_plan.build_plan([ban(ip)], never_block=nets("45.9.1.9"), trusted=nets("81.2.69.0/24"))
    assert (plan.ipv4, plan.ipv6) == ([], [])
    assert plan.skipped == {ip: reason}


def test_plan_keeps_permanent_then_newest_blocks_when_full():
    plan = gateway_plan.build_plan(
        [ban("45.9.1.1", at="2026-12-30T00:00:00+00:00"), ban("45.9.1.2", at="2026-12-31T00:00:00+00:00"),
         ban("45.9.1.3", at="2026-01-01T00:00:00+00:00", permanent=True)],
        kept=["45.9.1.4"], max_entries=2,
    )
    assert plan.ipv4 == ["45.9.1.3", "45.9.1.2"]
    assert plan.skipped == {"45.9.1.1": gateway_plan.REASON_LIMIT, "45.9.1.4": gateway_plan.REASON_LIMIT}


def test_keep_setting():
    assert not gateway_plan.parse_keep("").active
    assert not gateway_plan.parse_keep("off").active
    every = gateway_plan.parse_keep("all")
    assert every.keeps("sshd") and not every.keeps("myportal-manual")
    some = gateway_plan.parse_keep("myportal-honeypot, myportal-manual")
    assert some.keeps("myportal-honeypot") and some.keeps("myportal-manual") and not some.keeps("myportal-auth")


# --------------------------------------------------------------------------- #
# A pretend gateway
# --------------------------------------------------------------------------- #


class FakeGateway:
    def __init__(self):
        self.lists = {
            "l4": {"id": "l4", "name": V4, "type": "IPV4_ADDRESSES", "items": [{"type": "IP_ADDRESS", "value": "192.0.2.1"}]},
            "l6": {"id": "l6", "name": V6, "type": "IPV6_ADDRESSES", "items": [{"type": "IP_ADDRESS", "value": "2001:db8::1"}]},
            "other": {"id": "other", "name": "Ports", "type": "PORTS", "items": [{"type": "PORT_NUMBER", "value": 1}]},
        }
        self.sites = [{"id": "s1", "internalReference": "default", "name": "Default"}]
        self.writes, self.requests, self.failure = [], [], None

    def __call__(self, request):
        self.requests.append(request)
        if isinstance(self.failure, Exception):
            raise self.failure
        if self.failure is not None:
            return self.failure
        path = request.url.path.removeprefix("/proxy/network/integration/v1")
        if path == "/sites":
            return self.page(self.sites, request)
        base = "/sites/s1/traffic-matching-lists"
        if path == base:
            return self.page(list(self.lists.values()), request)
        row = self.lists[path.removeprefix(base + "/")]
        if request.method == "PUT":
            body = json.loads(request.content)
            assert body["items"], "UniFi refuses an empty list"
            assert set(body) == {"type", "name", "items"}
            self.writes.append(body)
            row["items"] = body["items"]
        return httpx.Response(200, json=row)

    def page(self, rows, request):
        offset = int(request.url.params["offset"])
        data = rows[offset:offset + 2]  # smaller than asked for, as a server may do
        return httpx.Response(200, json={"offset": offset, "limit": 2, "count": len(data), "totalCount": len(rows),
                                         "data": data})

    def entries(self, key="l4"):
        return sorted(item["value"] for item in self.lists[key]["items"])


def config(**changes):
    values = dict(url="https://192.168.1.1", api_key=KEY, site="", verify_ssl=False, ipv4_list=V4, ipv6_list=V6,
                  max_entries=100)
    return unifi_firewall.GatewayConfig(**{**values, **changes})


@pytest.mark.asyncio
async def test_client_finds_and_replaces_a_list():
    fake = FakeGateway()
    async with unifi_firewall.UnifiFirewallClient(config(), transport=httpx.MockTransport(fake)) as client:
        site = await client.find_site()
        row = await client.find_list(site["id"], 6)  # on the second page
        assert row["id"] == "l6"
        await client.replace_list(site["id"], row, 6, ["2a00:1450::5", "2a00:1451::/32"])
    assert fake.writes == [{"type": "IPV6_ADDRESSES", "name": V6, "items": [
        {"type": "IP_ADDRESS", "value": "2a00:1450::5"}, {"type": "SUBNET", "value": "2a00:1451::/32"}]}]
    assert all(request.headers["X-API-Key"] == KEY for request in fake.requests)


@pytest.mark.parametrize("failure, text", [
    (httpx.Response(401, json={"message": "no"}), "refused the API key"),
    (httpx.Response(403), "refused the API key"),
    (httpx.Response(404), "UniFi Network 10 or newer"),
    (httpx.Response(429), "too many"),
    (httpx.Response(400, json={"message": "items too long"}), "400: items too long"),
    (httpx.Response(200, text="<html>"), "doesn't understand"),
    (httpx.Response(302, headers={"location": "https://evil.test"}), "error 302"),
    (httpx.ConnectError("boom"), "couldn't connect"),
    (httpx.ReadTimeout("slow"), "didn't answer in time"),
])
@pytest.mark.asyncio
async def test_client_errors_are_plain_and_never_hold_the_key(failure, text):
    fake = FakeGateway()
    fake.failure = failure
    async with unifi_firewall.UnifiFirewallClient(config(), transport=httpx.MockTransport(fake)) as client:
        with pytest.raises(unifi_firewall.GatewayError) as error:
            await client.find_site()
    assert text in str(error.value)
    assert KEY not in str(error.value) and KEY not in repr(config())
    assert len(fake.requests) == 1


@pytest.mark.asyncio
async def test_client_needs_a_site_name_when_there_are_several():
    fake = FakeGateway()
    fake.sites.append({"id": "s2", "internalReference": "abc", "name": "Branch"})
    transport = httpx.MockTransport(fake)
    with pytest.raises(unifi_firewall.GatewayError, match="several sites"):
        await unifi_firewall.UnifiFirewallClient(config(), transport=transport).find_site()
    with pytest.raises(unifi_firewall.GatewayError, match="no site called"):
        await unifi_firewall.UnifiFirewallClient(config(site="Nope"), transport=transport).find_site()
    assert (await unifi_firewall.UnifiFirewallClient(config(site="branch"), transport=transport).find_site())["id"] == "s2"


@pytest.mark.parametrize("value", ["http://192.168.1.1", "https://user:pw@gw", "https://", "https://gw:port", "ftp://gw"])
def test_url_must_be_https(value):
    with pytest.raises(unifi_firewall.GatewayError, match="https address"):
        unifi_firewall.normalise_url(value)


def test_url_is_reduced_to_the_host():
    assert unifi_firewall.normalise_url("192.168.1.1") == "https://192.168.1.1"
    assert unifi_firewall.normalise_url("https://gw.lan:8443/network/") == "https://gw.lan:8443"
    assert unifi_firewall.normalise_url("https://[fd00::1]") == "https://[fd00::1]"


# --------------------------------------------------------------------------- #
# Syncing, against a real SQLite database
# --------------------------------------------------------------------------- #


class World:
    """A server with Fail2ban, a gateway and a database."""

    def __init__(self, db, status, settings):
        self.db, self.status, self.settings = db, status, settings
        self.gateway, self.clients = FakeGateway(), set()
        self.jails = {}
        self.broken, self.fail2ban, self.age = set(), {"available": True, "running": True}, timedelta()

    def snapshot(self):
        now = datetime.now(timezone.utc)
        self.status.write_text(json.dumps({
            "version": 1, "generated_at": (now - self.age).isoformat(), "fail2ban": self.fail2ban,
            "jails": [
                {"name": name, "running": name not in self.broken, "settings": {},
                 "bans": [] if name in self.broken else [
                     {"ip": ip, "banned_at": now.isoformat(), "ban_seconds": -1 if name == "myportal-manual" else 3600}
                     for ip in ips]}
                for name, ips in self.jails.items()
            ],
        }))

    async def sync(self):
        self.snapshot()
        return await gateway.sync()

    async def turn_on(self, **jails):
        self.jails = {name.replace("_", "-"): ips for name, ips in jails.items()}
        await repo.set_enabled(True, user_id=1, now=gateway.utcnow())
        return await self.sync()


@pytest.fixture
def world(tmp_path, monkeypatch):
    db = Database()
    monkeypatch.setattr(db, "_use_sqlite", True)
    monkeypatch.setattr(db, "_get_sqlite_path", lambda: tmp_path / "test.db")
    monkeypatch.setattr(repo, "db", db)
    settings = SimpleNamespace(
        fail2ban_status_path=tmp_path / "status.json", fail2ban_release_known=True, trusted_ips="", trusted_proxies="",
        unifi_firewall_url="https://192.168.1.1", unifi_firewall_api_key=KEY, unifi_firewall_site="",
        unifi_firewall_verify_ssl=False, unifi_firewall_ipv4_list=V4, unifi_firewall_ipv6_list=V6,
        unifi_firewall_max_entries=100, unifi_firewall_keep_blocked="off",
    )
    state = World(db, settings.fail2ban_status_path, settings)
    monkeypatch.setattr(gateway, "_settings", lambda: settings)
    monkeypatch.setattr(gateway, "_client", lambda cfg: unifi_firewall.UnifiFirewallClient(
        cfg, transport=httpx.MockTransport(state.gateway)))

    async def reported(since):
        assert timedelta(days=6) < gateway.utcnow() - since < timedelta(days=8)
        return state.clients

    monkeypatch.setattr(wan_ip_history, "recently_reported_addresses", reported)
    return state


def run(world, work):
    async def everything():
        await world.db.connect()
        try:
            sql = (ROOT / "migrations/700_fail2ban_gateway.sql").read_text()
            for _ in range(2):  # The migration can be run again.
                for statement in world.db._split_sql_statements(sql):
                    await world.db.execute(world.db._adapt_sql_for_sqlite(statement), ())
            return await work()
        finally:
            await world.db.disconnect()

    return asyncio.run(everything())


def test_migration_has_the_required_header():
    assert (ROOT / "migrations/700_fail2ban_gateway.sql").read_text().startswith("-- phase: expand")


def test_off_by_default_and_never_contacts_the_gateway(world):
    async def work():
        world.jails = {"myportal-auth": ["45.9.1.1"]}
        assert await world.sync() is None
        assert world.gateway.requests == []
    run(world, work)


def test_every_jail_reaches_the_gateway_and_unbans_follow(world):
    async def work():
        outcome = await world.turn_on(myportal_auth=["45.9.1.1", "10.0.0.5"], myportal_manual=["45.9.1.2"],
                                      sshd=["45.9.1.3", "2a00:1450::5"])
        assert outcome.ok and outcome.message == "4 addresses blocked on the gateway."
        assert world.gateway.entries() == ["45.9.1.1", "45.9.1.2", "45.9.1.3"]
        assert world.gateway.entries("l6") == ["2a00:1450::5"]
        world.jails = {"myportal-auth": [], "myportal-manual": [], "sshd": []}
        assert (await world.sync()).ok
        assert world.gateway.entries() == ["192.0.2.1"] and world.gateway.entries("l6") == ["2001:db8::1"]
        state = await repo.get_state()
        assert (state["ipv4_count"], state["ipv6_count"], state["last_error"]) == (0, 0, None)
        assert await repo.get_entries() == []
    run(world, work)


def test_nothing_is_written_when_nothing_changed(world):
    async def work():
        await world.turn_on(myportal_auth=["45.9.1.1", "2a00:1450::5"])
        writes = len(world.gateway.writes)
        # UniFi may store an IPv6 address in another spelling.
        world.gateway.lists["l6"]["items"] = [{"type": "IP_ADDRESS", "value": "2A00:1450:0:0:0:0:0:5"}]
        assert (await world.sync()).ok
        assert len(world.gateway.writes) == writes
        world.gateway.lists["l4"]["items"] = []  # someone emptied it by hand
        await world.sync()
        assert world.gateway.entries() == ["45.9.1.1"]
    run(world, work)


@pytest.mark.parametrize("break_it", ["stale", "stopped", "missing", "no_jails", "not_installed"])
def test_an_unreliable_ban_list_changes_nothing(world, break_it):
    async def work():
        await world.turn_on(myportal_auth=["45.9.1.1"])
        before = len(world.gateway.requests)
        world.jails = {"myportal-auth": []}
        if break_it == "stale":
            world.age = timedelta(minutes=10)
        elif break_it == "stopped":
            world.fail2ban = {"available": True, "running": False}
        elif break_it == "not_installed":
            world.fail2ban = {"available": False, "running": False}
        elif break_it == "no_jails":
            world.jails = {}
        world.snapshot()
        if break_it == "missing":
            world.status.unlink()
        outcome = await gateway.sync()
        assert not outcome.ok and "keeps its last list" in outcome.message
        assert len(world.gateway.requests) == before
        assert world.gateway.entries() == ["45.9.1.1"]
    run(world, work)


def test_a_jail_that_cannot_be_read_does_not_unblock_anyone(world):
    async def work():
        await world.turn_on(myportal_auth=["45.9.1.1"], sshd=["45.9.1.2", "45.9.1.3"])
        world.broken = {"sshd"}
        world.jails = {"myportal-auth": ["45.9.1.4"], "sshd": []}
        await repo.create_rule(action=repo.RULE_NEVER_BLOCK, network="45.9.1.3", note=None, user_id=1, now=gateway.utcnow())
        outcome = await world.sync()
        assert outcome.ok and "couldn't report sshd" in outcome.message
        assert world.gateway.entries() == ["45.9.1.1", "45.9.1.2", "45.9.1.4"]
        world.broken = set()
        await world.sync()
        assert world.gateway.entries() == ["45.9.1.4"]
    run(world, work)


def test_trusted_and_never_block_addresses_are_not_sent(world):
    async def work():
        world.settings.trusted_ips = "81.2.69.0/24, bad-entry"
        world.settings.trusted_proxies = "0.0.0.0/0"  # trusting every proxy must not stop all blocking
        await repo.create_rule(action=repo.RULE_NEVER_BLOCK, network="45.9.2.0/24", note="Us", user_id=1,
                               now=gateway.utcnow())
        await world.turn_on(myportal_auth=["81.2.69.4", "45.9.2.8", "45.9.0.0/16", "45.10.1.1"])
        assert world.gateway.entries() == ["45.10.1.1"]
    run(world, work)


def test_missing_lists_and_settings_are_explained(world):
    async def work():
        del world.gateway.lists["l6"]
        outcome = await world.turn_on(myportal_auth=["45.9.1.1", "2a00:1450::5"])
        assert outcome.ok and "1 IPv6 address can't be blocked" in outcome.message
        del world.gateway.lists["l4"]
        assert f'Create an IPv4 list called "{V4}"' in (await world.sync()).message
        world.settings.unifi_firewall_api_key = " "
        assert "Set UNIFI_FIREWALL_API_KEY" in (await world.sync()).message
        assert (await repo.get_state())["last_error"]
    run(world, work)


def test_turning_off_empties_the_lists_even_after_the_gateway_was_unreachable(world):
    async def work():
        await world.turn_on(myportal_auth=["45.9.1.1"])
        await repo.set_enabled(False, user_id=1, now=gateway.utcnow())
        world.gateway.failure = httpx.ConnectError("down")
        assert not (await world.sync()).ok
        assert (await repo.get_state())["clear_pending"]
        world.gateway.failure = None
        assert (await world.sync()).ok
        assert world.gateway.entries() == ["192.0.2.1"]
        assert not (await repo.get_state())["clear_pending"]
        assert await world.sync() is None
    run(world, work)


def test_turning_off_during_an_update_writes_nothing(world, monkeypatch):
    async def work():
        await world.turn_on(myportal_auth=["45.9.1.1"])
        world.jails = {"myportal-auth": ["45.9.1.2"]}
        real = unifi_firewall.UnifiFirewallClient.find_list

        async def find_list(client, site_id, version):
            await repo.set_enabled(False, user_id=1, now=gateway.utcnow())
            return await real(client, site_id, version)

        monkeypatch.setattr(unifi_firewall.UnifiFirewallClient, "find_list", find_list)
        assert await world.sync() is None
        assert world.gateway.entries() == ["45.9.1.1"]
        assert (await repo.get_state())["last_error"] is None
        assert (await world.sync()).ok
        assert world.gateway.entries() == ["192.0.2.1"]
    run(world, work)


# --------------------------------------------------------------------------- #
# Keeping addresses blocked, and where each one is blocked
# --------------------------------------------------------------------------- #


def test_chosen_jails_stay_blocked_and_others_are_released(world):
    async def work():
        world.settings.unifi_firewall_keep_blocked = "myportal-honeypot"
        await world.turn_on(myportal_honeypot=["45.9.1.1", "45.9.1.5"], myportal_auth=["45.9.1.2"])
        world.jails = {"myportal-honeypot": [], "myportal-auth": []}
        await world.sync()
        assert world.gateway.entries() == ["45.9.1.1", "45.9.1.5"]

        view = await gateway.view([])
        assert sorted((row["ip"], row["where"], row["removable"]) for row in view["locations"]) == [
            ("45.9.1.1", "Gateway only", True), ("45.9.1.5", "Gateway only", True)]
        assert view["locations"][0]["jails"] == ["Scanner traps"] and view["locations"][0]["released_at"]
        assert view["gateway_only"] == 2

        # A client's address, a rule and an admin each let one go.
        world.clients = {"45.9.1.1"}
        await world.sync()
        assert world.gateway.entries() == ["45.9.1.5"]
        await repo.delete_kept_network("45.9.1.5")
        await world.sync()
        assert world.gateway.entries() == ["192.0.2.1"]
    run(world, work)


def test_auto_unblock_rule_and_changed_setting_release_kept_addresses(world):
    async def work():
        world.settings.unifi_firewall_keep_blocked = "all"
        await world.turn_on(sshd=["45.9.1.1", "45.9.2.1"], myportal_manual=["45.9.3.1"])
        world.jails = {"sshd": [], "myportal-manual": []}
        await repo.create_rule(action=repo.RULE_AUTO_UNBLOCK, network="45.9.1.0/24", note=None, user_id=1,
                               now=gateway.utcnow())
        await world.sync()
        assert world.gateway.entries() == ["45.9.2.1"]  # removing a manual block is deliberate
        world.settings.unifi_firewall_keep_blocked = "off"
        await world.sync()
        assert world.gateway.entries() == ["192.0.2.1"]
        assert await repo.list_kept() == []
    run(world, work)


def test_a_known_client_stays_blocked_while_fail2ban_blocks_it(world):
    async def work():
        world.settings.unifi_firewall_keep_blocked = "all"
        world.clients = {"45.9.1.1"}
        await world.turn_on(sshd=["45.9.1.1"])
        await world.sync()
        assert world.gateway.entries() == ["45.9.1.1"]
    run(world, work)


def test_locations_compare_the_server_with_the_gateway():
    bans = [ban("45.9.1.1"), ban("45.9.1.1", "sshd"), ban("10.0.0.5"), ban("45.9.1.9"), ban("45.9.7.7")]
    rows = gateway.build_locations(bans, ["45.9.1.1", "45.9.5.5", "45.9.7.0/24"], [], {"10.0.0.5": "Private"})
    found = {row["ip"]: (row["where"], row["reason"]) for row in rows}
    assert found == {
        "45.9.5.5": ("Gateway only", "Comes off at the next gateway update"),
        "45.9.7.0/24": ("Gateway only", "Comes off at the next gateway update"),
        "45.9.1.1": ("Server and gateway", ""),
        "45.9.7.7": ("Server and gateway", ""),
        "10.0.0.5": ("Server only", "Private"),
        "45.9.1.9": ("Server only", "Waiting for the next gateway update"),
    }
    assert rows[0]["where"] == "Gateway only"
    assert [row["jails"] for row in rows if row["ip"] == "45.9.1.1"] == [["myportal-auth", "sshd"]]


# --------------------------------------------------------------------------- #
# Hourly release of known clients
# --------------------------------------------------------------------------- #


def test_release_asks_for_client_addresses_but_not_manual_blocks(world, tmp_path, monkeypatch):
    path = tmp_path / "state" / "fail2ban_release.json"
    monkeypatch.setattr(release, "REQUEST_PATH", path)

    async def work():
        world.clients = {"45.9.1.1", "45.9.1.2", "45.9.1.9"}
        world.jails = {"myportal-auth": ["45.9.1.1", "45.9.1.3"], "myportal-manual": ["45.9.1.2"]}
        world.snapshot()
        assert await release.request_release() == ["45.9.1.1"]
        request = json.loads(path.read_text())
        assert request["addresses"] == ["45.9.1.1"] and len(request["id"]) == 32

        path.unlink()
        world.settings.fail2ban_release_known = False
        assert await release.request_release() == []
        world.settings.fail2ban_release_known = True
        world.age = timedelta(minutes=10)
        world.snapshot()
        assert await release.request_release() == []
        assert not path.exists()
    run(world, work)


def test_the_root_job_accepts_the_request_myportal_writes(tmp_path):
    import importlib.util

    spec = importlib.util.spec_from_file_location("f2b_snapshot", ROOT / "scripts/fail2ban_snapshot.py")
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    now = datetime.now(timezone.utc)
    release.write_request(["45.9.1.1"], tmp_path / "r.json", now)
    request = script.read_release_request(str(tmp_path / "r.json"), now)
    assert [str(address) for address in request["addresses"]] == ["45.9.1.1"]
    unit = (ROOT / "deploy/systemd/myportal-fail2ban-snapshot.service").read_text()
    assert f"--release-file /opt/myportal/shared/state/{release.REQUEST_PATH.name}" in unit
    assert release.REQUEST_PATH == ROOT / "var/state/fail2ban_release.json"


@pytest.mark.asyncio
async def test_recently_reported_addresses_keeps_public_ones(monkeypatch):
    calls = []

    async def fetch_all(sql, params=None):
        calls.append((sql, params))
        return [{"wan_ipv4": "45.9.1.1", "wan_ipv6": "2A00:1450:0::5"}, {"wan_ipv4": "10.0.0.1", "wan_ipv6": None}]

    monkeypatch.setattr(wan_ip_history.db, "fetch_all", fetch_all)
    since = datetime(2026, 12, 25)
    assert await wan_ip_history.recently_reported_addresses(since) == {"45.9.1.1", "2a00:1450::5"}
    assert "archived_at IS NULL" in calls[0][0] and calls[0][1] == (since,)


def test_release_health():
    assert release.health_check(False, None)["status"] == "off"
    done = release.health_check(True, {"released": [{"ip": "45.9.1.1", "jail": "sshd"}], "failed": 0})
    assert done["status"] == "info" and "Last unblocked: 45.9.1.1." in done["detail"]
    assert release.health_check(True, {"released": [], "failed": 2})["status"] == "warning"
    assert release.health_check(True, "junk")["status"] == "info"


# --------------------------------------------------------------------------- #
# The page and its actions
# --------------------------------------------------------------------------- #


def post(**fields):
    body = urlencode(fields).encode()

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    return Request({
        "type": "http", "method": "POST", "scheme": "https", "path": "/admin/fail2ban/gateway", "root_path": "",
        "query_string": b"", "headers": [(b"content-type", b"application/x-www-form-urlencoded")],
        "server": ("portal.test", 443),
    }, receive)


@pytest.fixture
def admin(world, monkeypatch):
    import app.main as main

    world.audit, world.flashes = [], []

    async def require(request):
        return {"id": 1, "is_super_admin": True}, None

    async def record(**fields):
        world.audit.append((fields["action"], fields["metadata"]))

    def flash(url, message, variant):
        world.flashes.append((url, message, variant))
        return SimpleNamespace(url=url)

    monkeypatch.setattr(main, "_require_super_admin_page", require)
    monkeypatch.setattr(handlers.audit_service, "record", record)
    monkeypatch.setattr(handlers, "flash_redirect", flash)
    return world


def test_switching_on_needs_a_working_connection(admin):
    async def work():
        admin.jails = {"sshd": ["45.9.1.1"]}
        admin.snapshot()
        del admin.gateway.lists["l6"]
        await handlers.gateway_switch(post(enabled="on"))
        assert admin.flashes[-1][2] == "error" and V6 in admin.flashes[-1][1]
        assert not (await repo.get_state())["enabled"] and not admin.gateway.writes

        admin.gateway.lists = FakeGateway().lists
        await handlers.gateway_switch(post(enabled="on"))
        assert admin.flashes[-1][1:] == ("Turned on. 1 address blocked on the gateway.", "success")
        assert admin.gateway.entries() == ["45.9.1.1"]
        await handlers.gateway_switch(post(enabled="off"))
        assert admin.gateway.entries() == ["192.0.2.1"]
        assert [action for action, _ in admin.audit] == ["fail2ban_gateway.enable", "fail2ban_gateway.disable"]
    run(admin, work)


def test_testing_the_connection_changes_nothing(admin):
    async def work():
        await handlers.gateway_test(post())
        assert admin.flashes[-1][2] == "success"
        assert {request.method for request in admin.gateway.requests} == {"GET"}
    run(admin, work)


def test_rules_are_validated_applied_and_removed(admin):
    async def work():
        await admin.turn_on(sshd=["45.9.1.1"])
        for fields, text in (
            ({"action": "nope", "network": "45.9.1.1"}, "Choose what"),
            ({"action": "never_block", "network": "office"}, "valid address"),
            ({"action": "never_block", "network": "0.0.0.0/0"}, "too wide"),
        ):
            await handlers.gateway_add_rule(post(**fields))
            assert text in admin.flashes[-1][1] and admin.flashes[-1][2] == "error"
        assert await repo.list_rules() == []
        await handlers.gateway_add_rule(post(action="never_block", network=" 45.9.1.7/24 ", note="Office"))
        assert admin.gateway.entries() == ["192.0.2.1"]  # takes effect at once
        await handlers.gateway_add_rule(post(action="never_block", network="45.9.1.0/24"))
        assert "already" in admin.flashes[-1][1]
        rule = (await repo.list_rules())[0]
        assert (rule["network"], rule["note"]) == ("45.9.1.0/24", "Office")
        await handlers.gateway_delete_rule(rule["id"], post())
        assert admin.gateway.entries() == ["45.9.1.1"]
        await handlers.gateway_delete_rule(rule["id"], post())
        assert admin.flashes[-1][2] == "warning"
    run(admin, work)


def test_unblocking_a_kept_address(admin):
    async def work():
        admin.settings.unifi_firewall_keep_blocked = "all"
        await admin.turn_on(sshd=["45.9.1.1", "45.9.1.2"])
        admin.jails = {"sshd": []}
        await admin.sync()
        await handlers.gateway_unblock(post(network="45.9.1.1"))
        assert admin.gateway.entries() == ["45.9.1.2"]
        assert admin.audit[-1] == ("fail2ban_gateway.unblock", {"network": "45.9.1.1"})
        await handlers.gateway_add_rule(post(action="auto_unblock", network="45.9.1.2", **{"from": "locations"}))
        assert admin.gateway.entries() == ["192.0.2.1"]
        assert admin.flashes[-1][0].endswith("#f2b-locations-section")
    run(admin, work)


@pytest.mark.parametrize("handler", [
    handlers.gateway_switch, handlers.gateway_test, handlers.gateway_sync, handlers.gateway_add_rule,
    handlers.gateway_unblock, lambda request: handlers.gateway_delete_rule(1, request),
])
@pytest.mark.asyncio
async def test_actions_need_a_super_admin(monkeypatch, handler):
    import app.main as main

    async def refuse(request):
        return None, "redirect"

    monkeypatch.setattr(main, "_require_super_admin_page", refuse)
    assert await handler(post(enabled="on")) == "redirect"


def test_page_shows_block_locations_rules_and_customers(admin, monkeypatch, tmp_path):
    import app.main as main
    from app.core import config as app_config

    async def base_context(request, user, *, extra=None):
        context = await main._build_public_context(request, extra=extra)
        context.update(current_user=user, user=user, is_super_admin=True, has_admin_access=True,
                       menu_access={}, current_path=request.url.path)
        return context

    async def classify(addresses):
        return {address: {"status": "current" if address == "45.9.1.2" else "unknown",
                          "assets": ["PC-9 (Acme)"] if address == "45.9.1.2" else []} for address in addresses}

    async def work():
        admin.settings.fail2ban_log_path = tmp_path / "none.log"
        admin.settings.unifi_firewall_keep_blocked = "all"
        await admin.turn_on(sshd=["45.9.1.1", "45.9.1.2", "10.0.0.5"])
        await repo.create_rule(action="never_block", network="81.2.69.1", note="<b>Us</b>", user_id=1, now=gateway.utcnow())
        admin.jails = {"sshd": ["45.9.1.2", "10.0.0.5"]}
        await admin.sync()
        request = Request({"type": "http", "method": "GET", "scheme": "https", "path": "/admin/fail2ban",
                           "root_path": "", "query_string": b"", "headers": [], "server": ("portal.test", 443),
                           "app": main.app, "router": main.app.router})
        return (await handlers.admin_fail2ban_page(request)).body.decode()

    monkeypatch.setattr(main, "_build_base_context", base_context)
    monkeypatch.setattr(app_config, "get_settings", lambda: admin.settings)
    monkeypatch.setattr(handlers.wan_ip_history, "classify_addresses", classify)
    body = run(admin, work)
    assert 'href="#f2b-locations-section"' in body and "Block locations" in body
    for text in ("Server and gateway", "Server only", "Gateway only", "Private or reserved address",
                 "Kept after Fail2ban released it", "PC-9 (Acme)", "Unblock on gateway", "Always auto-unblock",
                 "The UniFi gateway is up to date", "1 blocked address belongs to a customer"):
        assert text in body, text
    assert "&lt;b&gt;Us&lt;/b&gt;" in body
    assert KEY not in body


def test_other_jails_may_read_other_files():
    """The sshd jail reads its own log; that isn't a MyPortal setup problem."""
    now = datetime.now(timezone.utc)
    log = service.LogRead(configured=True, path="/var/log/myportal/auth.log", exists=True)
    snapshot = service.SnapshotRead(True, "x", "ok", {"fail2ban": {"available": True, "running": True}, "jails": [
        {"name": "sshd", "running": True, "files": ["/var/log/auth.log"], "settings": {}}]}, None, now, 1)
    titles = [check["title"] for check in service.build_health(log, snapshot, service.build_jails(snapshot), now)]
    assert not [title for title in titles if "different file" in title]
