"""Write with AI and Translate popups, with real templates/JS and intercepted API requests.

Run with RUN_BROWSER_TESTS=1 and system Chromium.
"""
import json
import os
from pathlib import Path
import shutil
from urllib.parse import urlsplit

from jinja2 import Environment, FileSystemLoader
import pytest

ROOT = Path(__file__).resolve().parents[1]
LANGUAGES = {"en": "English", "fr": "French"}


@pytest.fixture(scope="module")
def browser():
    if os.environ.get("RUN_BROWSER_TESTS") != "1":
        pytest.skip("Set RUN_BROWSER_TESTS=1 to run browser checks")
    api = pytest.importorskip("playwright.sync_api")
    executable = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE") or shutil.which("chromium")
    if not executable:
        pytest.skip("Chromium is required")
    with api.sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=executable, args=["--no-sandbox"])
        yield browser
        browser.close()


@pytest.fixture
def ticket_page(browser):
    env = Environment(loader=FileSystemLoader(ROOT / "app/templates"), autoescape=True)
    env.globals["feature_pack_available"] = lambda slug: True
    context = {
        "ticket": {"id": 7}, "reply": {"id": 11}, "show_time_actions": True, "show_resolution_actions": True,
        "show_translate": True, "csrf_token": "test-csrf", "ticket_text_languages": LANGUAGES,
        "ticket_reply_kinds": {"answer": ("Answer the customer", "")},
        "ticket_reply_tones": {"friendly": ("Friendly", "")},
        "ticket_text_changes": {"shorten": ("Make it shorter", ""), "translate": ("Translate", "")},
    }

    def render(name):
        return env.get_template(f"tickets/{name}.html").render(**context)

    html = f"""<!doctype html><meta charset="utf-8"><meta name="csrf-token" content="test-csrf">
      <link rel="stylesheet" href="/static/css/app.css">
      <details class="card card--panel ticket-reply-composer" open><summary>
        <button type="button" class="button" data-ticket-ai-writer-open>Write with AI</button></summary>
        <form id="ticket-reply-form"><div contenteditable="true" data-rich-text-content><p>My own text</p></div></form>
      </details>
      <div class="timeline" data-ticket-timeline data-ticket-id="7">
        <article data-ticket-reply data-reply-id="11">{render("_history_entry_menu")}
          <div data-timeline-message-content><p>Bonjour</p></div></article></div>
      {render("_ai_writer_modal")}{render("_translate_modal")}
      <script src="/static/js/main.js"></script><script src="/static/js/ticket_detail.js"></script>"""
    answers = {
        "/admin/tickets/7/suggest-reply": {
            "draft": "Restart it <now> [KB:printer].", "quality_response_id": 5,
            "sources": [{"reference": "KB:printer", "title": "Printer", "url": "/kb/printer"}],
        },
        "/admin/tickets/7/rewrite": {"text": "Short text"},
        "/admin/tickets/7/replies/11/translate": {"text": "Hello", "detected_language": "French"},
    }
    sent = []
    errors = []
    browser_context = browser.new_context(viewport={"width": 1280, "height": 900})
    page = browser_context.new_page()
    page.on("pageerror", lambda error: errors.append(str(error)))

    def respond(route):
        path = urlsplit(route.request.url).path
        if path == "/":
            route.fulfill(content_type="text/html", body=html)
        elif path.startswith("/static/"):
            route.fulfill(path=ROOT / "app" / path.lstrip("/"))
        elif path in answers:
            sent.append((path, json.loads(route.request.post_data)))
            route.fulfill(json=answers[path])
        else:
            route.fulfill(json={})

    page.route("**/*", respond)
    page.goto("http://portal.test/")
    page.sent = sent
    page.answers = answers
    yield page
    browser_context.close()
    assert errors == []


def test_a_draft_only_reaches_the_reply_when_accepted(ticket_page):
    page = ticket_page
    editor = page.locator("[data-rich-text-content]")
    modal = page.locator("#ticket-ai-writer-modal")
    page.click("[data-ticket-ai-writer-open]")
    page.click("[data-ticket-ai-generate]")
    output = page.locator("[data-ticket-ai-output]")
    page.wait_for_function("document.querySelector('[data-ticket-ai-output]').value !== ''")
    assert output.input_value() == "Restart it <now>."
    assert modal.get_by_role("link", name="Printer").is_visible()
    assert page.locator("[data-ticket-suggest-reply-rating]").is_visible()
    page.click("[data-ticket-ai-decline]")
    assert modal.is_hidden() and editor.inner_text().strip() == "My own text"

    page.click("[data-ticket-ai-writer-open]")
    assert output.input_value() == ""
    page.click("[data-ticket-ai-generate]")
    page.wait_for_function("document.querySelector('[data-ticket-ai-output]').value !== ''")
    output.fill("Restart it <today>.")
    page.click("[data-ticket-ai-accept]")
    assert modal.is_hidden()
    assert editor.inner_text().split() == ["My", "own", "text", "Restart", "it", "<today>."]


def test_rough_notes_are_sent_and_kept_until_a_draft_is_accepted(ticket_page):
    page = ticket_page
    notes = page.get_by_label("Your rough notes")
    page.click("[data-ticket-ai-writer-open]")
    notes.fill("restarted spooler\ntest page ok")
    page.select_option("[data-ticket-ai-task]", "shorten")
    assert notes.is_hidden()
    page.keyboard.press("Escape")

    page.click("[data-ticket-ai-writer-open]")
    page.select_option("[data-ticket-ai-task]", "answer")
    assert notes.input_value() == "restarted spooler\ntest page ok"
    page.click("[data-ticket-ai-generate]")
    page.locator("[data-ticket-ai-accept]:enabled").click()
    assert page.sent == [("/admin/tickets/7/suggest-reply", {
        "kind": "answer", "tone": "friendly", "notes": "restarted spooler\ntest page ok"})]
    page.click("[data-ticket-ai-writer-open]")
    assert notes.input_value() == ""


def test_accepting_an_improvement_replaces_the_text(ticket_page):
    page = ticket_page
    page.click("[data-ticket-ai-writer-open]")
    page.select_option("[data-ticket-ai-task]", "shorten")
    assert page.locator("[data-ticket-reply-tone]").is_hidden()
    assert page.locator("[data-ticket-rewrite-language]").is_hidden()
    page.click("[data-ticket-ai-generate]")
    page.locator("[data-ticket-ai-accept]:enabled").click()
    assert page.locator("[data-rich-text-content]").inner_text().strip() == "Short text"
    assert page.sent == [("/admin/tickets/7/rewrite", {"text": "My own text", "change": "shorten", "language": ""})]


def test_an_entry_is_translated_from_its_menu(ticket_page):
    page = ticket_page
    page.click("[data-history-menu] summary")
    page.click("[data-reply-translate]")
    modal = page.locator("#ticket-translate-modal")
    assert page.locator("[data-history-menu]").get_attribute("open") is None
    assert page.locator("[data-ticket-translate-original]").input_value() == "Bonjour"
    page.click("[data-ticket-translate-submit]")
    page.locator("[data-ticket-translate-insert]:enabled").wait_for()
    assert page.locator("[data-ticket-translate-result]").input_value() == "Hello"
    assert "Detected language: French" in modal.inner_text()
    assert page.sent[0][1] == {"source": "auto", "language": "en"}
    page.select_option("[data-ticket-translate-from]", "en")
    page.click("[data-ticket-translate-submit]")
    assert "Choose two different languages." in modal.inner_text() and len(page.sent) == 1
    page.keyboard.press("Escape")
    assert modal.is_hidden()
    assert page.evaluate("document.activeElement.matches('[data-history-menu] summary')")
    assert page.locator("[data-rich-text-content]").inner_text().strip() == "My own text"
