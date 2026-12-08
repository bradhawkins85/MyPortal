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
    assert "search_placeholder='Search by full number'" in TEMPLATE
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


MODAL = (ROOT / "app/templates/admin/_sms_new_message_modal.html").read_text(encoding="utf-8")
COMPOSE = (ROOT / "app/static/js/sms_compose.js").read_text(encoding="utf-8")


def test_modal_markup_follows_guidelines():
    for needle in (
        'id="sms-new-modal"',
        'role="dialog"',
        'aria-modal="true"',
        'aria-labelledby="sms-new-modal-title"',
        '{% if not compose_open %} hidden{% endif %}',
        'enctype="multipart/form-data"',
        '{% include "partials/csrf.html" %}',
        'name="numbers"',
        'name="message"',
        'name="pictures"',
        "data-sms-count",
        "data-sms-preview",
        "data-sms-summary",
        'data-sms-max-chars="{{ compose.max_chars }}"',
        "New message",
        "Send a text or picture message from your SMS Gate phone.",
    ):
        assert needle in MODAL, needle
    assert re.search(r'<input[^>]*name="pictures"[^>]*\bmultiple\b[^>]*accept=', MODAL)
    assert re.search(r'<[^>]*data-sms-error[^>]*role="alert"|<[^>]*role="alert"[^>]*data-sms-error', MODAL)
    assert re.search(r'<a [^>]*data-modal-close[^>]*href="/admin/sms"[^>]*>Cancel</a>', MODAL)
    assert re.search(r'<button type="submit"[^>]*>Send</button>', MODAL)
    assert MODAL.index(">Cancel</a>") < MODAL.index(">Send</button>")
    for banned in ("onclick=", "onchange=", 'style="', "<dialog"):
        assert banned not in MODAL, banned


def test_page_includes_modal_and_fixes_carry_overs():
    assert 'include "admin/_sms_new_message_modal.html" %}' in TEMPLATE
    assert "ignore missing" not in TEMPLATE
    assert "sms_message_utils.js" in TEMPLATE and "sms_compose.js" in TEMPLATE
    assert 'caption="Messages"' in TEMPLATE
    assert "newest first by default" not in TEMPLATE
    assert re.search(r"{% elif search_needs_keys %}\s*{% elif page > 1 and total > 0 %}", TEMPLATE)
    assert "data-sms-detail-status-row hidden" in TEMPLATE
    assert "data-sms-status-labels" in TEMPLATE
    assert "statusLabel(" in SCRIPT


def test_compose_script_uses_text_nodes():
    for banned in ("innerHTML", "insertAdjacentHTML", "outerHTML"):
        assert banned not in COMPOSE, banned
    assert "URL.createObjectURL" in COMPOSE and "revokeObjectURL" in COMPOSE
    assert "Accept: 'application/json'" in COMPOSE
    assert "new FormData(form)" in COMPOSE
    assert "console." not in COMPOSE


def test_compose_fix_round_behaviours():
    assert "window.location.reload()" in COMPOSE
    assert "location.assign" not in COMPOSE
    assert "response.redirected" in COMPOSE or "redirected = response.redirected" in COMPOSE
    assert "session has expired" in COMPOSE
    assert "normaliseNewlines" in COMPOSE
    assert re.search(r"data-sms-numbers-note role=\"alert\"", MODAL)


def test_wiki_documents_sms_inbox():
    wiki = (ROOT / "docs/wiki/integrations/SMS Gate.md").read_text(encoding="utf-8")
    assert "## SMS inbox" in wiki
    for needle in (
        "/admin/sms",
        "Can't be read",
        "latest 500",
        "20 numbers",
        "1600 characters",
        "5 pictures",
        "encrypted",
        "/api/sms/connection",
    ):
        assert needle in wiki, needle


def test_change_log_entry_exists():
    import json

    entries = [
        path
        for path in (ROOT / "changes").glob("*.json")
        if "SMS inbox" in json.loads(path.read_text(encoding="utf-8")).get("summary", "")
    ]
    assert len(entries) == 1


def test_header_shows_message_count_and_past_last_page_state():
    assert "data-sms-total" in _block("header_title")
    assert "No messages on this page" in TEMPLATE
    assert "Go to page 1" in TEMPLATE
    assert re.search(r"page > 1 and total > 0.*?No messages on this page.*?No messages match", TEMPLATE, re.S)


def test_modal_distinguishes_module_off_and_js_shows_missing_pictures():
    modal = (ROOT / "app/templates/admin/_sms_new_message_modal.html").read_text(encoding="utf-8")
    assert "compose.module_off" in modal and "switched off" in modal
    js = (ROOT / "app/static/js/sms_inbox.js").read_text(encoding="utf-8")
    assert "pictures_missing" in js and "Pictures weren't kept" in js


def test_search_copy_and_wiki_say_search_by_full_number():
    assert "Search by full number" in TEMPLATE
    wiki = (ROOT / "docs/wiki/integrations/SMS Gate.md").read_text(encoding="utf-8")
    assert "SMS_ENCRYPTION_KEYS" in wiki and "SMS_FINGERPRINT_KEY" in wiki
    assert "only where one was" in wiki or "only for some messages" in wiki or "Contact names\nare only recorded" in wiki


def test_status_danger_shares_the_status_error_rule():
    css = (ROOT / "app/static/css/app.css").read_text(encoding="utf-8")
    assert re.search(r"\.status--danger,\s*\.status--error\s*{", css)
    assert css.count(".status--danger {") == 0


def _render(**overrides):
    from types import SimpleNamespace

    from jinja2 import ChoiceLoader, DictLoader, Environment, FileSystemLoader, select_autoescape

    stub_base = (
        "{% block header_title %}{% endblock %}{% block header_actions %}{% endblock %}"
        "{% block styles %}{% endblock %}{% block content %}{% endblock %}{% block scripts %}{% endblock %}"
    )
    env = Environment(
        loader=ChoiceLoader([DictLoader({"base.html": stub_base}), FileSystemLoader(ROOT / "app/templates")]),
        autoescape=select_autoescape(("html",)),
    )
    env.globals["static_url"] = lambda path: path
    context = {
        "rows": [], "total": 3, "page": 9, "total_pages": 1, "page_size": 25,
        "filters": {"q": "", "direction": "", "status": "", "range": "any", "sort": "newest"},
        "name_scan_capped": False, "search_needs_keys": False, "csrf_token": "tok",
        "banner": SimpleNamespace(state="ok", message=""), "compose_open": False,
        "compose": {
            "can_send": False, "module_off": True, "max_chars": 1600, "max_pictures": 5,
            "max_picture_mb": 10, "image_types": "image/jpeg", "max_recipients": 20,
        },
    }
    context.update(overrides)
    return env.get_template("admin/sms_inbox.html").render(**context)


def test_render_page_past_last_shows_link_to_first_page_and_module_note():
    body = _render()
    assert "No messages on this page" in body
    assert "No messages yet" not in body
    assert 'href="/admin/sms?page=1&page_size=25"' in body
    assert "3 messages" in body
    assert "switched off" in body
    assert "Search by full number" in body


def test_render_empty_inbox_keeps_first_run_copy():
    body = _render(total=0, page=1)
    assert "No messages yet" in body and "only where one was recorded" in body
