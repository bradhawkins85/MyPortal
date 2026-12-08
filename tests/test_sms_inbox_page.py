from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = (ROOT / "app/templates/admin/sms_inbox.html").read_text(encoding="utf-8")
CSS = (ROOT / "app/static/css/sms_inbox.css").read_text(encoding="utf-8")
SCRIPT = (ROOT / "app/static/js/sms_inbox.js").read_text(encoding="utf-8")
BASE = (ROOT / "app/templates/base.html").read_text(encoding="utf-8")


def _block(name: str) -> str:
    match = re.search(r"{%\s*block " + name + r"\s*%}(.*?){%\s*endblock", TEMPLATE, re.S)
    assert match, name
    return match.group(1)


def test_template_follows_design_rules():
    assert '{% extends "base.html" %}' in TEMPLATE
    for needle in (
        "table_toolbar(",
        "data_table(",
        "pagination(",
        "page_header_actions",
        "data-utc=",
        "Can't be read",
        "data-sms-banner",
        'role="status"',
        'aria-live="polite"',
        'class="card card--panel"',
        "caption=",
    ):
        assert needle in TEMPLATE, needle
    for banned in ("onclick=", "onchange=", 'style="', "<dialog"):
        assert banned not in TEMPLATE, banned
    assert "SMS" in _block("header_title")
    assert "<h1" not in _block("content")
    assert 'class="modal"' in TEMPLATE and 'role="dialog"' in TEMPLATE


def test_toolbar_has_required_filters():
    for name in ("direction", "status", "range", "sort"):
        assert f'"name": "{name}"' in TEMPLATE, name
    assert "search_placeholder='Search by name or full number'" in TEMPLATE
    assert '"href": "/admin/sms?compose=1"' in TEMPLATE
    assert "data-sms-compose-open" in TEMPLATE


def test_empty_state_and_copy():
    assert "No messages yet" in TEMPLATE
    assert "SMS Gate" in TEMPLATE
    assert re.search(r"name_scan_capped.*?latest 500 messages", TEMPLATE, re.S)
    assert "message text" not in TEMPLATE.lower()


def test_sidebar_links_to_sms_page():
    match = re.search(
        r"{%\s*if feature_pack_available\('sms_gateway'\) and \([^%]*is_super_admin[^%]*"
        r"has_admin_technician_access[^%]*\)\s*%}(.*?){%\s*endif\s*%}",
        BASE,
        re.S,
    )
    assert match
    assert 'href="/admin/sms"' in match.group(1)
    assert "current_path.startswith('/admin/sms')" in match.group(1)
    assert 'aria-current="page"' in match.group(1)


def test_css_uses_tokens_only():
    assert "var(--" in CSS
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b", CSS)
    assert "rgb(" not in CSS and "rgba(" not in CSS
    stripped = re.sub(r"/\*.*?\*/", "", CSS, flags=re.S)
    for selector_block in re.findall(r"([^{}]+){", stripped):
        if selector_block.strip().startswith("@"):
            continue
        for selector in selector_block.split(","):
            assert selector.strip().startswith(".sms-"), selector.strip()


def test_message_text_never_set_as_html():
    for banned in ("innerHTML", "insertAdjacentHTML", "outerHTML"):
        assert banned not in SCRIPT, banned
    assert "|safe" not in TEMPLATE.replace("icon | safe", "")
    assert not re.search(r"row\.[a-z_]+\s*\|\s*safe", TEMPLATE)


def test_script_wires_banner_and_detail():
    assert "data-sms-banner-url" in SCRIPT or "smsBannerUrl" in SCRIPT
    assert "/api/sms/messages/" in SCRIPT
    assert "select" in SCRIPT and "'change'" in SCRIPT and ".submit" in SCRIPT or "requestSubmit" in SCRIPT
    assert "MyPortalSmsInbox" in SCRIPT
