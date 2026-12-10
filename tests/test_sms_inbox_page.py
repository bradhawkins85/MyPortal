from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = (ROOT / "app/templates/admin/sms_inbox.html").read_text(encoding="utf-8")
CSS = (ROOT / "app/static/css/sms_inbox.css").read_text(encoding="utf-8")
SCRIPT = (ROOT / "app/static/js/sms_inbox.js").read_text(encoding="utf-8")
BASE = (ROOT / "app/templates/base.html").read_text(encoding="utf-8")
MODAL = (ROOT / "app/templates/admin/_sms_new_message_modal.html").read_text(encoding="utf-8")
COMPOSE = (ROOT / "app/static/js/sms_compose.js").read_text(encoding="utf-8")


def _block(name: str) -> str:
    match = re.search(r"{%\s*block " + name + r"\s*%}(.*?){%\s*endblock", TEMPLATE, re.S)
    assert match, name
    return match.group(1)


def test_template_follows_design_rules():
    assert '{% extends "base.html" %}' in TEMPLATE
    for needle in (
        "data-sms-convos",
        "data-sms-thread",
        "data-sms-reply",
        "page_header_actions",
        "data-utc=",
        "Can't be read",
        "data-sms-banner",
        'role="status"',
        'aria-live="polite"',
        'class="card card--panel',
        'aria-current="true"',
        'role="search"',
    ):
        assert needle in TEMPLATE, needle
    for banned in ("onclick=", "onchange=", 'style="', "<dialog"):
        assert banned not in TEMPLATE, banned
    assert "SMS" in _block("header_title")
    assert "<h1" not in _block("content")
    assert 'class="modal"' in MODAL and 'role="dialog"' in MODAL


def test_two_pane_layout_and_search():
    assert 'class="card card--panel sms-chat__list"' in TEMPLATE
    assert 'class="card card--panel sms-chat__thread"' in TEMPLATE
    assert re.search(r'<input[^>]*type="search"[^>]*name="q"', TEMPLATE)
    assert "Search by name or number" in TEMPLATE
    assert '"href": "/admin/sms?compose=1"' in TEMPLATE
    assert "data-sms-compose-open" in TEMPLATE
    assert 'href="/admin/sms?c={{ convo.id }}{{ list_query }}"' in TEMPLATE
    assert "convo.company_name" in TEMPLATE and "convo.number" in TEMPLATE


def test_reply_form_posts_to_the_open_conversation():
    form = re.search(r"<form class=\"sms-reply\".*?</form>", TEMPLATE, re.S).group(0)
    assert 'method="post"' in form and 'action="/admin/sms/send"' in form
    assert 'enctype="multipart/form-data"' in form
    assert '{% include "partials/csrf.html" %}' in form
    assert 'name="numbers" value="{{ active.number }}"' in form
    assert 'name="conversation" value="{{ active.id }}"' in form
    assert 'name="message"' in form and 'name="pictures"' in form
    assert re.search(r'<label class="visually-hidden" for="sms-reply-text">', form)


def test_empty_state_and_copy():
    assert "No messages yet" in TEMPLATE
    assert "SMS Gate" in TEMPLATE
    assert re.search(r"name_scan_capped.*?latest 500 conversations", TEMPLATE, re.S)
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


def test_script_wires_banner_search_and_reply():
    assert "data-sms-banner-url" in SCRIPT or "smsBannerUrl" in SCRIPT
    assert "[data-sms-search]" in SCRIPT and "data-sms-convo-text" in SCRIPT
    assert "[data-sms-reply]" in SCRIPT and "requestSubmit" in SCRIPT
    assert "scrollHeight" in SCRIPT
    assert "MyPortalTime" in SCRIPT and "data-utc-format" in SCRIPT
    assert "MyPortalSmsInbox" in SCRIPT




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
    assert re.search(r"{% elif search_needs_keys %}\s*{% elif page > 1 and total > 0 %}", TEMPLATE)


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
    assert "No conversations on this page" in TEMPLATE
    assert "Go to page 1" in TEMPLATE
    assert re.search(r"page > 1 and total > 0.*?No conversations on this page.*?No conversations match", TEMPLATE, re.S)


def test_modal_distinguishes_module_off_and_js_shows_missing_pictures():
    modal = (ROOT / "app/templates/admin/_sms_new_message_modal.html").read_text(encoding="utf-8")
    assert "compose.module_off" in modal and "switched off" in modal
    assert "item.pictures_missing" in TEMPLATE and "Pictures weren't kept" in TEMPLATE


def test_search_copy_and_wiki_say_search_by_name_or_number():
    assert "Search by name or number" in TEMPLATE
    wiki = (ROOT / "docs/wiki/integrations/SMS Gate.md").read_text(encoding="utf-8")
    assert "SMS_ENCRYPTION_KEYS" in wiki and "SMS_FINGERPRINT_KEY" in wiki
    assert "only where one was" in wiki or "only for some messages" in wiki or "Contact names\nare only recorded" in wiki


def test_status_danger_shares_the_status_error_rule():
    css = (ROOT / "app/static/css/app.css").read_text(encoding="utf-8")
    assert re.search(r"\.status--danger,\s*\.status--error\s*{", css)
    assert css.count(".status--danger {") == 0


def _message_row(**overrides):
    data = {"id": 5, "direction": "inbound", "status": "received", "body": "Hello <b>there</b>",
            "occurred_at": "2026-12-09 12:00:00", "phone_number": "+61400111222",
            "phone_fingerprint": "fp"}
    data.update(overrides)
    return data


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
        "conversations": [], "total": 3, "page": 9, "total_pages": 1,
        "filters": {"q": "", "page": 9, "conversation": 0},
        "name_scan_capped": False, "search_needs_keys": False, "csrf_token": "tok",
        "active": None, "active_key": 0, "thread": [], "thread_open": False, "thread_limit": 200,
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
    assert "No conversations on this page" in body
    assert "No messages yet" not in body
    assert 'href="/admin/sms"' in body and "Go to page 1" in body
    assert "3 conversations" in body
    assert "switched off" in body
    assert "Search by name or number" in body


def test_render_empty_inbox_keeps_first_run_copy():
    body = _render(total=0, page=1)
    assert "No messages yet" in body and "one conversation per number" in body
    assert "No conversation open" in body


def test_render_conversation_list_and_thread():
    from app.features.sms_gateway.inbox import ThreadMessage, build_conversation, build_row

    contact = {"name": "Ann Lee", "company_name": "Acme"}
    convo = build_conversation(_message_row(), contact)
    other = build_conversation(_message_row(id=4, phone_number="+61400999888", phone_fingerprint="fp2"))
    thread = [
        ThreadMessage(row=build_row(_message_row(id=3, direction="outbound", status="failed", error="No signal")),
                      body="Sent <script>", media=[], pictures_missing=False),
        ThreadMessage(row=build_row(_message_row()), body="Hello <b>there</b>\nLine two", media=[], pictures_missing=True),
    ]
    body = _render(
        conversations=[convo, other], total=2, page=1, active=convo, active_key=5, thread=thread,
        thread_open=True,
        compose={"can_send": True, "module_off": False, "max_chars": 1600, "max_pictures": 5,
                 "max_picture_mb": 10, "image_types": "image/jpeg", "max_recipients": 20},
    )
    assert "sms-chat--thread-open" in body
    assert ">Ann Lee</span>" in body and "+61400111222 · Acme" in body
    assert ">AL<" in body
    # A conversation without a MyPortal contact shows its number as the title.
    assert '<span class="sms-convo__name">+61400999888</span>' in body
    assert 'href="/admin/sms?c=5"' in body and 'aria-current="true"' in body
    assert "&lt;script&gt;" in body and "<script>" not in body.split("sms-thread__messages")[1].split("</ol>")[0]
    assert "Hello &lt;b&gt;there&lt;/b&gt;" in body
    assert "sms-msg sms-msg--out sms-msg--failed" in body and "No signal" in body
    assert "Pictures weren't kept" in body
    assert 'name="numbers" value="+61400111222"' in body
    assert 'name="conversation" value="5"' in body
    assert "data-sms-reply-send disabled" not in body


def test_render_unreadable_conversation_cannot_be_answered():
    from app.features.sms_gateway.inbox import build_conversation

    convo = build_conversation(_message_row(phone_number=None, decrypt_error=True))
    body = _render(conversations=[convo], total=1, page=1, active=convo, active_key=5)
    assert "Unknown contact" in body and "Can't be read" in body
    assert "can't reply here" in body
    assert "data-sms-reply>" not in body


def test_compose_to_field_searches_contacts():
    assert 'role="combobox"' in MODAL and 'aria-controls="sms-new-suggestions"' in MODAL
    assert 'data-sms-contacts-url="/api/sms/contacts"' in MODAL
    assert re.search(r'<ul[^>]*role="listbox"[^>]*data-sms-suggest[^>]*hidden', MODAL)
    assert "Type a name or number" in MODAL
    for needle in ("aria-activedescendant", "ArrowDown", "encodeURIComponent(query)", "'mousedown'",
                   "chooseSuggestion", "conversation_id"):
        assert needle in COMPOSE, needle


def test_pictures_open_in_a_viewer_with_download():
    modal = re.search(r'<div class="modal" id="sms-picture-modal".*?</div>\s*</div>', TEMPLATE, re.S).group(0)
    for needle in ('role="dialog"', 'aria-modal="true"', 'aria-labelledby="sms-picture-title"', " hidden ",
                   "data-sms-viewer-image", "data-modal-close"):
        assert needle in modal, needle
    assert re.search(r'<a class="button button--primary"[^>]*\bdownload\b[^>]*data-sms-viewer-download>Download</a>', modal)
    assert modal.index(">Close</button>") < modal.index(">Download</a>")
    link = re.search(r'<a class="sms-msg__picture-link".*?</a>', TEMPLATE, re.S).group(0)
    assert 'href="{{ picture.url }}"' in link and 'target="_blank"' in link
    assert 'data-sms-picture-id="{{ picture.id }}"' in link and 'data-sms-message-id="{{ msg.id }}"' in link
    assert 'aria-controls="sms-picture-modal"' in link
    for needle in ("wirePictureViewer", "pictureUrls", "parseInt", "'Escape'", "?download=1", "removeAttribute('src')"):
        assert needle in SCRIPT, needle


def test_render_thread_picture_links_to_viewer():
    from app.features.sms_gateway.inbox import SMSMediaModel, ThreadMessage, build_conversation, build_row

    convo = build_conversation(_message_row(), {"name": "Ann Lee", "company_name": None})
    picture = SMSMediaModel(id=4, filename="photo.jpg", content_type="image/jpeg",
                            url="/api/sms/messages/5/media/4", download_url="/api/sms/messages/5/media/4?download=1")
    thread = [ThreadMessage(row=build_row(_message_row(media_count=1)), body="", media=[picture], pictures_missing=False)]
    body = _render(conversations=[convo], total=1, page=1, active=convo, active_key=5, thread=thread)
    assert 'data-sms-picture-kind="sms"' in body and 'data-sms-picture-id="4"' in body
    assert 'data-sms-message-id="5"' in body
    assert 'data-sms-picture-caption="From Ann Lee"' in body
    assert 'data-sms-picture-name="photo.jpg"' in body
    assert 'id="sms-picture-modal"' in body
