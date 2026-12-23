from pathlib import Path

from app.api.routes import agent, portal_search
from app.main import app

BASE_TEMPLATE = Path("app/templates/base.html")
FIND_ANYTHING = Path("app/templates/partials/find_anything.html")


def test_the_search_page_is_gone_and_nothing_links_to_it():
    paths = {getattr(route, "path", None) for route in app.routes}

    assert "/search" not in paths
    assert not Path("app/templates/search.html").exists()
    for template in (BASE_TEMPLATE, FIND_ANYTHING):
        assert 'href="/search' not in template.read_text(encoding="utf-8")


def test_the_phone_number_lookup_and_background_apis_stay():
    paths = {getattr(route, "path", None) for route in app.routes}

    assert "/search/" in paths
    assert "/api/search/quick" in {route.path for route in portal_search.router.routes}
    assert "/api/agent/query" in {route.path for route in agent.router.routes}


def test_dashboard_link_is_available_to_every_authenticated_user():
    template = BASE_TEMPLATE.read_text(encoding="utf-8")

    assert "{% set can_access_dashboard = has_authenticated_user %}" in template
