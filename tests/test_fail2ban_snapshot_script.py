"""Tests for scripts/fail2ban_snapshot.py, the root job behind /admin/fail2ban."""

from __future__ import annotations

import importlib.util
import json
import os
import stat
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "fail2ban_snapshot.py"
_spec = importlib.util.spec_from_file_location("fail2ban_snapshot", SCRIPT)
snapshot_script = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(snapshot_script)

STATUS = """Status
|- Number of jail:\t3
`- Jail list:\tmyportal-auth, myportal-honeypot, sshd
"""

AUTH_STATUS = """Status for the jail: myportal-auth
|- Filter
|  |- Currently failed:\t4
|  |- Total failed:\t37
|  `- File list:\t/var/log/myportal/auth.log
`- Actions
   |- Currently banned:\t2
   |- Total banned:\t9
   `- Banned IP list:\t203.0.113.10 2001:db8::5
"""

AUTH_BANS = (
    "203.0.113.10 \t2026-11-24 10:04:00 + 3600 = 2026-11-24 11:04:00\n"
    "2001:db8::5 \t2026-11-24 10:30:00 + -1 = 9999-12-31 23:59:59\n"
)

HONEYPOT_STATUS = AUTH_STATUS.replace("myportal-auth", "myportal-honeypot")


def fake_runner(responses: dict[tuple[str, ...], str]):
    def run(args: list[str]) -> str:
        key = tuple(args)
        if key not in responses:
            raise snapshot_script.Fail2banError(f"unexpected {' '.join(args)}")
        return responses[key]

    return run


@pytest.fixture(autouse=True)
def utc_local_time(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    import time

    time.tzset()


def test_parse_jail_list_keeps_only_safe_names():
    assert snapshot_script.parse_jail_list(STATUS) == ["myportal-auth", "myportal-honeypot", "sshd"]
    assert snapshot_script.parse_jail_list("`- Jail list:\tgood, bad name;rm") == ["good"]


def test_parse_jail_status_counts_and_lists():
    parsed = snapshot_script.parse_jail_status(AUTH_STATUS)
    assert parsed == {
        "currently_failed": 4,
        "total_failed": 37,
        "currently_banned": 2,
        "total_banned": 9,
        "files": ["/var/log/myportal/auth.log"],
        "banned_ips": ["203.0.113.10", "2001:db8::5"],
    }


def test_parse_bans_with_time_converts_to_utc_and_handles_permanent_bans():
    bans = snapshot_script.parse_bans_with_time(AUTH_BANS)
    assert bans == [
        {
            "ip": "203.0.113.10",
            "banned_at": "2026-11-24T10:04:00+00:00",
            "ban_seconds": 3600,
            "unbans_at": "2026-11-24T11:04:00+00:00",
        },
        {
            "ip": "2001:db8::5",
            "banned_at": "2026-11-24T10:30:00+00:00",
            "ban_seconds": -1,
            "unbans_at": None,
        },
    ]


def _responses(overrides=None):
    responses = {
        ("version",): "1.0.2\n",
        ("status",): STATUS,
        ("status", "myportal-auth"): AUTH_STATUS,
        ("get", "myportal-auth", "banip", "--with-time"): AUTH_BANS,
        ("get", "myportal-auth", "bantime"): "3600\n",
        ("get", "myportal-auth", "findtime"): "300\n",
        ("get", "myportal-auth", "maxretry"): "5\n",
        ("get", "myportal-auth", "bantime.increment"): "False\n",
        ("get", "myportal-auth", "bantime.maxtime"): "-1\n",
        ("status", "myportal-honeypot"): HONEYPOT_STATUS,
    }
    responses.update(overrides or {})
    return responses


SSHD_STATUS = AUTH_STATUS.replace("myportal-auth", "sshd").replace("2001:db8::5", "198.51.100.4")


def test_build_snapshot_reports_every_jail():
    """Other jails' blocks have to reach the page and the UniFi gateway too."""
    snapshot = snapshot_script.build_snapshot(fake_runner(_responses({("status", "sshd"): SSHD_STATUS})))
    assert [jail["name"] for jail in snapshot["jails"]] == ["myportal-auth", "myportal-honeypot", "sshd"]
    assert [ban["ip"] for ban in snapshot["jails"][2]["bans"]] == ["203.0.113.10", "198.51.100.4"]


def test_build_snapshot_can_be_limited_to_myportal_jails():
    snapshot = snapshot_script.build_snapshot(fake_runner(_responses()), prefix="myportal")

    assert snapshot["fail2ban"] == {"available": True, "running": True, "error": None, "version": "1.0.2"}
    assert [jail["name"] for jail in snapshot["jails"]] == ["myportal-auth", "myportal-honeypot"]
    auth = snapshot["jails"][0]
    assert auth["settings"] == {
        "bantime": 3600, "findtime": 300, "maxretry": 5,
        "bantime_increment": False, "bantime_maxtime": -1,
    }
    assert [ban["ip"] for ban in auth["bans"]] == ["203.0.113.10", "2001:db8::5"]
    assert auth["bans_truncated"] is False


def test_build_snapshot_falls_back_to_status_ban_list_without_times():
    """Fail2ban 0.10 has no ``banip --with-time``; the honeypot jail here has none."""
    snapshot = snapshot_script.build_snapshot(fake_runner(_responses()))
    honeypot = snapshot["jails"][1]
    assert honeypot["bans"] == [
        {"ip": "203.0.113.10", "banned_at": None, "ban_seconds": None, "unbans_at": None},
        {"ip": "2001:db8::5", "banned_at": None, "ban_seconds": None, "unbans_at": None},
    ]
    assert honeypot["settings"]["bantime"] is None


def test_build_snapshot_records_a_stopped_server():
    def run(args):
        raise snapshot_script.Fail2banError("fail2ban-client status failed: Failed to access socket path")

    snapshot = snapshot_script.build_snapshot(run)
    assert snapshot["fail2ban"]["running"] is False
    assert "socket" in snapshot["fail2ban"]["error"]
    assert snapshot["jails"] == []


def test_collect_jail_caps_the_ban_list():
    many = "".join(
        f"198.51.100.{i % 250} \t2026-11-24 10:00:00 + 60 = 2026-11-24 10:01:00\n" for i in range(12)
    )
    responses = _responses({("get", "myportal-auth", "banip", "--with-time"): many})
    jail = snapshot_script.collect_jail(fake_runner(responses), "myportal-auth", max_bans=5)
    assert len(jail["bans"]) == 5
    assert jail["bans_truncated"] is True


def test_write_snapshot_is_group_readable_and_atomic(tmp_path):
    output = tmp_path / "state" / "status.json"
    gid = os.getegid()

    snapshot_script.write_snapshot({"version": 1, "jails": []}, str(output), gid)

    assert json.loads(output.read_text()) == {"version": 1, "jails": []}
    assert stat.S_IMODE(output.stat().st_mode) == 0o640
    assert stat.S_IMODE(output.parent.stat().st_mode) == 0o750
    assert [p.name for p in output.parent.iterdir()] == ["status.json"]


def test_write_snapshot_refuses_a_symlinked_directory(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "state"
    link.symlink_to(real)

    with pytest.raises(SystemExit, match="not a directory"):
        snapshot_script.write_snapshot({"version": 1}, str(link / "status.json"), os.getegid())
    assert list(real.iterdir()) == []


# --------------------------------------------------------------------------- #
# Releasing known client addresses
# --------------------------------------------------------------------------- #

REQUEST_AT = snapshot_script.datetime(2026, 11, 24, 12, 0, tzinfo=snapshot_script.timezone.utc)


def _request(tmp_path, **changes):
    payload = {"version": 1, "id": "a" * 32, "requested_at": REQUEST_AT.isoformat(), "addresses": ["203.0.113.10"]}
    path = tmp_path / "release.json"
    path.write_text(json.dumps({**payload, **changes}))
    return path


def test_release_request_keeps_only_addresses(tmp_path):
    path = _request(tmp_path, addresses=["203.0.113.10", "--all", "203.0.113.0/24", 7, None, "2001:DB8::5"])
    request = snapshot_script.read_release_request(str(path), REQUEST_AT)
    assert {str(address) for address in request["addresses"]} == {"203.0.113.10", "2001:db8::5"}


@pytest.mark.parametrize("changes", [
    {"requested_at": "2026-11-24T11:00:00+00:00"},  # an hour old
    {"requested_at": "2026-11-24T13:00:00+00:00"},  # in the future
    {"requested_at": "2026-11-24T12:00:00"},  # no time zone
    {"requested_at": None}, {"version": 2}, {"id": "../x"}, {"addresses": 5},
])
def test_release_request_ignores_old_and_malformed_requests(tmp_path, changes):
    assert snapshot_script.read_release_request(str(_request(tmp_path, **changes)), REQUEST_AT) is None


def test_release_request_refuses_links_fifos_and_large_files(tmp_path):
    link = tmp_path / "link.json"
    link.symlink_to(_request(tmp_path))
    fifo = tmp_path / "fifo.json"
    os.mkfifo(fifo)
    large = tmp_path / "large.json"
    large.write_text(" " * (snapshot_script.MAX_REQUEST_BYTES + 1))
    (tmp_path / "list.json").write_text("[]")
    for name in ("link.json", "fifo.json", "large.json", "list.json", "missing.json"):
        assert snapshot_script.read_release_request(str(tmp_path / name), REQUEST_AT) is None


def _release_run(tmp_path, monkeypatch, *, jail="myportal-auth"):
    """Run the job against a fake Fail2ban that holds one ban in ``jail``."""
    calls, banned = [], ["203.0.113.10"]

    def run(args):
        calls.append(tuple(args))
        if args == ["version"]:
            return "1.0.2"
        if args == ["status"]:
            return f"Status\n`- Jail list:\t{jail}\n"
        if args[0] == "status":
            return f"Status\n   `- Banned IP list:\t{' '.join(banned)}\n"
        if args[2] == "unbanip":
            banned.remove(args[3])
            return "1"
        raise snapshot_script.Fail2banError("not supported")

    class Clock(snapshot_script.datetime):
        @classmethod
        def now(cls, tz=None):
            return REQUEST_AT

    monkeypatch.setattr(snapshot_script, "datetime", Clock)
    output = tmp_path / "status.json"

    def once():
        snapshot = snapshot_script.run_requests(run, str(output), prefix="", release_file=str(_request(tmp_path)))
        output.write_text(json.dumps(snapshot))
        return snapshot

    return once, calls, banned


def test_release_unblocks_once_per_request(tmp_path, monkeypatch):
    once, calls, banned = _release_run(tmp_path, monkeypatch)
    snapshot = once()
    assert snapshot["release"]["released"] == [{"ip": "203.0.113.10", "jail": "myportal-auth"}]
    assert snapshot["jails"][0]["bans"] == []

    banned.append("203.0.113.10")  # blocked again before the next hourly request
    snapshot = once()
    assert [call for call in calls if "unbanip" in call] == [("set", "myportal-auth", "unbanip", "203.0.113.10")]
    assert [ban["ip"] for ban in snapshot["jails"][0]["bans"]] == ["203.0.113.10"]
    assert snapshot["release"]["id"] == "a" * 32


def test_release_never_touches_manual_blocks(tmp_path, monkeypatch):
    once, calls, _banned = _release_run(tmp_path, monkeypatch, jail="myportal-manual")
    assert once()["release"]["released"] == []
    assert not [call for call in calls if "unbanip" in call]


# --------------------------------------------------------------------------- #
# Blocks asked for on the page
# --------------------------------------------------------------------------- #


def _blocks(tmp_path, *networks, start=1, **changes):
    path = tmp_path / "block.json"
    path.write_text(json.dumps({
        "version": 1, "requested_at": snapshot_script.datetime.now(snapshot_script.timezone.utc).isoformat(),
        "blocks": [{"id": number, "network": network} for number, network in enumerate(networks, start)], **changes,
    }))
    return path


def _block_run(tmp_path, *, jails="myportal-manual", refuse=()):
    calls = []

    def run(args):
        if args == ["version"]:
            return "1.0.2"
        if args == ["status"]:
            return f"Status\n`- Jail list:\t{jails}\n"
        if args[0] == "status":
            return "Status\n   `- Banned IP list:\t\n"
        if args[0] == "set":
            calls.append(args)
            if args[3] in refuse:
                raise snapshot_script.Fail2banError("it said no")
            return "1"
        raise snapshot_script.Fail2banError("not supported")

    output = tmp_path / "status.json"

    def once(path):
        snapshot = snapshot_script.run_requests(run, str(output), prefix="", block_file=str(path))
        output.write_text(json.dumps(snapshot))
        return snapshot["blocks"]

    return once, calls


def test_blocks_go_into_the_manual_jail_once(tmp_path):
    once, calls = _block_run(tmp_path)
    path = _blocks(tmp_path, "203.0.114.9", "66.249.64.0/19", "2a00:1450:4000::/36")
    assert once(path) == {"results": [{"id": number, "error": None} for number in (1, 2, 3)]}
    assert calls == [["set", "myportal-manual", "banip", network]
                     for network in ("203.0.114.9", "66.249.64.0/19", "2a00:1450:4000::/36")]
    # The file is still there a minute later, and an admin may have unblocked one meanwhile.
    assert len(once(path)["results"]) == 3 and len(calls) == 3
    # MyPortal has read the results and dropped the requests, then asks again with a new id.
    assert once(_blocks(tmp_path)) == {"results": []}
    once(_blocks(tmp_path, "203.0.114.9", start=4))
    assert len(calls) == 4


@pytest.mark.parametrize("network", [
    "0.0.0.0/0", "64.0.0.0/7", "10.1.0.0/16", "127.0.0.1", "192.168.1.5", "172.0.0.0/8", "224.0.0.1", "::/0", "2a00::/15",
    "::1", "fe80::1", "::ffff:10.0.0.1", "66.249.64.1/19", "--all", "example.com", "",
])
def test_unsafe_blocks_are_refused_by_the_root_job(tmp_path, network):
    once, calls = _block_run(tmp_path)
    results = once(_blocks(tmp_path, network))["results"]
    assert results[0]["error"] and not calls


def test_malformed_block_requests_are_ignored(tmp_path):
    once, calls = _block_run(tmp_path)
    for blocks in (None, "x", [1, None, {"id": "1", "network": "203.0.114.9"}, {"id": True, "network": "203.0.114.9"},
                               {"id": 1}, {"id": 1, "network": 5}]):
        once(_blocks(tmp_path, blocks=blocks))
    once(_blocks(tmp_path, "203.0.114.9", requested_at="2026-01-01T00:00:00+00:00"))
    assert not calls


def test_blocks_wait_for_the_manual_jail_and_report_refusals(tmp_path):
    once, calls = _block_run(tmp_path, jails="sshd")
    assert once(_blocks(tmp_path, "203.0.114.9")) in (None, {"results": []})
    assert not calls
    once, calls = _block_run(tmp_path, refuse=("203.0.114.9",))
    assert once(_blocks(tmp_path, "203.0.114.9", "203.0.114.10"))["results"] == [
        {"id": 1, "error": "it said no"}, {"id": 2, "error": None}]
