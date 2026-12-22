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
