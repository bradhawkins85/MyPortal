"""Injected HTML must not be able to run scripts, and the portal's own pages must."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient

from app import main
from app.security.csp_nonce import TemplateNonce, get_nonce
from app.security.security_headers import SecurityHeadersMiddleware

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = sorted((ROOT / "app" / "templates").rglob("*.html"))
PAGE_SCRIPTS = sorted(
    path for path in (ROOT / "app" / "static" / "js").glob("*.js") if "swagger" not in path.name
)
PYTHON = sorted((ROOT / "app").rglob("*.py")) + sorted((ROOT / "plugins").rglob("*.py"))

SCRIPT_TAG = re.compile(r"<script\b([^>]*)>", re.IGNORECASE)
HANDLER = re.compile(
    r"""\son(?:click|change|submit|input|load|error|key\w+|focus\w*|blur|toggle|mouse\w+|pointer\w+"""
    r"""|touch\w+|drag\w*|drop|paste|cancel|close|reset|select|scroll|animation\w+)\s*=\s*\\?["'][^"']""",
    re.IGNORECASE,
)


def _is_data(attributes: str) -> bool:
    return "json" in attributes or "text/template" in attributes


def _names(paths):
    return [str(path.relative_to(ROOT)) for path in paths]


@pytest.mark.parametrize("path", TEMPLATES, ids=_names(TEMPLATES))
def test_templates_only_use_scripts_the_policy_allows(path):
    text = path.read_text(encoding="utf-8")
    assert not HANDLER.search(text), "use the data attributes in static/js/page_actions.js"
    assert "javascript:" not in text
    for match in SCRIPT_TAG.finditer(text):
        attributes = match[1]
        if "src=" not in attributes and not _is_data(attributes):
            assert 'nonce="{{ csp_nonce }}"' in attributes, match[0]


def test_code_does_not_write_inline_handlers():
    for path in PAGE_SCRIPTS + PYTHON:
        text = path.read_text(encoding="utf-8")
        found = HANDLER.search(text)
        assert not found, f"{path.relative_to(ROOT)}: {found[0]}"


def test_every_named_action_is_registered():
    """A misspelt name would leave a button that does nothing."""
    for path in TEMPLATES:
        text = path.read_text(encoding="utf-8")
        used = set(re.findall(r'data-(?:change-)?action="([A-Za-z]\w+)"', text))
        for name in re.findall(r"static_url\('/static/js/([\w-]+\.js)'\)", text):
            text += (ROOT / "app" / "static" / "js" / name).read_text(encoding="utf-8")
        if not used or "pageActions.register" not in text:
            used = {name for name in used if re.search(rf"function {name}\b", text)}
            assert not used, f"{path.relative_to(ROOT)}: {used}"
            continue
        registered = " ".join(re.findall(r"pageActions\.register\(\{(.*?)\}\);", text, re.DOTALL))
        for name in used:
            assert re.search(rf"\b{name}\b", registered), f"{path.relative_to(ROOT)}: {name}"


def _directive(response, name):
    policy = response.headers["Content-Security-Policy"]
    return next(part for part in policy.split("; ") if part.startswith(f"{name} "))


def test_each_response_has_its_own_nonce():
    app = FastAPI()
    app.add_middleware(SecurityHeadersMiddleware)

    @app.get("/page")
    async def page():
        return HTMLResponse(f'<script nonce="{TemplateNonce()}">1</script>')

    @app.get("/sync")
    def sync_page():
        return HTMLResponse(f'<script nonce="{get_nonce()}">1</script>')

    client = TestClient(app)
    seen = set()
    for path in ("/page", "/page", "/sync"):
        response = client.get(path)
        nonce = re.search(r'nonce="([^"]+)"', response.text)[1]
        assert len(nonce) >= 22
        assert f"'nonce-{nonce}'" in _directive(response, "script-src")
        seen.add(nonce)
    assert len(seen) == 3
    assert get_nonce() == ""


def test_injected_scripts_are_not_allowed():
    app = FastAPI()
    app.add_middleware(SecurityHeadersMiddleware)
    directive = _directive(TestClient(app).get("/missing"), "script-src")
    assert "'unsafe-inline'" not in directive
    assert "'unsafe-eval'" not in directive


def test_templates_can_read_the_nonce():
    assert isinstance(main.templates.env.globals["csp_nonce"], TemplateNonce)
