"""Blocking addresses, ranges and ISPs from the Fail2ban page."""

from __future__ import annotations

import importlib.util
import json
from datetime import timedelta
from types import SimpleNamespace

import pytest

from app.features.fail2ban import blocks, gateway, handlers, whois
from app.repositories import fail2ban_blocks as repo
from app.repositories import fail2ban_whois as whois_repo
from app.repositories import wan_ip_history
from tests.test_fail2ban_gateway import ROOT, post, run, world  # noqa: F401 - fixture

_spec = importlib.util.spec_from_file_location("f2b_snapshot_blocks", ROOT / "scripts/fail2ban_snapshot.py")
snapshot_script = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(snapshot_script)

GOOGLE = ("66.249.64.0", "66.249.95.255", "Google LLC")


async def save_whois(ip, first, last, isp, *, status="found", country="United States"):
    import ipaddress

    await whois_repo.save_result(
        ip=ip, ip_version=ipaddress.ip_address(ip).version, status=status,
        range_start=whois.range_key(int(ipaddress.ip_address(first))) if first else None,
        range_end=whois.range_key(int(ipaddress.ip_address(last))) if last else None,
        registry="ARIN", server="whois.arin.net", summary={"isp": isp, "country": "US", "country_name": country},
        raw_text="", source_ip=ip, error=None, now=gateway.utcnow(),
    )


@pytest.fixture
def portal(world, tmp_path, monkeypatch):  # noqa: F811
    """The pretend server with a real root job on the other side of the request file."""
    import app.main as main

    world.path = tmp_path / "state" / "fail2ban_block.json"
    world.jails = {"myportal-manual": []}
    world.status_report, world.own_ip = {}, "81.2.69.50"
    world.audit, world.flashes, world.lookups = [], [], []
    monkeypatch.setattr(blocks, "REQUEST_PATH", world.path)
    monkeypatch.setattr(whois_repo, "db", world.db)
    monkeypatch.setattr(repo, "db", world.db)

    async def reported(since):
        return world.clients

    async def lookup(ip, **kwargs):
        world.lookups.append(ip)
        if ip == "45.1.1.1":
            raise whois.WhoisError("refused")

    async def require(request):
        return {"id": 1, "is_super_admin": True}, None

    async def record(**fields):
        world.audit.append((fields["action"], fields["metadata"]))

    def flash(url, message, variant):
        world.flashes.append((url.partition("#")[2], message, variant))

    monkeypatch.setattr(wan_ip_history, "recently_reported_addresses", reported)
    monkeypatch.setattr(whois, "lookup", lookup)
    monkeypatch.setattr(main, "_require_super_admin_page", require)
    monkeypatch.setattr(handlers.audit_service, "record", record)
    monkeypatch.setattr(handlers, "flash_redirect", flash)
    monkeypatch.setattr(handlers, "_own_ip", lambda request: world.own_ip)

    def server_minute():
        """One run of the root job, then what MyPortal will read."""
        def fail2ban(args):
            if args == ["version"]:
                return "1.0.2"
            if args == ["status"]:
                return "Status\n`- Jail list:\t" + ", ".join(world.jails) + "\n"
            if args[0] == "status":
                return "Status\n   `- Banned IP list:\t" + " ".join(world.jails[args[1]]) + "\n"
            if args[0] == "set" and args[2] == "banip":
                world.jails[args[1]].append(args[3])
                return "1"
            raise snapshot_script.Fail2banError("not supported")

        snapshot = snapshot_script.run_requests(fail2ban, str(world.status), prefix="", block_file=str(world.path))
        world.status.write_text(json.dumps(snapshot))

    async def minute():
        server_minute()
        await blocks.process()

    world.minute = minute
    return world


def go(portal, work):
    async def prepared():
        sql = (ROOT / "migrations/653_fail2ban_whois.sql").read_text()
        for statement in portal.db._split_sql_statements(sql):
            await portal.db.execute(portal.db._adapt_sql_for_sqlite(statement), ())
        portal.snapshot()
        return await work()

    return run(portal, prepared)


async def isp_row(name="Google LLC"):
    view = await blocks.view([], gateway.snapshot_bans(await blocks._read_snapshot()))
    return next((row for row in view["isps"] if row["name"].casefold() == name.casefold()), None)


# --------------------------------------------------------------------------- #
# One address or its range
# --------------------------------------------------------------------------- #


def test_block_one_address(portal):
    async def work():
        await handlers.block_address(post(ip="66.249.66.1", scope="address"))
        assert portal.flashes == [
            ("f2b-bans-section", "The server will block 66.249.66.1 within about a minute.", "success")]
        assert portal.lookups == []
        assert [row["network"] for row in json.loads(portal.path.read_text())["blocks"]] == ["66.249.66.1"]
        await portal.minute()
        assert portal.jails["myportal-manual"] == ["66.249.66.1"]
        assert await repo.list_pending(10) == [] and json.loads(portal.path.read_text())["blocks"] == []
        assert portal.audit == [
            ("fail2ban_block.request", {"ip": "66.249.66.1", "networks": ["66.249.66.1"]})]

        # Unblocked on the server: it stays that way until an admin asks again.
        portal.jails["myportal-manual"].clear()
        await portal.minute()
        await portal.minute()
        assert portal.jails["myportal-manual"] == []
        await handlers.block_address(post(ip="66.249.66.1", scope="address"))
        await portal.minute()
        assert portal.jails["myportal-manual"] == ["66.249.66.1"]
    go(portal, work)


def test_block_the_whole_whois_range(portal):
    async def work():
        await save_whois("66.249.66.1", *GOOGLE)
        portal.clients = {"66.249.70.1", "45.9.1.1"}
        options = (await blocks.block_options("66.249.66.1", own_ip=portal.own_ip)).as_dict()
        assert options == {"ip": "66.249.66.1", "refused": None, "isp": "Google LLC", "range": {
            "networks": ["66.249.64.0/19"], "addresses": 8192, "refused": None, "customers": 1}}
        assert portal.lookups == ["66.249.66.1"]
        # A range named by the browser is ignored.
        await handlers.block_address(post(ip="66.249.66.1", scope="range", network="0.0.0.0/0"))
        await portal.minute()
        assert portal.jails["myportal-manual"] == ["66.249.64.0/19"]
    go(portal, work)


def test_range_that_is_not_one_network_and_ranges_that_are_refused(portal):
    async def work():
        await save_whois("45.9.1.10", "45.9.1.8", "45.9.1.19", "Odd Net")
        await save_whois("45.9.2.1", "45.9.2.1", "45.9.2.1", "Single")
        await save_whois("41.0.0.1", "40.0.0.0", "43.255.255.255", "Registry")
        await save_whois("81.2.69.1", "81.2.69.0", "81.2.69.255", "My ISP")
        await save_whois("45.9.3.1", "45.9.4.0", "45.9.4.255", "Wrong range")
        odd = await blocks.block_options("45.9.1.10", own_ip=None)
        assert odd.as_dict()["range"]["networks"] == ["45.9.1.8/29", "45.9.1.16/30"]
        for ip in ("45.9.2.1", "45.9.3.1", "45.1.1.1", "45.9.9.9"):  # nothing wider, wrong, failed, not found
            options = await blocks.block_options(ip, own_ip=None)
            assert options.refused is None and options.as_dict()["range"] is None, ip
        assert (await blocks.block_options("41.0.0.1", own_ip=None)).range_refused == "Range too wide"
        assert (await blocks.block_options("81.2.69.1", own_ip=portal.own_ip)).range_refused == blocks.REASON_OWN
        for ip in ("41.0.0.1", "81.2.69.1", "45.9.9.9"):
            await handlers.block_address(post(ip=ip, scope="range"))
            assert portal.flashes[-1][2] == "error", ip
        assert await repo.list_pending(10) == []
    go(portal, work)


@pytest.mark.parametrize("ip, text", [
    ("192.168.1.5", "private or reserved"), ("81.2.69.50", "your own address"), ("45.9.1.1", "trusted"),
    ("45.9.2.2", "fail2ban_never_block"), ("nonsense", "valid IP address"), ("45.9.1.0/24", "valid IP address"),
])
def test_addresses_that_cannot_be_blocked(portal, ip, text):
    async def work():
        portal.settings.trusted_ips, portal.settings.fail2ban_never_block = "45.9.1.1", "45.9.2.0/24"
        await handlers.block_address(post(ip=ip, scope="address"))
        assert text.lower() in portal.flashes[-1][1].lower() and portal.flashes[-1][2] == "error"
        assert await repo.list_pending(10) == [] and not portal.path.exists() and not portal.audit
    go(portal, work)


def test_blocks_wait_while_the_manual_jail_is_missing(portal):
    async def work():
        portal.jails = {"sshd": []}
        await handlers.block_address(post(ip="66.249.66.1", scope="address"))
        await portal.minute()
        view = await blocks.view([], [])
        assert view["waiting"] == ["66.249.66.1"]
        portal.jails = {"myportal-manual": []}
        await portal.minute()
        assert portal.jails["myportal-manual"] == ["66.249.66.1"]
    go(portal, work)


# --------------------------------------------------------------------------- #
# ISPs
# --------------------------------------------------------------------------- #


def test_block_an_isp_now_and_as_new_ranges_appear(portal):
    async def work():
        await save_whois("66.249.66.1", *GOOGLE)
        await save_whois("66.249.66.2", *GOOGLE)
        await save_whois("2001:4860::1", "2001:4860::", "2001:4860:ffff:ffff:ffff:ffff:ffff:ffff", "GOOGLE  LLC")
        await save_whois("45.9.1.1", "45.9.1.0", "45.9.1.255", "Other")
        row = await isp_row()
        assert (row["addresses"], row["range_count"], row["active"]) == (3, 2, False)

        await handlers.block_isp(post(isp="google llc"))
        assert portal.flashes[-1][2] == "success" and portal.audit[-1][0] == "fail2ban_isp.block"
        await portal.minute()
        assert portal.jails["myportal-manual"] == ["66.249.64.0/19", "2001:4860::/32"]

        await save_whois("34.64.0.5", "34.64.0.0", "34.127.255.255", "Google LLC")
        await save_whois("66.249.64.9", "66.249.64.0", "66.249.64.255", "Google LLC")  # already covered
        await blocks.process()
        await portal.minute()
        assert (await isp_row())["counts"]["waiting"] == 1  # blocked, but not in the ban list MyPortal has
        await portal.minute()
        assert portal.jails["myportal-manual"][2:] == ["34.64.0.0/10"]
        row = await isp_row()
        assert row["active"] and row["counts"]["blocked"] == 4
        assert row["unblock_command"].startswith("sudo fail2ban-client set myportal-manual unbanip 34.64.0.0/10 ")

        # Stopping leaves what is blocked and adds nothing new.
        await handlers.stop_isp(row["id"], post())
        await save_whois("35.184.0.1", "35.184.0.0", "35.191.255.255", "Google LLC")
        await portal.minute()
        await portal.minute()
        assert len(portal.jails["myportal-manual"]) == 3
    go(portal, work)


def test_ranges_unblocked_on_the_server_return_only_when_asked(portal, monkeypatch):
    monkeypatch.setattr(blocks, "SETTLE_TIME", timedelta())

    async def work():
        await save_whois("66.249.66.1", *GOOGLE)
        await handlers.block_isp(post(isp="Google LLC"))
        await portal.minute()
        portal.jails["myportal-manual"].clear()
        await portal.minute()
        await portal.minute()
        assert portal.jails["myportal-manual"] == []
        assert (await isp_row())["ranges"] == [
            {"network": "66.249.64.0/19", "state": "unblocked", "note": "Unblocked on the server"}]
        await handlers.block_isp(post(isp="Google LLC"))
        await portal.minute()
        assert portal.jails["myportal-manual"] == ["66.249.64.0/19"]
    go(portal, work)


def test_isp_ranges_with_customers_or_trusted_addresses_are_left_out(portal):
    async def work():
        portal.clients = {"66.249.70.1"}
        portal.settings.trusted_proxies = "34.64.1.0/24"
        await save_whois("66.249.66.1", *GOOGLE)
        await save_whois("34.64.0.5", "34.64.0.0", "34.127.255.255", "Google LLC")
        await save_whois("35.184.0.1", "35.184.0.0", "35.191.255.255", "Google LLC")
        await handlers.block_isp(post(isp="Google LLC"))
        await portal.minute()
        assert portal.jails["myportal-manual"] == ["35.184.0.0/13"]
        row = await isp_row()
        assert row["customers"] == 1
        assert {item["network"]: item["note"] for item in row["ranges"] if item["state"] == "skipped"} == {
            "66.249.64.0/19": blocks.REASON_CLIENT, "34.64.0.0/10": "Trusted in MyPortal's settings"}
    go(portal, work)


def test_isp_block_is_refused_for_your_own_isp_and_unknown_names(portal):
    async def work():
        await save_whois("81.2.69.1", "81.2.69.0", "81.2.69.255", "My ISP")
        await handlers.block_isp(post(isp="My ISP"))
        assert "lock you out" in portal.flashes[-1][1]
        await handlers.block_isp(post(isp="Nobody"))
        assert portal.flashes[-1][2] == "error"
        assert await repo.list_isps() == [] and not portal.audit
    go(portal, work)


def test_nothing_new_is_blocked_while_customers_cannot_be_looked_up(portal, monkeypatch):
    async def work():
        await save_whois("66.249.66.1", *GOOGLE)

        async def broken(since):
            raise RuntimeError("database")

        monkeypatch.setattr(wan_ip_history, "recently_reported_addresses", broken)
        await blocks.request_isp_block("Google LLC", own_ip=None, user_id=1)
        assert await repo.list_pending(10) == []
    go(portal, work)


@pytest.mark.parametrize("row", [
    None, {"status": "not_found"}, {"ip_version": 4, "range_start": None, "range_end": None},
    {"ip_version": 4, "range_start": "f" * 32, "range_end": "f" * 32}, {"ip_version": 4, "range_start": "5", "range_end": "1"},
    {"ip_version": 4, "range_start": f"{1:032x}", "range_end": f"{2**32 - 2:032x}"},  # too many pieces
])
def test_unusable_whois_ranges(row):
    assert blocks.whois_networks(row) == []


def test_request_file_matches_the_systemd_unit():
    unit = (ROOT / "deploy/systemd/myportal-fail2ban-snapshot.service").read_text()
    assert f"--block-file /opt/myportal/shared/state/{blocks.REQUEST_PATH.name}" in unit
    assert blocks.REQUEST_PATH == ROOT / "var/state/fail2ban_block.json"


@pytest.mark.asyncio
async def test_page_view_survives_a_missing_database(monkeypatch):
    async def broken(limit):
        raise RuntimeError("no database")

    monkeypatch.setattr(whois_repo, "list_found", broken)
    assert (await blocks.view([], []))["available"] is False


@pytest.mark.asyncio
async def test_options_endpoint(monkeypatch):
    import app.main as main

    async def require(request):
        return {"id": 1}, None

    async def body(payload):
        return payload

    monkeypatch.setattr(main, "_require_super_admin_page", require)
    monkeypatch.setattr(handlers, "_own_ip", lambda request: None)
    for payload in ({"ip": "x"}, [], {}):
        response = await handlers.block_options(SimpleNamespace(json=lambda payload=payload: body(payload)))
        assert response.status_code == 400


def test_page_lists_isps_and_waiting_blocks(portal, tmp_path, monkeypatch):
    import app.main as main
    from app.core import config as app_config
    from starlette.requests import Request

    async def base_context(request, user, *, extra=None):
        context = await main._build_public_context(request, extra=extra)
        context.update(current_user=user, user=user, is_super_admin=True, has_admin_access=True,
                       menu_access={}, current_path=request.url.path)
        return context

    async def work():
        portal.settings.fail2ban_log_path = tmp_path / "none.log"
        await save_whois("66.249.66.1", *GOOGLE)
        await save_whois("34.64.0.5", "34.64.0.0", "34.127.255.255", "Google LLC")
        await save_whois("45.9.1.1", "45.9.1.0", "45.9.1.255", "Evil <b>Hosting</b>", country="Nowhere")
        portal.clients = {"34.64.0.9"}
        await handlers.block_isp(post(isp="Google LLC"))
        await portal.minute()
        await portal.minute()
        for number in range(3, 10):
            await handlers.block_address(post(ip=f"45.9.9.{number}", scope="address"))
        request = Request({"type": "http", "method": "GET", "scheme": "https", "path": "/admin/fail2ban",
                           "root_path": "", "query_string": b"", "headers": [], "server": ("portal.test", 443),
                           "app": main.app, "router": main.app.router})
        return (await handlers.admin_fail2ban_page(request)).body.decode()

    monkeypatch.setattr(main, "_build_base_context", base_context)
    monkeypatch.setattr(app_config, "get_settings", lambda: portal.settings)
    body = go(portal, work)
    for text in ("Auto Block ISP", "Google LLC", "Auto-blocking", "1 blocked", "1 not blocked", blocks.REASON_CLIENT.split("'")[0],
                 "7 blocks are waiting for the server", "45.9.9.3", "and 2 more", "Evil &lt;b&gt;Hosting&lt;/b&gt;", "Stop adding new ranges",
                 "sudo fail2ban-client set myportal-manual unbanip 66.249.64.0/19"):
        assert text in body, text
    assert "<b>Hosting" not in body
