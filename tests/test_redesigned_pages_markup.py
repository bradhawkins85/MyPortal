"""Guards the list-first, edit-in-a-modal layout of the redesigned pages."""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / "app" / "templates"

PAGES = [
    "admin/call_recordings.html",
    "admin/calls.html",
    "admin/imap.html",
    "admin/m365_mail.html",
    "admin/matrix_chat_configuration.html",
    "admin/sla_templates.html",
    "admin/subscriptions.html",
    "admin/tag_synonyms.html",
    "admin/tags.html",
    "admin/voice_monitor.html",
    "assets/expirations.html",
    "devices/index.html",
    "dmarc/index.html",
    "m365/best_practices.html",
    "m365/best_practices_settings.html",
    "m365/diagnostics.html",
    "subscriptions/index.html",
]


@pytest.mark.parametrize("page", PAGES)
def test_page_uses_shared_dialogs_and_scripts(page: str) -> None:
    html = (TEMPLATES / page).read_text(encoding="utf-8")
    assert "<dialog" not in html
    assert not re.search(r"\son(click|submit)=", html)
    assert not re.search(r"<style\b", html)
    # Scripts live in app/static/js; only JSON data blocks stay in the page.
    for tag in re.findall(r"<script\b[^>]*>", html):
        assert "src=" in tag or "application/json" in tag, tag


@pytest.mark.parametrize("page", PAGES)
def test_modal_openers_point_at_a_modal_on_the_page(page: str) -> None:
    html = (TEMPLATES / page).read_text(encoding="utf-8")
    opened = set(re.findall(r'data-modal-open"?[=:]\s*"([\w-]+)"', html))
    for modal_id in opened:
        element = rf'<div class="modal[^"]*"[^>]*\bid="{modal_id}"|<div[^>]*\bid="{modal_id}"[^>]*class="modal'
        assert re.search(element, html) or f'_modal("{modal_id}"' in html, modal_id


def test_empty_state_macro_is_defined_once() -> None:
    macros = (TEMPLATES / "macros" / "tables.html").read_text(encoding="utf-8")
    assert macros.count("{% macro empty_state(") == 1


def _front_end_files() -> list[Path]:
    scripts = [
        path
        for path in (ROOT / "app" / "static" / "js").glob("*.js")
        if ".min." not in path.name and not path.name.startswith("swagger")
    ]
    return [*scripts, *TEMPLATES.rglob("*.html")]


def test_pages_use_shared_messages_instead_of_browser_popups() -> None:
    """alert() and prompt() block the page and can't be styled or labelled."""

    offenders = []
    for path in _front_end_files():
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if line.lstrip().startswith(("*", "//")):
                continue
            if re.search(r"(?<![.\w-])(?:window\.)?(?:alert|prompt)\(", line):
                offenders.append(f"{path.relative_to(ROOT)}:{number}")
    assert offenders == []


def test_browser_tab_names_the_page_before_the_app() -> None:
    base = (TEMPLATES / "base.html").read_text(encoding="utf-8")
    assert "{% block title %}{{ title | default('Dashboard', true) }}{% endblock %} · {{ app_name }}</title>" in base


def test_fixed_page_size_tables_have_a_pager() -> None:
    for path in TEMPLATES.rglob("*.html"):
        html = path.read_text(encoding="utf-8")
        for table in re.findall(r"<table\b[^>]*\bdata-page-size=[^>]*>", html):
            literal, variable = re.search(r'\sid="(?:([\w-]+)|\{\{ (\w+) \}\})"', table).groups()
            argument = f'"{literal}"' if literal else variable
            assert f"table_pager({argument})" in html, f"{path.name}: {argument}"


def test_ticket_card_headings_hold_no_buttons() -> None:
    for page in ("admin/ticket_detail.html", "scheduling/_ticket_appointments.html"):
        html = (TEMPLATES / page).read_text(encoding="utf-8")
        for summary in re.findall(r"<summary\b.*?</summary>", html, re.S):
            assert not re.search(r"<(button|a|input|select)\b", summary), summary[:200]


def test_page_scripts_live_in_their_own_files() -> None:
    """Long inline scripts can't be cached, linted or searched like the rest."""

    # Rendered on its own for the tray app's window, without base.html.
    standalone = {"tray/chat_popup.html"}
    # Runs before first paint to restore the sidebar and theme.
    shell = {"base.html"}
    offenders = []
    for path in TEMPLATES.rglob("*.html"):
        name = path.relative_to(TEMPLATES).as_posix()
        if name in standalone | shell:
            continue
        for attrs, body in re.findall(r"<script\b([^>]*)>(.*?)</script>", path.read_text(encoding="utf-8"), re.S):
            if "src=" in attrs or "application/json" in attrs:
                continue
            if body.count("\n") >= 60:
                offenders.append(name)
    assert offenders == []
