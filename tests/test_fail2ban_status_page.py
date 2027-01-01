"""Tests for the read-only Fail2ban status page (/admin/fail2ban)."""

from __future__ import annotations

import gzip
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.responses import RedirectResponse
from starlette.requests import Request

from app.features.fail2ban import handlers
from app.features.fail2ban import service

NOW = datetime(2026, 11, 26, 12, 0, 0, tzinfo=timezone.utc)


def line(at: datetime, level: str, feature: str, message: str) -> str:
    stamp = at.strftime("%Y-%m-%dT%H:%M:%S.000+00:00")
    return f"{stamp} | {level} | - | - | {feature} | {message}\n"


def fail(at, ip, reason="invalid_credentials"):
    return line(
        at, "ERROR", "-",
        f"AUTH LOGIN FAIL | client_ip={ip} email_hash=abc123 ip={ip} reason={reason} route=/auth/login "
        "user_agent=curl/8 ip=10.9.9.9",
    )


def trap(at, ip, path="/.env"):
    return line(at, "WARNING", "honeypot", f"HONEYPOT TRAP ip={ip} rule=dotfile status=404 method=GET path={path}")


def probe(at, ip, path="/api/v1/users"):
    return line(at, "WARNING", "honeypot", f"HONEYPOT PROBE ip={ip} status=404 method=GET path={path}")


def success(at, ip):
    return line(at, "INFO", "-", f"AUTH LOGIN SUCCESS | auth_method=password email_hash=abc ip={ip} user_id=1")


def snapshot(generated_at=NOW - timedelta(seconds=30), *, jails=None, fail2ban=None, log_path="/var/log/myportal/auth.log"):
    def jail(name, bans=(), bantime=3600):
        return {
            "name": name, "running": True, "currently_failed": 1, "total_failed": 9,
            "currently_banned": len(bans), "total_banned": 4, "files": [log_path],
            "settings": {"bantime": bantime, "findtime": 300, "maxretry": 5,
                         "bantime_increment": False, "bantime_maxtime": None},
            "bans": list(bans), "bans_truncated": False,
        }

    return {
        "version": 1,
        "generated_at": generated_at.isoformat(),
        "fail2ban": fail2ban or {"available": True, "running": True, "error": None, "version": "1.0.2"},
        "jails": jails if jails is not None else [
            jail("myportal-auth", [{"ip": "203.0.113.10", "banned_at": "2026-11-26T11:00:00+00:00",
                                    "ban_seconds": 3600, "unbans_at": "2026-11-26T12:00:00+00:00"}]),
            jail("myportal-honeypot", [{"ip": "198.51.100.7", "banned_at": "2026-11-26T11:30:00+00:00",
                                        "ban_seconds": -1, "unbans_at": None}]),
            jail("myportal-probe"),
            jail("myportal-manual", bantime=-1),
        ],
    }


@pytest.fixture
def files(tmp_path):
    log = tmp_path / "auth.log"
    status = tmp_path / "status.json"
    return SimpleNamespace(log=log, status=status)


def write_status(files, data):
    files.status.write_text(json.dumps(data))


def checks(overview):
    return {check["title"]: check["status"] for check in overview["health"]}


def test_parse_log_line_takes_the_first_ip_field_only():
    event = service.parse_log_line(fail(NOW, "203.0.113.10"))
    assert event.kind == service.EVENT_LOGIN_FAIL
    assert event.ip == "203.0.113.10"
    assert event.detail == "invalid credentials"
    assert event.jail == "myportal-auth"

    spoofed = service.parse_log_line(probe(NOW, "198.51.100.1", path="/x_ip=1.2.3.4"))
    assert spoofed.ip == "198.51.100.1"
    assert service.parse_log_line("garbage line") is None
    assert service.parse_log_line(line(NOW, "INFO", "-", "Something else ip=1.2.3.4")) is None


def test_healthy_overview(files):
    files.log.write_text(
        fail(NOW - timedelta(minutes=5), "203.0.113.10")
        + trap(NOW - timedelta(minutes=4), "198.51.100.7")
        + probe(NOW - timedelta(minutes=3), "192.0.2.4")
        + success(NOW - timedelta(minutes=2), "192.0.2.50")
    )
    write_status(files, snapshot(log_path=str(files.log)))

    overview = service.build_overview(files.log, files.status, NOW)

    assert checks(overview) == {
        "The Fail2ban log is receiving entries": "success",
        "1 failed sign-in in the last 24 hours": "info",
        "The ban snapshot is current": "success",
    }
    assert [jail["label"] for jail in overview["jails"]] == [
        "Sign-in failures", "Scanner traps", "Unknown pages", "Manual blocks",
    ]
    assert overview["jails"][3]["rules"] == (
        "Never blocks anyone by itself. Every manual block is permanent until you remove it."
    )
    assert overview["jails"][0]["rules"] == "Blocks an address after 5 failed sign-ins within 5 minutes, for 1 hour."
    bans = overview["bans"]
    assert [ban["ip"] for ban in bans] == ["198.51.100.7", "203.0.113.10"]
    assert bans[0]["permanent"] is True
    assert bans[0]["reason"] == "Scanner trap: GET /.env"
    assert bans[1]["reason"] == "Failed sign-in: invalid credentials"
    counts = {item["kind"]: item["count"] for item in overview["activity"]["counts"]}
    assert counts == {"login_fail": 1, "trap": 1, "probe": 1, "login_success": 1}
    assert overview["activity"]["addresses"] == 4
    assert "203.0.113.10" in [row["ip"] for row in overview["activity"]["top_blocked"]]
    assert "192.0.2.4" in [row["ip"] for row in overview["activity"]["top_unblocked"]]
    assert overview["activity"]["latest"][0]["label"] == "Signed in"


def test_missing_log_setting_and_snapshot(files):
    overview = service.build_overview(None, files.status, NOW)
    assert checks(overview) == {
        "MyPortal isn't writing a Fail2ban log": "danger",
        "No ban snapshot yet": "danger",
    }
    assert overview["bans"] == []
    assert overview["jails"] == []


def test_stale_snapshot_and_quiet_log(files):
    files.log.write_text(fail(NOW - timedelta(days=2), "203.0.113.10"))
    write_status(files, snapshot(NOW - timedelta(minutes=20), log_path=str(files.log)))
    result = checks(service.build_overview(files.log, files.status, NOW))
    assert result["The Fail2ban log has had no new entries for 2 days"] == "warning"
    assert result["The ban snapshot is out of date"] == "warning"
    assert not any("failed sign-in" in title for title in result)


def test_log_with_only_ordinary_entries_is_receiving_and_has_no_failed_sign_ins(files):
    """A quiet portal logs normal INFO lines but no failed sign-ins: that is healthy."""
    files.log.write_text(
        line(NOW - timedelta(hours=3), "INFO", "-", "API OPERATION create | entity_type=ticket")
        + line(NOW - timedelta(minutes=7), "INFO", "tickets", "Ticket 42 updated")
    )
    write_status(files, snapshot(log_path=str(files.log)))
    overview = service.build_overview(files.log, files.status, NOW)
    result = checks(overview)
    assert result["The Fail2ban log is receiving entries"] == "success"
    assert result["No failed sign-ins in the last 24 hours"] == "info"
    assert "warning" not in result.values()
    receiving = next(c for c in overview["health"] if c["title"] == "The Fail2ban log is receiving entries")
    assert "7 minutes ago" in receiving["detail"]


def test_failed_sign_ins_are_counted_by_address(files):
    files.log.write_text(
        fail(NOW - timedelta(minutes=9), "203.0.113.10")
        + fail(NOW - timedelta(minutes=8), "203.0.113.10")
        + fail(NOW - timedelta(minutes=7), "198.51.100.3")
    )
    write_status(files, snapshot(log_path=str(files.log)))
    overview = service.build_overview(files.log, files.status, NOW)
    check = next(c for c in overview["health"] if "failed sign-ins in the last 24 hours" in c["title"])
    assert check["title"] == "3 failed sign-ins in the last 24 hours"
    assert check["status"] == "info"
    assert "2 addresses" in check["detail"]


def test_empty_log_file_has_never_received_entries(files):
    files.log.write_text("")
    result = checks(service.build_overview(files.log, None, NOW))
    assert result["The Fail2ban log hasn't received any entries"] == "warning"


def test_loopback_addresses_point_at_trusted_proxies(files):
    files.log.write_text("".join(probe(NOW - timedelta(minutes=i), "127.0.0.1") for i in range(12)))
    write_status(files, snapshot(log_path=str(files.log)))
    overview = service.build_overview(files.log, files.status, NOW)
    problem = next(c for c in overview["health"] if "server itself" in c["title"])
    assert problem["status"] == "danger"
    assert "TRUSTED_PROXIES" in problem["detail"]


@pytest.mark.parametrize(
    "fail2ban, title",
    [
        ({"available": False, "running": False, "error": "fail2ban-client is not installed.", "version": None},
         "Fail2ban isn't installed"),
        ({"available": True, "running": False, "error": "Failed to access socket path", "version": None},
         "Fail2ban isn't running"),
    ],
)
def test_fail2ban_down(files, fail2ban, title):
    write_status(files, snapshot(jails=[], fail2ban=fail2ban))
    assert checks(service.build_overview(files.log, files.status, NOW))[title] == "danger"


def test_missing_jail_and_wrong_log_file(files):
    files.log.write_text(fail(NOW - timedelta(minutes=1), "203.0.113.10"))
    data = snapshot(log_path="/var/log/other.log")
    data["jails"] = [jail for jail in data["jails"] if jail["name"] != "myportal-probe"]
    write_status(files, data)
    result = checks(service.build_overview(files.log, files.status, NOW))
    assert result["The Unknown pages jail isn't loaded"] == "warning"
    assert result["The Sign-in failures jail reads a different file"] == "warning"


def test_invalid_and_unreadable_snapshot(files):
    files.status.write_text("{not json")
    assert checks(service.build_overview(None, files.status, NOW))["The ban snapshot couldn't be read"] == "danger"

    files.status.write_text(json.dumps({"version": 99}))
    assert checks(service.build_overview(None, files.status, NOW))["The ban snapshot couldn't be read"] == "danger"

    if os.geteuid() != 0:
        files.status.write_text(json.dumps(snapshot()))
        files.status.chmod(0)
        result = checks(service.build_overview(None, files.status, NOW))
        assert result["MyPortal can't read the ban snapshot"] == "danger"


def test_reads_the_rotated_log_when_the_current_file_is_new(files):
    rotated = files.log.parent / "auth.2026-11-26_00-00-00_000000.log.gz"
    with gzip.open(rotated, "wt") as handle:
        handle.write(trap(NOW - timedelta(hours=20), "198.51.100.7"))
    files.log.write_text(probe(NOW - timedelta(minutes=10), "192.0.2.4"))
    result = service.read_recent_events(files.log, NOW)
    assert [event.kind for event in result.events] == ["trap", "probe"]


def _deny_rotated(monkeypatch, files):
    """Make every rotated file fail to open, as one owned by another account does."""

    real = service._plain_chunks_newest_first

    def chunks(path, chunk_size=None):
        if path != files.log:
            raise PermissionError(13, "Permission denied", str(path))
        return real(path, chunk_size)

    monkeypatch.setattr(service, "_plain_chunks_newest_first", chunks)


def test_unreadable_rotated_log_is_skipped_not_fatal(files, monkeypatch):
    """Regression: a rotated file the portal cannot read made the whole log 'unreadable' daily."""
    rotated = files.log.parent / "auth.2026-11-26_00-00-31_856831.log"
    rotated.write_text(trap(NOW - timedelta(hours=20), "198.51.100.7"))
    files.log.write_text(fail(NOW - timedelta(minutes=10), "203.0.113.10"))
    write_status(files, snapshot(log_path=str(files.log)))
    _deny_rotated(monkeypatch, files)

    result = service.read_recent_events(files.log, NOW)
    assert result.readable is True
    assert [event.kind for event in result.events] == ["login_fail"]
    assert result.skipped == [f"{rotated}: [Errno 13] Permission denied: '{rotated}'"]

    overview = checks(service.build_overview(files.log, files.status, NOW))
    assert overview["The Fail2ban log is receiving entries"] == "success"
    assert overview["1 older Fail2ban log file couldn't be read"] == "warning"
    assert "The Fail2ban log file can't be read" not in overview


def test_address_lines_skip_an_unreadable_rotated_log(files, monkeypatch):
    rotated = files.log.parent / "auth.2026-11-26_00-00-31_856831.log"
    rotated.write_text(trap(NOW - timedelta(hours=20), "203.0.113.10"))
    files.log.write_text(fail(NOW - timedelta(minutes=10), "203.0.113.10"))
    _deny_rotated(monkeypatch, files)

    result = service.read_address_lines(files.log, "203.0.113.10", NOW)
    assert len(result["entries"]) == 1


def test_unreadable_current_log_is_still_reported(files, monkeypatch):
    files.log.write_text(fail(NOW - timedelta(minutes=10), "203.0.113.10"))

    def chunks(path, chunk_size=None):
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(service, "_plain_chunks_newest_first", chunks)
    result = service.read_recent_events(files.log, NOW)
    assert result.readable is False
    assert "Permission denied" in result.error


def test_rotated_file_removed_after_listing_is_ignored(files, monkeypatch):
    files.log.write_text(fail(NOW - timedelta(minutes=10), "203.0.113.10"))
    gone = files.log.parent / "auth.2026-11-26_00-00-31_856831.log"
    monkeypatch.setattr(Path, "glob", lambda self, pattern: iter([gone]))
    # Listed as a file, then removed by compression before its mtime is read.
    monkeypatch.setattr(Path, "is_file", lambda self: True)
    assert service._rotated_logs(files.log) == []


def request(at, ip, route="/api/rmm/agent/checks/report", status=200, level="INFO"):
    stamp = at.astimezone(timezone(timedelta(hours=10))).strftime("%Y-%m-%dT%H:%M:%S.000+10:00")
    return (
        f"{stamp} | {level} | 12cb65f3-976c-4406-b55e-afbbc655ceac | - | - | Request completed | "
        f"client_ip={ip} duration_ms=55.28 method=POST request_id=12cb65f3-976c-4406-b55e-afbbc655ceac "
        f"route={route} status_code={status}\n"
    )


def test_request_completed_lines_are_counted_per_address(files):
    files.log.write_text(
        "2026-11-26T21:12:54.975+10:00 | INFO | 1aa3c5cb-ffce-498e-b5de-5149566d3fa8 | - | - | Request completed"
        " | client_ip=192.168.3.164 duration_ms=892.24 method=POST request_id=1aa3c5cb-ffce-498e-b5de-5149566d3fa8"
        " route=/api/rmm/agent/event-logs status_code=200\n"
        + request(NOW - timedelta(hours=3), "58.171.213.60")
        + request(NOW - timedelta(minutes=30), "58.171.213.60")
        + request(NOW - timedelta(minutes=1), "::ffff:220.253.96.24", status=500, level="ERROR").replace(
            "Request completed", "Request completed with server error")
        + request(NOW - timedelta(minutes=1), "unknown")
    )
    result = service.read_recent_events(files.log, NOW)

    assert result.events == []
    assert result.request_count == 4
    assert {ip: seen.count for ip, seen in result.requests.items()} == {
        "192.168.3.164": 1, "58.171.213.60": 2, "220.253.96.24": 1,
    }
    assert result.requests["58.171.213.60"].first_seen == NOW - timedelta(hours=3)


def test_request_address_cannot_be_spoofed_by_the_route(files):
    files.log.write_text(
        request(NOW - timedelta(minutes=1), "203.0.113.5", route="/x client_ip=10.0.0.1")
        + line(NOW - timedelta(minutes=1), "INFO", "-", "Something else | note=a | Request completed | client_ip=10.0.0.2")
    )
    result = service.read_recent_events(files.log, NOW)
    assert set(result.requests) == {"203.0.113.5"}


def test_requests_do_not_change_security_counts(files):
    files.log.write_text(
        success(NOW - timedelta(minutes=10), "203.0.113.5")
        + request(NOW - timedelta(minutes=5), "203.0.113.5")
        + request(NOW - timedelta(minutes=4), "198.51.100.20")
    )
    overview = service.build_overview(files.log, None, NOW)
    counts = {item["kind"]: item["count"] for item in overview["activity"]["counts"]}
    assert counts == {"login_fail": 0, "trap": 0, "probe": 0, "login_success": 1}
    assert overview["activity"]["addresses"] == 2
    assert overview["activity"]["top_blocked"] == overview["activity"]["top_unblocked"] == []
    assert [event["label"] for event in overview["activity"]["latest"]] == ["Signed in"]
    rows = {row["ip"]: row for row in overview["connections"]}
    assert rows["203.0.113.5"]["breakdown"] == "1 signed in, 1 request"
    assert rows["203.0.113.5"]["last_event"] == "Request"
    assert rows["198.51.100.20"]["breakdown"] == "1 request"
    assert rows["198.51.100.20"]["total"] == 1


def test_reads_the_whole_window_across_chunks_and_rotated_files(files, monkeypatch):
    monkeypatch.setattr(service, "SCAN_CHUNK_BYTES", 512)
    older = files.log.parent / "auth.2026-11-25_00-00-00_000000.log.gz"
    with gzip.open(older, "wt") as handle:
        handle.write(success(NOW - timedelta(hours=30), "192.0.2.1") + success(NOW - timedelta(hours=23), "192.0.2.2"))
    os.utime(older, (NOW.timestamp() - 3600 * 20, NOW.timestamp() - 3600 * 20))
    oldest = files.log.parent / "auth.2026-11-24_00-00-00_000000.log"
    oldest.write_text(success(NOW - timedelta(hours=50), "192.0.2.3"))
    os.utime(oldest, (NOW.timestamp() - 3600 * 48, NOW.timestamp() - 3600 * 48))
    files.log.write_text(
        success(NOW - timedelta(hours=12), "203.0.113.9")
        + "".join(request(NOW - timedelta(minutes=600 - i), f"198.51.100.{i % 200}") for i in range(500))
    )

    result = service.read_recent_events(files.log, NOW)

    assert [event.ip for event in result.events] == ["192.0.2.2", "203.0.113.9"]
    assert result.request_count == 500
    assert len(result.requests) == 200
    assert result.truncated is False
    assert result.last_entry_at == NOW - timedelta(minutes=101)


def test_stops_at_the_byte_cap_and_says_how_far_it_read(files, monkeypatch):
    monkeypatch.setattr(service, "SCAN_CHUNK_BYTES", 1024)
    files.log.write_text(
        success(NOW - timedelta(hours=20), "203.0.113.9")
        + "".join(request(NOW - timedelta(minutes=500 - i), "198.51.100.1") for i in range(400))
    )
    result = service.read_recent_events(files.log, NOW, max_bytes=8192)
    assert result.truncated is True
    assert result.events == []
    assert result.covered_since is not None and result.covered_since > NOW - timedelta(hours=20)
    assert 0 < result.request_count < 400


@pytest.mark.parametrize(
    "seconds, text",
    [(None, None), (-1, "permanently"), (300, "5 minutes"), (3600, "1 hour"), (86400, "1 day"),
     (2419200, "4 weeks"), (5400, "90 minutes"), (45, "45 seconds")],
)
def test_humanize_seconds(seconds, text):
    assert service.humanize_seconds(seconds) == text


def test_describe_rules_for_first_hit_and_increments():
    info = service.EXPECTED_JAILS["myportal-honeypot"]
    text = service.describe_rules(info, {"maxretry": 1, "findtime": 3600, "bantime": 86400,
                                         "bantime_increment": True, "bantime_maxtime": 2419200})
    assert text == ("Blocks an address on the first of its scanner requests, for 1 day. "
                    "Repeat offenders are blocked for longer each time, up to 4 weeks.")


# --- page -----------------------------------------------------------------

def page_request(query: bytes = b""):
    import app.main as main

    return Request({
        "type": "http", "method": "GET", "scheme": "https", "path": "/admin/fail2ban", "root_path": "",
        "query_string": query, "headers": [], "server": ("portal.test", 443),
        "app": main.app, "router": main.app.router,
    })


@pytest.fixture
def page_env(monkeypatch, files):
    import app.main as main
    from app.core import config

    async def base_context(request, user, *, extra=None):
        context = await main._build_public_context(request, extra=extra)
        context.update(current_user=user, user=user, is_super_admin=True, has_admin_access=True,
                       menu_access={}, current_path=request.url.path)
        return context

    async def admin(request):
        return {"id": 1, "is_super_admin": True, "email": "admin@example.com"}, None

    monkeypatch.setattr(main, "_build_base_context", base_context)
    monkeypatch.setattr(main, "_require_super_admin_page", admin)
    settings = SimpleNamespace(fail2ban_log_path=files.log, fail2ban_status_path=files.status)
    monkeypatch.setattr(config, "get_settings", lambda: settings)
    files.known = {}

    async def classify(addresses):
        return {
            address: files.known.get(address, {"status": "unknown", "assets": []})
            for address in addresses
        }

    monkeypatch.setattr(handlers.wan_ip_history, "classify_addresses", classify)
    return files


@pytest.mark.parametrize("authenticated", [False, True])
@pytest.mark.asyncio
async def test_page_rejects_non_super_admin(monkeypatch, authenticated):
    import app.main as main

    async def user(request):
        if authenticated:
            return {"id": 2, "is_super_admin": False}, None
        return None, RedirectResponse("/login", status_code=303)

    monkeypatch.setattr(main, "_require_authenticated_user", user)
    if authenticated:
        with pytest.raises(HTTPException) as error:
            await handlers.admin_fail2ban_page(page_request())
        assert error.value.status_code == 403
    else:
        response = await handlers.admin_fail2ban_page(page_request())
        assert response.status_code == 303


@pytest.mark.asyncio
async def test_page_renders_health_jails_bans_and_activity(page_env):
    now = datetime.now(timezone.utc)
    page_env.log.write_text(trap(now - timedelta(minutes=2), "198.51.100.7", path="/<script>alert(1)</script>"))
    write_status(page_env, snapshot(now - timedelta(seconds=10), log_path=str(page_env.log)))

    response = await handlers.admin_fail2ban_page(page_request())
    body = response.body.decode()

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert "The ban snapshot is current" in body
    assert "Sign-in failures" in body and "Scanner traps" in body and "Unknown pages" in body
    assert "198.51.100.7" in body and "203.0.113.10" in body
    assert "sudo fail2ban-client unban" in body
    assert "<script>alert(1)</script>" not in body
    assert "unbanip" not in body and "<form method=\"post\"" not in body


@pytest.mark.asyncio
async def test_page_uses_a_section_workspace_with_a_left_nav(page_env):
    write_status(page_env, snapshot(datetime.now(timezone.utc), log_path=str(page_env.log)))
    body = (await handlers.admin_fail2ban_page(page_request())).body.decode()

    assert 'data-ae-workspace' in body and "asset_edit_sections.js" in body
    nav = body.split("data-ae-nav>", 1)[1].split("</nav>", 1)[0]
    sections = {
        "health": "f2b-health",
        "jails": "f2b-jails-section",
        "bans": "f2b-bans-section",
        "activity": "f2b-activity",
        "latest": "f2b-latest-events",
        "connections": "f2b-connections-section",
    }
    for key, section_id in sections.items():
        assert f'href="#{section_id}" data-ae-link="{key}"' in nav
        assert f'id="{section_id}" data-ae-section="{key}"' in body
    # Section ids must not clash with the table wrappers the page already uses.
    assert 'id="f2b-connections-section"' in body and '<div id="f2b-connections">' in body


@pytest.mark.asyncio
async def test_page_hides_ban_section_without_a_snapshot(page_env):
    body = (await handlers.admin_fail2ban_page(page_request())).body.decode()
    assert 'data-ae-link="bans"' not in body and 'data-ae-section="bans"' not in body
    assert 'data-ae-link="health"' in body and 'data-ae-link="connections"' in body


@pytest.mark.asyncio
async def test_page_filters_bans_by_jail_and_search(page_env):
    write_status(page_env, snapshot(datetime.now(timezone.utc), log_path=str(page_env.log)))

    body = (await handlers.admin_fail2ban_page(page_request(b"jail=myportal-honeypot"))).body.decode()
    assert "<code>198.51.100.7</code>" in body
    assert "<code>203.0.113.10</code>" not in body

    body = (await handlers.admin_fail2ban_page(page_request(b"q=203.0.113"))).body.decode()
    assert "<code>203.0.113.10</code>" in body
    assert "<code>198.51.100.7</code>" not in body

    body = (await handlers.admin_fail2ban_page(page_request(b"jail=sshd"))).body.decode()
    assert "<code>198.51.100.7</code>" in body and "<code>203.0.113.10</code>" in body


@pytest.mark.asyncio
async def test_page_explains_a_missing_setup(page_env):
    response = await handlers.admin_fail2ban_page(page_request())
    body = response.body.decode()
    assert response.status_code == 200
    assert "No ban snapshot yet" in body
    assert "myportal-fail2ban-snapshot.timer" in body


# --- recent connections ---------------------------------------------------

def test_connections_list_each_address_once_newest_first(files):
    files.log.write_text(
        success(NOW - timedelta(hours=3), "203.0.113.5")
        + fail(NOW - timedelta(hours=2), "198.51.100.7")
        + success(NOW - timedelta(hours=1), "203.0.113.5")
        + probe(NOW - timedelta(minutes=5), "::ffff:198.51.100.7")
    )
    overview = service.build_overview(files.log, None, NOW)
    rows = overview["connections"]

    assert [row["ip"] for row in rows] == ["198.51.100.7", "203.0.113.5"]
    first, second = rows
    assert first["total"] == 2
    assert first["breakdown"] == "1 failed sign-in, 1 unknown page"
    assert first["last_event"] == "Unknown page"
    assert second["total"] == 2 and second["breakdown"] == "2 signed in"
    assert second["first_seen"] == (NOW - timedelta(hours=3)).isoformat()
    assert second["last_seen"] == (NOW - timedelta(hours=1)).isoformat()


@pytest.mark.asyncio
async def test_page_shows_known_historical_and_unknown_connections(page_env):
    now = datetime.now(timezone.utc)
    page_env.log.write_text(
        success(now - timedelta(minutes=3), "203.0.113.5")
        + success(now - timedelta(minutes=2), "198.51.100.9")
        + fail(now - timedelta(minutes=1), "192.0.2.77")
    )
    page_env.known = {
        "203.0.113.5": {"status": "current", "assets": ["PC-01 (Acme)"]},
        "198.51.100.9": {"status": "historical", "assets": ["<b>Old PC</b>"]},
    }

    body = (await handlers.admin_fail2ban_page(page_request())).body.decode()
    assert "Recent connections" in body
    assert '<span class="status status--success">Known</span>' in body
    assert '<span class="status status--info">Historical</span>' in body
    assert '<span class="status status--neutral">Unknown</span>' in body
    assert "PC-01 (Acme)" in body
    assert "<b>Old PC</b>" not in body

    def connections(body):
        return body.split('<div id="f2b-connections">', 1)[1].split("</table>", 1)[0]

    body = (await handlers.admin_fail2ban_page(page_request())).body.decode()
    assert 'id="f2b-connections-filter-known"' not in body  # the column filter covers this

    body = connections((await handlers.admin_fail2ban_page(page_request(b"conn_q=acme"))).body.decode())
    assert "<code>203.0.113.5</code>" in body and "<code>198.51.100.9</code>" not in body


@pytest.mark.asyncio
async def test_page_shows_blocked_as_a_known_status(page_env):
    now = datetime.now(timezone.utc)
    page_env.log.write_text(
        fail(now - timedelta(minutes=3), "203.0.113.10")
        + trap(now - timedelta(minutes=2), "198.51.100.7")
        + success(now - timedelta(minutes=1), "192.0.2.77")
    )
    write_status(page_env, snapshot(now - timedelta(seconds=10), log_path=str(page_env.log)))
    page_env.known = {"203.0.113.10": {"status": "current", "assets": ["PC-01 (Acme)"]}}

    body = (await handlers.admin_fail2ban_page(page_request())).body.decode()
    rows = {
        row.split("<code>", 1)[1].split("</code>", 1)[0]: row
        for row in body.split('<div id="f2b-connections">', 1)[1].split("</tbody>", 1)[0].split("<tr>")[1:]
        if "<code>" in row
    }
    blocked_known = rows["203.0.113.10"].split('data-column-key="known"', 1)[1].split("</td>", 1)[0]
    assert 'data-sort-value="Blocked"' in blocked_known
    assert 'class="status status--danger"' in blocked_known and ">Blocked</span>" in blocked_known
    assert "report it as their public IP right now" in blocked_known
    assert 'data-known="current"' in rows["203.0.113.10"]  # the block warning still knows it's a customer
    assert 'data-sort-value="Blocked"' in rows["198.51.100.7"]
    assert 'data-sort-value="Unknown"' in rows["192.0.2.77"]


@pytest.mark.asyncio
async def test_page_renders_when_known_lookup_fails(page_env, monkeypatch):
    page_env.log.write_text(success(datetime.now(timezone.utc), "203.0.113.5"))

    async def broken(addresses):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(handlers.wan_ip_history, "classify_addresses", broken)
    response = await handlers.admin_fail2ban_page(page_request())
    body = response.body.decode()
    assert response.status_code == 200
    assert "couldn&#39;t look up the addresses" in body or "couldn't look up the addresses" in body
    assert '<span class="status status--neutral">Unknown</span>' in body


@pytest.mark.asyncio
async def test_page_counts_requests_and_explains_caps(page_env, monkeypatch):
    now = datetime.now(timezone.utc)
    page_env.log.write_text(
        success(now - timedelta(minutes=5), "203.0.113.5")
        + request(now - timedelta(minutes=2), "58.171.213.60")
        + request(now - timedelta(minutes=1), "220.253.96.24")
    )
    body = (await handlers.admin_fail2ban_page(page_request())).body.decode()
    connections = body.split('<div id="f2b-connections">', 1)[1].split("</table>", 1)[0]
    assert "<code>58.171.213.60</code>" in connections and "<code>220.253.96.24</code>" in connections
    assert '<span class="stat-strip__stat-label">Addresses</span> <span class="stat-strip__stat-value">3</span>' in " ".join(body.split())
    assert '<span class="stat-strip__stat-label">Signed in</span> <span class="stat-strip__stat-value">1</span>' in " ".join(body.split())
    assert "most recent of" not in body and "too large to read" not in body

    monkeypatch.setattr(service, "MAX_CONNECTIONS", 1)
    body = (await handlers.admin_fail2ban_page(page_request())).body.decode()
    assert "Showing the 1 most recent of 3 addresses." in body

    monkeypatch.setattr(service, "MAX_SCAN_BYTES", 100)
    monkeypatch.setattr(service, "SCAN_CHUNK_BYTES", 100)
    body = (await handlers.admin_fail2ban_page(page_request())).body.decode()
    assert "too large to read all 24 hours" in body


# --- per-address log lines and block commands -------------------------------

def test_read_address_lines_returns_only_that_address_newest_first(files):
    files.log.write_text(
        success(NOW - timedelta(hours=30), "203.0.113.5")
        + fail(NOW - timedelta(minutes=50), "203.0.113.5")
        + request(NOW - timedelta(minutes=40), "203.0.113.50", route="/203.0.113.5")
        + request(NOW - timedelta(minutes=30), "203.0.113.5", route="/api/rmm/agent/event-logs")
        + request(NOW - timedelta(minutes=20), "::ffff:203.0.113.5", status=500, level="ERROR").replace(
            "Request completed", "Request completed with server error")
        + probe(NOW - timedelta(minutes=10), "203.0.113.5", path="/<b>x</b>")
    )
    result = service.read_address_lines(files.log, " 203.0.113.5 ", NOW)

    assert result["ip"] == "203.0.113.5"
    assert [entry["label"] for entry in result["entries"]] == [
        "Unknown page", "Server error", "Request", "Failed sign-in",
    ]
    assert result["entries"][0]["detail"] == "GET /<b>x</b>"
    assert result["entries"][1]["status"] == "500"
    assert result["entries"][2]["detail"] == "POST /api/rmm/agent/event-logs"
    assert result["limited"] is False and result["truncated"] is False


def test_read_address_lines_stops_at_the_limit(files, monkeypatch):
    monkeypatch.setattr(service, "SCAN_CHUNK_BYTES", 512)
    files.log.write_text("".join(request(NOW - timedelta(minutes=300 - i), "198.51.100.1") for i in range(300)))
    result = service.read_address_lines(files.log, "198.51.100.1", NOW, limit=20)
    assert result["limited"] is True
    assert len(result["entries"]) == 20
    assert result["entries"][0]["occurred_at"] == (NOW - timedelta(minutes=1)).isoformat()


@pytest.mark.parametrize("value", ["", "not-an-ip", "1.2.3.4; rm -rf /", "203.0.113.5/24"])
def test_read_address_lines_rejects_anything_but_an_address(files, value):
    with pytest.raises(ValueError):
        service.read_address_lines(files.log, value, NOW)


def test_connections_flag_which_addresses_can_be_blocked(files):
    files.log.write_text(
        request(NOW - timedelta(minutes=3), "8.8.8.8")
        + request(NOW - timedelta(minutes=2), "192.168.3.164")
        + request(NOW - timedelta(minutes=1), "127.0.0.1")
    )
    rows = {row["ip"]: row for row in service.build_overview(files.log, None, NOW)["connections"]}
    assert (rows["8.8.8.8"]["blockable"], rows["8.8.8.8"]["private"]) == (True, False)
    assert (rows["192.168.3.164"]["blockable"], rows["192.168.3.164"]["private"]) == (True, True)
    assert rows["127.0.0.1"]["blockable"] is False


def address_request(query: bytes):
    import app.main as main

    return Request({
        "type": "http", "method": "GET", "scheme": "https", "path": "/admin/fail2ban/address", "root_path": "",
        "query_string": query, "headers": [], "server": ("portal.test", 443),
        "app": main.app, "router": main.app.router,
    })


@pytest.mark.asyncio
async def test_address_endpoint_returns_json_for_super_admins(page_env):
    page_env.log.write_text(request(datetime.now(timezone.utc) - timedelta(minutes=1), "203.0.113.5"))
    response = await handlers.admin_fail2ban_address(address_request(b"ip=203.0.113.5"))
    data = json.loads(response.body)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert data["ip"] == "203.0.113.5" and len(data["entries"]) == 1

    response = await handlers.admin_fail2ban_address(address_request(b"ip=1.2.3.4%3Becho"))
    assert response.status_code == 400


@pytest.mark.asyncio
async def test_address_endpoint_rejects_anyone_else(monkeypatch):
    import app.main as main

    async def anonymous(request):
        return None, RedirectResponse("/login", status_code=303)

    monkeypatch.setattr(main, "_require_super_admin_page", anonymous)
    response = await handlers.admin_fail2ban_address(address_request(b"ip=203.0.113.5"))
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_page_offers_row_actions_and_modals(page_env):
    now = datetime.now(timezone.utc)
    page_env.log.write_text(
        request(now - timedelta(minutes=2), "203.0.113.5") + request(now - timedelta(minutes=1), "127.0.0.1")
    )
    body = (await handlers.admin_fail2ban_page(page_request())).body.decode()
    assert 'id="f2b-lines-modal"' in body and 'id="f2b-block-modal"' in body
    assert body.count('data-f2b-lines-open') == 2
    assert body.count('data-f2b-block-open') == 1
    assert 'data-f2b-block-open data-ip="203.0.113.5"' in " ".join(body.split())
    assert "myportal-manual" in body
    assert "data-f2b-manual-setup" in body  # no ban snapshot, so the setup steps show
    assert "/static/js/fail2ban.js" in body


# --- manual blocks jail -------------------------------------------------------

def test_missing_manual_jail_asks_for_setup(files):
    data = snapshot(log_path=str(files.log))
    data["jails"] = [jail for jail in data["jails"] if jail["name"] != "myportal-manual"]
    write_status(files, data)
    result = checks(service.build_overview(files.log, files.status, NOW))
    assert result["The Manual blocks jail isn't loaded"] == "warning"


def test_manual_jail_that_is_not_permanent_is_flagged(files):
    data = snapshot(log_path=str(files.log))
    for jail in data["jails"]:
        if jail["name"] == "myportal-manual":
            jail["settings"]["bantime"] = 86400
    write_status(files, data)
    overview = service.build_overview(files.log, files.status, NOW)
    assert checks(overview)["Manual blocks aren't permanent"] == "warning"
    manual = next(jail for jail in overview["jails"] if jail["name"] == "myportal-manual")
    assert manual["rules"] == "Never blocks anyone by itself. Manual blocks last 1 day."


@pytest.mark.asyncio
async def test_block_modal_hides_setup_steps_once_the_manual_jail_runs(page_env):
    now = datetime.now(timezone.utc)
    page_env.log.write_text(request(now - timedelta(minutes=1), "8.8.8.8"))
    write_status(page_env, snapshot(now - timedelta(seconds=10), log_path=str(page_env.log)))
    body = (await handlers.admin_fail2ban_page(page_request())).body.decode()
    assert "data-f2b-manual-setup" not in body
    assert "isn&#39;t set to block permanently" not in body and "isn't set to block permanently" not in body
    assert "It goes into the <strong>Manual blocks</strong> jail" in body


def test_bundled_manual_jail_is_permanent_and_its_filter_never_matches():
    import configparser
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "deploy" / "fail2ban"
    jail = configparser.ConfigParser(interpolation=None)
    jail.read(root / "myportal-manual.local")
    assert jail["myportal-manual"]["bantime"] == "-1"
    assert jail["myportal-manual"]["filter"] == "myportal-manual"

    filt = configparser.ConfigParser(interpolation=None)
    filt.read(root / "myportal-manual.conf")
    regex = re.compile(filt["Definition"]["failregex"].replace("<ADDR>", r"(?P<addr>\S+)"))
    for sample in (
        fail(NOW, "203.0.113.10"), trap(NOW, "203.0.113.10"), probe(NOW, "203.0.113.10"),
        success(NOW, "203.0.113.10"), request(NOW, "203.0.113.10"),
    ):
        # Fail2ban matches what follows the timestamp.
        assert not regex.search(sample.split(" ", 1)[1].rstrip("\n"))


def _manual_ban(ip, banned_at="2026-11-26T11:00:00+00:00"):
    return {"ip": ip, "banned_at": banned_at, "ban_seconds": -1, "unbans_at": None}


def _manual_snapshot(files, bans):
    data = snapshot(log_path=str(files.log))
    for jail in data["jails"]:
        if jail["name"] == "myportal-manual":
            jail["bans"] = bans
            jail["currently_banned"] = len(bans)
    write_status(files, data)


def test_subnet_ban_reports_activity_from_addresses_inside_it(files):
    files.log.write_text(
        request(NOW - timedelta(minutes=9), "57.141.2.3")
        + probe(NOW - timedelta(minutes=8), "57.141.9.9", path="/wp-admin")
        + request(NOW - timedelta(minutes=7), "57.141.4.4")
        + request(NOW - timedelta(minutes=6), "57.142.0.1")
    )
    _manual_snapshot(files, [_manual_ban("57.141.0.0/16")])

    overview = service.build_overview(files.log, files.status, NOW)

    ban = next(row for row in overview["bans"] if row["ip"] == "57.141.0.0/16")
    assert ban["reason"] == "Unknown page: GET /wp-admin from 57.141.9.9 (3 addresses in this range seen)"
    rows = {row["ip"]: row for row in overview["connections"]}
    assert rows["57.141.2.3"]["blocked"] is True
    assert rows["57.141.9.9"]["blocked"] is True
    assert rows["57.142.0.1"]["blocked"] is False
    assert [row["ip"] for row in overview["activity"]["top_blocked"]] == ["57.141.9.9"]


def test_busiest_addresses_are_ranked_separately_when_blocked_or_not(files):
    # Twelve busy blocked addresses must not push the quieter unblocked ones off the page.
    files.log.write_text("".join(
        probe(NOW - timedelta(minutes=5), f"{network}.{number}") * (number + extra)
        for network, extra in (("57.141.0", 20), ("57.142.0", 0)) for number in range(1, 13)
    ))
    _manual_snapshot(files, [_manual_ban("57.141.0.0/16")])
    activity = service.build_overview(files.log, files.status, NOW)["activity"]
    assert [row["ip"] for row in activity["top_blocked"]] == [f"57.141.0.{number}" for number in range(12, 2, -1)]
    assert [row["ip"] for row in activity["top_unblocked"]] == [f"57.142.0.{number}" for number in range(12, 2, -1)]
    assert activity["top_unblocked"][0]["total"] == 12


@pytest.mark.asyncio
async def test_page_shows_busiest_blocked_and_unblocked_addresses(page_env):
    now = datetime.now(timezone.utc)
    page_env.log.write_text(
        probe(now - timedelta(minutes=2), "57.141.9.9") + probe(now - timedelta(minutes=1), "8.8.8.8"))
    _manual_snapshot(page_env, [_manual_ban("57.141.0.0/16")])
    body = (await handlers.admin_fail2ban_page(page_request())).body.decode()
    section = body[body.index('id="f2b-activity"'):]
    blocked = section[section.index('id="f2b-top-blocked-title"'):section.index('id="f2b-top-unblocked-title"')]
    unblocked = section[section.index('id="f2b-top-unblocked-title"'):section.index("</section>")]
    assert "57.141.9.9" in blocked and "8.8.8.8" not in blocked and "data-f2b-block-open" not in blocked
    assert "8.8.8.8" in unblocked and "57.141.9.9" not in unblocked and "data-f2b-block-open" in unblocked
    page_env.status.unlink()
    body = (await handlers.admin_fail2ban_page(page_request())).body.decode()
    assert "it can't tell which addresses are blocked" in body


def test_subnet_ban_with_only_requests_and_single_address_ban_with_requests(files):
    files.log.write_text(
        request(NOW - timedelta(minutes=5), "57.141.2.3")
        + request(NOW - timedelta(minutes=4), "43.173.72.74")
    )
    _manual_snapshot(files, [_manual_ban("57.141.0.0/16"), _manual_ban("43.173.72.74"), _manual_ban("43.130.59.67")])

    bans = {row["ip"]: row for row in service.build_overview(files.log, files.status, NOW)["bans"]}

    assert bans["57.141.0.0/16"]["reason"] == "Request from 57.141.2.3"
    assert bans["43.173.72.74"]["reason"] == "Request"
    assert bans["43.130.59.67"]["reason"] is None


# --- WHOIS --------------------------------------------------------------------

def _whois_row(ip, isp, country, upstream=None):
    from app.features.fail2ban import whois

    return {
        "ip": ip, "status": "found", "looked_up_at": datetime(2026, 12, 1),
        "summary": {"isp": isp, "country": country, "country_name": whois.country_name(country),
                    "network_label": f"{upstream} (AS38195)" if upstream else None},
    }


@pytest.fixture
def saved_whois(monkeypatch):
    from app.features.fail2ban import whois

    rows: dict[str, dict] = {}

    async def get_results(addresses):
        return {ip: rows[ip] for ip in addresses if ip in rows}

    monkeypatch.setattr(whois.repo, "get_results", get_results)
    return rows


@pytest.mark.asyncio
async def test_page_shows_whois_country_isp_and_network(page_env, saved_whois):
    now = datetime.now(timezone.utc)
    page_env.log.write_text(
        trap(now - timedelta(minutes=3), "115.186.230.40")
        + fail(now - timedelta(minutes=2), "8.8.4.4")
        + request(now - timedelta(minutes=1), "203.0.113.5")
    )
    saved_whois["115.186.230.40"] = _whois_row("115.186.230.40", "Origin Internet", "AU", "SUPERLOOP (AUSTRALIA) PTY LTD")
    saved_whois["8.8.4.4"] = _whois_row("8.8.4.4", "<b>Google LLC</b>", "US")

    body = (await handlers.admin_fail2ban_page(page_request())).body.decode()
    for table in ("f2b-top-unblocked", "f2b-latest", "f2b-connections"):
        section = body.split(f'data-table-id="{table}"', 1)[1].split("</table>", 1)[0]
        assert re.search(r'data-column-key="country"\s+data-filter-options="multiple"', section)
        assert re.search(r'data-column-key="isp"\s+data-filter-options="multiple"', section)
        assert '<span title="AU">Australia</span>' in section
        assert "Origin Internet" in section
    connections = body.split('data-table-id="f2b-connections"', 1)[1].split("</table>", 1)[0]
    assert "SUPERLOOP (AUSTRALIA) PTY LTD (AS38195)" in connections
    assert "&lt;b&gt;Google LLC&lt;/b&gt;" in connections and "<b>Google LLC</b>" not in body
    assert 'id="f2b-whois-modal"' in body
    # WHOIS actions only for public addresses (203.0.113.5 is a documentation range).
    assert body.count("data-f2b-whois-open\n") == 2
    assert body.count('data-f2b-whois-open data-refresh="true"') == 2

    filtered = (await handlers.admin_fail2ban_page(page_request(b"conn_q=australia"))).body.decode()
    filtered = filtered.split('<div id="f2b-connections">', 1)[1].split("</table>", 1)[0]
    assert "<code>115.186.230.40</code>" in filtered and "<code>8.8.4.4</code>" not in filtered


@pytest.mark.asyncio
async def test_page_renders_when_whois_storage_fails(page_env, monkeypatch):
    from app.features.fail2ban import whois

    async def broken(addresses):
        raise RuntimeError("no table")

    monkeypatch.setattr(whois.repo, "get_results", broken)
    page_env.log.write_text(fail(datetime.now(timezone.utc) - timedelta(minutes=1), "8.8.4.4"))
    response = await handlers.admin_fail2ban_page(page_request())
    assert response.status_code == 200
    assert "read saved WHOIS details, so Country, ISP and Network are blank" in response.body.decode()


def whois_post(payload: dict):
    async def receive():
        return {"type": "http.request", "body": json.dumps(payload).encode(), "more_body": False}

    return Request({"type": "http", "method": "POST", "path": "/admin/fail2ban/whois", "headers": [],
                    "query_string": b""}, receive)


@pytest.mark.asyncio
async def test_whois_endpoints(page_env, monkeypatch):
    from app.features.fail2ban import whois

    async def get_result(ip):
        return {"ip": ip, "status": "found", "summary": {"isp": "Origin Internet"}, "raw_text": "inetnum: x",
                "registry": "APNIC", "server": "whois.apnic.net", "source_ip": ip,
                "looked_up_at": datetime(2026, 12, 1)} if ip == "115.186.230.40" else None

    monkeypatch.setattr(whois.repo, "get_result", get_result)
    request_for = lambda query: Request({  # noqa: E731
        "type": "http", "method": "GET", "path": "/admin/fail2ban/whois", "headers": [], "query_string": query,
    })

    data = json.loads((await handlers.admin_fail2ban_whois(request_for(b"ip=115.186.230.40"))).body)
    assert data["saved"]["summary"]["isp"] == "Origin Internet"
    assert data["saved"]["raw_text"] == "inetnum: x"
    assert data["saved"]["source_ip"] is None
    assert json.loads((await handlers.admin_fail2ban_whois(request_for(b"ip=8.8.4.4"))).body)["saved"] is None
    assert (await handlers.admin_fail2ban_whois(request_for(b"ip=nope"))).status_code == 400

    calls = []

    async def lookup(ip, *, purpose, refresh):
        calls.append((ip, purpose, refresh))
        if ip == "9.9.9.9":
            raise whois.LimitReached("limit", detail="whois.arin.net")
        if ip == "10.0.0.1":
            raise whois.WhoisError("private")
        if ip == "1.1.1.1":
            raise whois.WhoisError("unreachable", detail="secret detail")
        return {"ip": ip, "summary": {}, "from_cache": False}

    monkeypatch.setattr(whois, "lookup", lookup)
    response = await handlers.admin_fail2ban_whois_lookup(whois_post({"ip": "8.8.4.4", "refresh": True}))
    assert response.status_code == 200 and calls[-1] == ("8.8.4.4", "manual", True)
    limited = await handlers.admin_fail2ban_whois_lookup(whois_post({"ip": "9.9.9.9"}))
    assert limited.status_code == 429
    assert json.loads(limited.body)["detail"] == whois.ERROR_MESSAGES["limit"]
    assert (await handlers.admin_fail2ban_whois_lookup(whois_post({"ip": "10.0.0.1"}))).status_code == 400
    down = await handlers.admin_fail2ban_whois_lookup(whois_post({"ip": "1.1.1.1"}))
    assert down.status_code == 503 and "secret detail" not in down.body.decode()
