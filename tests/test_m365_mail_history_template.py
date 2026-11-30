"""Regression checks for the M365 mail sync-history page."""

from pathlib import Path

import pytest

pytestmark = pytest.mark.anyio("asyncio")


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"

ROOT = Path(__file__).resolve().parents[1]
DASHBOARD = (ROOT / "app/templates/admin/m365_mail.html").read_text(encoding="utf-8")
TEMPLATE = (ROOT / "app/templates/admin/m365_mail_history.html").read_text(
    encoding="utf-8"
)
SCRIPT = (ROOT / "app/static/js/m365_mail_history.js").read_text(encoding="utf-8")


def test_sync_history_is_its_own_page_not_a_modal():
    assert "m365-mail-sync-history-modal" not in DASHBOARD
    assert 'role="dialog"' not in TEMPLATE
    assert '{% extends "base.html" %}' in TEMPLATE
    assert '"href": "/admin/modules/m365-mail"' in TEMPLATE
    assert 'href="/admin/modules/m365-mail/accounts/{{ account.id }}/history"' in DASHBOARD


def test_sync_history_completed_time_is_formatted_in_browser_local_time():
    assert 'datetime="{{ utc_iso(run.completed_at) }}"' in TEMPLATE
    assert "m365_mail_history.js" in TEMPLATE
    assert "new Date(element.dateTime)" in SCRIPT
    assert "completedAt.getFullYear()" in SCRIPT
    assert "completedAt.getMonth() + 1" in SCRIPT
    assert "completedAt.getHours()" in SCRIPT
    assert "completedAt.getMinutes()" in SCRIPT


def test_sync_history_offers_30_day_window_and_paging():
    assert "(30, 'Last 30 days')" in TEMPLATE
    assert 'name="days"' in TEMPLATE
    assert "Older runs" in TEMPLATE
    assert "page={{ hp.page + 1 }}" in TEMPLATE


async def test_history_route_renders_standalone_page(monkeypatch):
    from datetime import datetime, timezone
    from unittest.mock import AsyncMock

    from fastapi import Request
    from fastapi.responses import HTMLResponse
    from jinja2 import (
        ChoiceLoader,
        DictLoader,
        Environment,
        FileSystemLoader,
        select_autoescape,
    )

    from app.features.m365_mail import admin_routes

    main_module = admin_routes._main()
    account = {"id": 7, "name": "Helpdesk", "user_principal_name": "help@example.com"}
    run = {
        "id": 1,
        "status": "succeeded",
        "processed": 2,
        "created_count": 1,
        "attached_count": 1,
        "ignored_count": 0,
        "error_count": 0,
        "errors": [],
        "message_actions": [],
        "completed_at": datetime(2026, 11, 20, 3, 0, tzinfo=timezone.utc),
    }
    page = AsyncMock(
        return_value={
            "runs": [run], "days": 30, "page": 1, "per_page": 100,
            "total": 150, "total_pages": 2,
        }
    )
    monkeypatch.setattr(
        main_module, "_require_super_admin_page",
        AsyncMock(return_value=({"id": 1, "is_super_admin": True}, None)),
    )
    monkeypatch.setattr(admin_routes.m365_mail_service, "get_sync_history_page", page)
    monkeypatch.setattr(
        admin_routes.m365_mail_service, "get_account", AsyncMock(return_value=account)
    )

    rendered: dict = {}

    async def render(template_name, request, user, *, extra):
        env = Environment(
            loader=ChoiceLoader([
                DictLoader({"base.html": (
                    "{% block header_title %}{% endblock %}"
                    "{% block header_actions %}{% endblock %}"
                    "{% block content %}{% endblock %}"
                )}),
                FileSystemLoader(ROOT / "app/templates"),
            ]),
            autoescape=select_autoescape(("html", "xml")),
        )
        env.globals.update(utc_iso=lambda v: v.isoformat(), local_time=str)
        rendered["template"] = template_name
        return HTMLResponse(env.get_template(template_name).render(extra))

    monkeypatch.setattr(main_module, "_render_template", render)
    request = Request({"type": "http", "method": "GET", "path": "/x", "headers": []})

    response = await admin_routes.admin_m365_mail_account_history(
        7, request, days=30, page=1
    )

    body = response.body.decode()
    assert rendered["template"] == "admin/m365_mail_history.html"
    page.assert_awaited_once_with(7, days=30, page=1)
    assert "Sync history · Helpdesk" in body
    assert 'role="dialog"' not in body
    assert "Back to mailboxes" in body
    assert "Page 1 of 2" in body
    assert "/admin/modules/m365-mail/accounts/7/history?days=30&amp;page=2" in body
