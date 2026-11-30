"""RMM NOC wallboard and its kiosk links."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.core.database import db
from app.features.rmm import PACK, wallboard_routes
from app.repositories import rmm_wallboard as repo
from app.services import rmm_wallboard as wallboard

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 11, 30, 12, 0)


def test_pack_registers_routes():
    paths = {route.path for router in PACK.routers for route in router.routes}
    assert {"/rmm/wallboard", "/api/rmm/wallboard", "/rmm/wallboard/links", "/rmm/wallboard/links/{link_id:int}/revoke",
            "/wallboard/{token}", "/wallboard/{token}/data"} <= paths


def test_ago_reads_naturally():
    assert wallboard.ago(NOW - timedelta(seconds=20), NOW) == "just now"
    assert wallboard.ago(NOW - timedelta(minutes=7), NOW) == "7 min ago"
    assert wallboard.ago(NOW - timedelta(hours=3, minutes=5), NOW) == "3 h 5 min ago"
    assert wallboard.ago(NOW - timedelta(days=4), NOW) == "4 days ago"
    assert wallboard.ago(None, NOW) == "unknown"


@pytest.mark.asyncio
async def test_board_lists_checks_offline_devices_and_urgent_tickets(monkeypatch):
    from app.services import slas as sla_service

    monkeypatch.setattr(repo, "failing_checks", AsyncMock(return_value=[{
        "check_name": "Disk C:", "asset_name": "SRV-01", "company_name": "Contoso", "value_text": "C: 2 GB free",
        "changed_at": NOW - timedelta(minutes=12), "asset_id": 10, "agent_id": 1, "ticket_id": None}]))
    offline = AsyncMock(return_value=[{"hostname": "LAPTOP", "company_name": "Contoso", "os": "windows",
                                       "last_seen_utc": NOW - timedelta(hours=2), "agent_id": 2}])
    monkeypatch.setattr(repo, "recently_offline", offline)
    monkeypatch.setattr(repo, "open_sla_ticket_ids", AsyncMock(return_value=[5, 6, 7]))
    monkeypatch.setattr(sla_service, "statuses_for_tickets", AsyncMock(return_value={
        5: {"state": "at_risk", "label": "At risk", "resolution_due_at": datetime(2026, 11, 30, 13, tzinfo=timezone.utc)},
        6: {"state": "on_track", "label": "On track"},
        7: {"state": "breached", "label": "Breached", "response_breached": True,
            "response_due_at": datetime(2026, 11, 30, 11, tzinfo=timezone.utc), "paused": True},
    }))
    tickets = AsyncMock(return_value={
        5: {"ticket_number": "1005", "subject": "Printer", "company_name": "Contoso", "priority": "high"},
        7: {"ticket_number": None, "subject": "Email down", "company_name": "Contoso", "assigned_email": "a@x"},
    })
    monkeypatch.setattr(repo, "tickets", tickets)
    monkeypatch.setattr(repo, "agent_counts", AsyncMock(return_value={"total": 12, "online": 10}))
    data = await wallboard.board([1], now=NOW)
    assert data["checks"] == [{"check": "Disk C:", "device": "SRV-01", "asset_id": 10, "company": "Contoso",
                               "result": "C: 2 GB free", "since": "2026-11-30T11:48:00Z", "since_label": "12 min ago",
                               "ticket_id": None}]
    assert data["offline"][0]["device"] == "LAPTOP" and data["offline"][0]["last_seen_label"] == "2 h ago"
    assert offline.await_args.kwargs == {"offline_before": NOW - timedelta(minutes=15),
                                         "seen_after": NOW - timedelta(hours=24)}
    assert [item["id"] for item in data["tickets"]] == [7, 5]  # breached first
    assert data["tickets"][0]["number"] == "7" and data["tickets"][0]["paused"]
    assert data["tickets"][0]["due"] == "2026-11-30T11:00:00Z" and data["tickets"][1]["assigned"] == "Unassigned"
    assert sorted(tickets.await_args.args[0]) == [5, 7]
    assert data["counts"] == {"failing_checks": 1, "offline": 1, "breached": 1, "at_risk": 1, "devices": 12,
                              "online": 10}


def test_links_are_validated_and_tokens_hashed():
    assert wallboard.parse_link({"name": "NOC TV", "company_id": "all"}, allowed_company_ids={1}) == {
        "name": "NOC TV", "company_id": None}
    assert wallboard.parse_link({"name": "TV", "company_id": "1"}, allowed_company_ids={1})["company_id"] == 1
    for form in ({"name": ""}, {"name": "TV", "company_id": "2"}, {"name": "TV", "company_id": "x"}):
        with pytest.raises(wallboard.LinkError):
            wallboard.parse_link(form, allowed_company_ids={1})
    token = wallboard.new_token()
    assert len(token) >= 40 and wallboard.hash_token(token) != token and len(wallboard.hash_token(token)) == 64


@pytest.mark.asyncio
async def test_resolve_token_checks_format_and_marks_use(monkeypatch):
    find = AsyncMock(return_value={"id": 3, "name": "TV", "company_id": None, "last_used_at": NOW - timedelta(seconds=10)})
    touch = AsyncMock()
    monkeypatch.setattr(repo, "find_link", find)
    monkeypatch.setattr(repo, "touch_link", touch)
    assert await wallboard.resolve_token("short") is None
    assert await wallboard.resolve_token("../etc/passwd" * 4) is None
    find.assert_not_awaited()
    token = "a" * 43
    assert (await wallboard.resolve_token(token, now=NOW))["id"] == 3
    assert find.await_args.args[0] == wallboard.hash_token(token)
    touch.assert_not_awaited()  # used within the last minute
    find.return_value = {"id": 3, "name": "TV", "company_id": None, "last_used_at": None}
    await wallboard.resolve_token(token, now=NOW)
    touch.assert_awaited_once_with(3, NOW)
    find.return_value = None
    with pytest.raises(HTTPException) as excinfo:
        await wallboard_routes._kiosk(token)
    assert excinfo.value.status_code == 404


def _board():
    return {"generated_at": "2026-11-30T12:00:00Z", "refresh_seconds": 60,
            "checks": [{"check": "<script>x</script>", "device": "SRV", "company": "C", "result": "bad",
                        "since_label": "1 min ago"}],
            "offline": [], "tickets": [{"number": "9", "subject": "Down", "company": "C", "priority": "High",
                                        "assigned": "a@x", "state": "breached", "state_label": "Breached", "paused": False}],
            "counts": {"failing_checks": 1, "offline": 0, "breached": 1, "at_risk": 0, "devices": 3, "online": 2}}


def test_templates_render_and_escape():
    from tests.test_rmm_scripts import _environment

    env = _environment()
    env.globals["static_url"] = lambda path: path
    html = env.get_template("rmm/wallboard.html").render(title="Contoso", board=_board(), data_url="/api/rmm/wallboard",
                                                         exit_url="/rmm/checks", scope_toggle={"href": "/x", "label": "Every company"})
    assert "&lt;script&gt;x&lt;/script&gt;" in html and "<script>x</script>" not in html
    assert "No devices went offline in the last day." in html and "#9 Down" in html
    assert 'data-wallboard-url="/api/rmm/wallboard"' in html and 'http-equiv="refresh"' in html
    assert "wb-kpi--danger" in html and "2</span>/<span" in html
    kiosk = env.get_template("rmm/wallboard.html").render(title="TV", board=_board(), data_url="/wallboard/t/data",
                                                          exit_url=None, scope_toggle=None)
    assert ">Exit<" not in kiosk
    links = env.get_template("rmm/wallboard_links.html").render(
        links=[{"id": 1, "name": "TV", "company_name": None, "last_used_at": None, "revoked_at": None},
               {"id": 2, "name": "Old", "company_name": "C", "last_used_at": NOW, "revoked_at": NOW}],
        companies=[{"id": 1, "name": "Contoso"}], new_link="https://portal/wallboard/abc", errors={},
        form={"name": "", "company_id": ""})
    assert "https://portal/wallboard/abc" in links and "Revoked" in links and "Every company" in links
    assert links.count('{% include') == 0 and "onfocus" not in links
    source = (ROOT / "app/templates/rmm/wallboard_links.html").read_text()
    assert source.count('{% include "partials/csrf.html" %}') == 2


def test_wallboard_js_never_uses_inner_html():
    source = (ROOT / "app/static/js/rmm_wallboard.js").read_text()
    assert "innerHTML" not in source and "textContent" in source


def test_migration():
    sql = (ROOT / "migrations/594_rmm_wallboard_links.sql").read_text()
    assert sql.startswith("-- phase: expand") and "UNIQUE (token_hash)" in sql and "token_hash CHAR(64)" in sql


@pytest.mark.asyncio
async def test_repository_queries_bind_every_value(monkeypatch):
    calls = []

    def record(sql, params=None):
        calls.append((sql, params or ()))

    monkeypatch.setattr(db, "fetch_all", AsyncMock(side_effect=lambda sql, params=None: record(sql, params) or []))
    monkeypatch.setattr(db, "fetch_one", AsyncMock(side_effect=lambda sql, params=None: record(sql, params)))
    monkeypatch.setattr(db, "execute", AsyncMock(side_effect=lambda sql, params=None: record(sql, params)))
    monkeypatch.setattr(db, "execute_returning_lastrowid",
                        AsyncMock(side_effect=lambda sql, params=None: record(sql, params) or 1))
    for scope in (None, [1, 2], []):
        await repo.failing_checks(scope)
        await repo.recently_offline(scope, offline_before=NOW, seen_after=NOW)
        await repo.agent_counts(scope, online_after=NOW)
        await repo.open_sla_ticket_ids(scope)
    await repo.tickets([3, 1])
    await repo.list_links()
    await repo.get_link(1)
    await repo.find_link("a" * 64)
    await repo.create_link(name="TV", company_id=None, token_hash="b" * 64, user_id=1)
    await repo.revoke_link(1, NOW)
    await repo.touch_link(1, NOW)
    for sql, params in calls:
        assert sql.count("%s") == len(params), sql
    with pytest.raises(KeyError):
        repo._company_filter("companies.id; DROP TABLE", [1])
