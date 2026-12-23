"""No address may be hidden by a more general one that is registered first.

``/api/tickets/{ticket_id}`` also matches ``/api/tickets/labour-types``, so the
fixed address has to come first or it can never be reached.
"""

from __future__ import annotations

import importlib
import re
from pathlib import Path

from starlette.routing import compile_path

from tests.cross_company.probe import _routes

FEATURES = Path(__file__).resolve().parents[1] / "app" / "features"
_PARAMETER = re.compile(r"\{[^}]+\}")


def _hidden(routes: list[tuple[str, str]]) -> list[str]:
    hidden = []
    patterns = {path: compile_path(path)[0] for _, path in routes}
    fixed_length = {path: len(_PARAMETER.sub("", path)) for path in patterns}
    for index, (method, path) in enumerate(routes):
        address = _PARAMETER.sub("7", path)
        hidden += [
            f"{method} {path} is caught by {earlier}"
            for earlier_method, earlier in routes[:index]
            if earlier_method == method
            and fixed_length[earlier] < fixed_length[path]
            and patterns[earlier].match(address)
        ]
    return hidden


def test_the_check_finds_a_hidden_address() -> None:
    routes = [("GET", "/tickets/{ticket_id}"), ("GET", "/tickets/types"), ("POST", "/tickets/types")]

    assert _hidden(routes) == ["GET /tickets/types is caught by /tickets/{ticket_id}"]
    assert _hidden(routes[::-1]) == []
    assert _hidden([("GET", "/tickets/{ticket_id:int}"), ("GET", "/tickets/types")]) == []


def test_every_address_can_be_reached() -> None:
    from app.main import app

    routers = [app]
    for folder in sorted(FEATURES.iterdir()):
        if (folder / "__init__.py").is_file():
            routers += importlib.import_module(f"app.features.{folder.name}").PACK.routers
    routes = [(method, path) for router in routers for method, path, _ in _routes(router.routes)]

    assert len(routes) > 1500
    assert _hidden(routes) == []
