"""The hidden sidebar link lures crawling bots into an instant Fail2ban ban."""

import pytest
from fastapi.testclient import TestClient
from starlette.routing import Match

from app import main as main_module
from app.main import app
from app.security.honeypot import HIDDEN_LINK_TRAP_PATH, match_trap_rule

LINK = f'<a href="{HIDDEN_LINK_TRAP_PATH}" rel="nofollow" tabindex="-1">'


@pytest.fixture
def client(monkeypatch):
    async def no_session(request):
        return None

    async def existing_user_count():
        return 1

    monkeypatch.setattr(main_module.session_manager, "load_session", no_session)
    monkeypatch.setattr(main_module.user_repo, "count_users", existing_user_count)
    return TestClient(app)


@pytest.mark.parametrize("path", ["/login", "/legal/privacy", "/legal"])
def test_anonymous_pages_carry_hidden_trap_link(client, path):
    response = client.get(path)

    assert response.status_code == 200
    assert LINK in response.text
    assert '<li class="menu__item menu__item--trap" aria-hidden="true">' in response.text


def test_trap_link_omitted_when_honeypot_disabled(client, monkeypatch):
    monkeypatch.setitem(main_module.templates.env.globals, "honeypot_link_path", None)

    response = client.get("/login")

    assert response.status_code == 200
    assert HIDDEN_LINK_TRAP_PATH not in response.text


def test_trap_path_is_never_served_by_a_route():
    scope = {"type": "http", "path": HIDDEN_LINK_TRAP_PATH, "method": "GET", "root_path": ""}
    for route in app.router.routes:
        match, _ = route.matches(dict(scope))
        assert match == Match.NONE, f"{route!r} serves the honeypot trap path"


def test_trap_path_matches_hidden_link_rule():
    assert match_trap_rule(HIDDEN_LINK_TRAP_PATH) == "hidden_link"
    assert match_trap_rule("/portal-admin") is None
    assert match_trap_rule("/portal-admin/legacy-login-help") is None


def test_hidden_link_is_styled_off_screen():
    from pathlib import Path

    css = (Path(__file__).resolve().parents[1] / "app" / "static" / "css" / "app.css").read_text()
    rule = css.split(".menu__item--trap {", 1)[1].split("}", 1)[0]
    assert "left: -10000px" in rule
    assert "pointer-events: none" in rule
