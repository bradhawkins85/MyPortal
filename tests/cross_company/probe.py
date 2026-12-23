"""Send every route a request for company B's data as someone from company A.

Run as ``python -m tests.cross_company.probe <persona> <report.json> [1/2]``
against an empty MariaDB database named by the ``DB_*`` variables. The report
lists the routes that showed company B's data or changed it.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

from . import personas
from .database import CANARY, COMPANY_A, COMPANY_B, IN_ADDRESSES, Database

ROOT = Path(__file__).resolve().parents[2]
REQUEST_TIMEOUT = 10
# Leaving, or losing, the session that the rest of the run needs.
_NOT_SENT = {"/auth/logout", "/logout", "/impersonation/exit", "/auth/impersonation/exit"}
_ID_FIELDS = (
    "company_id", "companyId", "asset_id", "asset_ids", "ticket_id", "ticket_ids", "user_id", "staff_id", "role_id",
    "agent_id", "agent_ids", "device_id", "order_id", "quote_id", "invoice_id", "site_id", "policy_id", "script_id",
    "plan_id", "target_company_id", "customer_id", "contact_id", "parent_id", "id", "ids",
)


def _no_side_effects() -> None:
    """Refuse network connections to anything but the database, and new processes."""
    import socket
    import subprocess

    database = (os.environ["DB_HOST"], int(os.environ.get("DB_PORT") or 3306))
    connect = socket.socket.connect

    def guarded(self: socket.socket, address: Any) -> Any:
        if isinstance(address, tuple) and (address[0] not in {database[0], "127.0.0.1", "::1"} or address[1] != database[1]):
            raise ConnectionRefusedError("The probe has no network")
        return connect(self, address)

    def refused(*_args: Any, **_kwargs: Any) -> Any:
        raise PermissionError("The probe starts no processes")

    lookup = socket.getaddrinfo

    def look_up(host: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
        if host not in {database[0], "127.0.0.1", "localhost"}:
            raise socket.gaierror("The probe has no network")
        return lookup(host, port, *args, **kwargs)

    socket.socket.connect = guarded  # type: ignore[method-assign]
    socket.getaddrinfo = look_up  # type: ignore[assignment]
    subprocess.Popen.__init__ = refused  # type: ignore[method-assign]


def routes(app: Any) -> list[tuple[str, str, Any]]:
    """One entry per method and address: the first route wins, as it does in the app."""
    found: dict[tuple[str, str], Any] = {}
    for method, path, route in _routes(app.routes):
        found.setdefault((path, method), route)
    return [(method, path, route) for (path, method), route in sorted(found.items(), key=lambda item: item[0])]


def _routes(items: Any, prefix: str = "") -> list[tuple[str, str, Any]]:
    """Every ``(method, path, route)`` of the app, feature packs included."""
    from fastapi.routing import APIRoute

    found = []
    for item in items:
        nested = getattr(item, "original_router", None)
        if nested is not None:
            found += _routes(nested.routes, prefix + item.include_context.prefix)
        elif isinstance(item, APIRoute):
            found += [(method, prefix + item.path, item) for method in sorted(item.methods - {"HEAD", "OPTIONS"})]
    return found


def _is_company(name: str) -> bool:
    return "company" in name.lower() and not name.lower().endswith("ids")


def _fill_path(path: str, company: int) -> str:
    """Put company B's number, or its row's text form, in every path parameter but the company's."""

    def value(match: re.Match[str]) -> str:
        name = match[1].lower()
        if name not in IN_ADDRESSES and not name.endswith("_id") and any(word in name for word in ("slug", "token", "uid", "uuid", "guid", "hash")):
            return f"{COMPANY_B}-{name}"
        return str(company if _is_company(name) else COMPANY_B)

    return re.sub(r"\{(\w+)(?::\w+)?\}", value, path)


def _query(route: Any, company: int) -> dict[str, Any]:
    values: dict[str, Any] = {}

    def add(dependant: Any) -> None:
        for field in dependant.query_params:
            name = field.alias
            if name.lower().endswith(("_id", "_ids", "id")):
                values[name] = company if _is_company(name) else COMPANY_B
            elif field.required if hasattr(field, "required") else field.field_info.is_required():
                values[name] = "probe"
        for child in dependant.dependencies:
            add(child)

    add(route.dependant)
    # Pages that read the address themselves instead of declaring parameters.
    return {"company_id": company, "companyId": company, **values}


def _json_body(route: Any, company: int) -> Any:
    from pydantic import TypeAdapter

    field = route.body_field
    if field is None:
        return None
    try:
        schema = TypeAdapter(field.field_info.annotation).json_schema()
    except Exception:  # noqa: BLE001 - a body that is not JSON
        return {}
    return _for_company(_example(schema, schema.get("$defs", {}), "", 0), company)


def _for_company(value: Any, company: int) -> Any:
    if isinstance(value, dict):
        return {
            key: type(item)(company) if _is_company(key) and str(item) == str(COMPANY_B) else _for_company(item, company)
            for key, item in value.items()
        }
    return [_for_company(item, company) for item in value] if isinstance(value, list) else value


def _example(schema: dict[str, Any], defs: dict[str, Any], name: str, depth: int) -> Any:
    """The smallest value a schema accepts, with company B's number for every id."""
    if "$ref" in schema:
        return _example(defs.get(schema["$ref"].rsplit("/", 1)[-1], {}), defs, name, depth)
    if "const" in schema:
        return schema["const"]
    if schema.get("enum"):
        return schema["enum"][0]
    options = [item for item in schema.get("anyOf") or schema.get("oneOf") or schema.get("allOf") or [] if item.get("type") != "null"]
    if options:
        return _example({**options[0], **{k: v for k, v in schema.items() if k not in {"anyOf", "oneOf", "allOf"}}}, defs, name, depth)
    kind = schema.get("type")
    identifier = name.lower().endswith(("id", "ids"))
    if kind == "object" or "properties" in schema:
        required = set(schema.get("required") or [])
        return {
            key: _example(value, defs, key, depth + 1)
            for key, value in (schema.get("properties") or {}).items()
            if depth < 4 and (key in required or key.lower().endswith(("_id", "_ids")) or depth == 0 and key in {"name", "title", "notes"})
        }
    if kind == "array":
        item = _example(schema.get("items") or {}, defs, name, depth + 1)
        return [item] if identifier or schema.get("minItems") else []
    if kind in {"integer", "number"}:
        return COMPANY_B if identifier else max(1, int(schema.get("minimum") or schema.get("exclusiveMinimum") or 1))
    if kind == "boolean":
        return True
    if schema.get("format") == "date-time":
        return "2027-01-01T09:00:00Z"
    if schema.get("format") == "date" or name.lower().endswith("_date"):
        return "2027-01-01"
    choices = re.fullmatch(r"\^\(([\w|-]+)\)\$", str(schema.get("pattern") or ""))
    if choices:
        return choices[1].split("|")[0]
    if identifier:
        return str(COMPANY_B).ljust(int(schema.get("minLength") or 0), "0")
    if "email" in name.lower() or schema.get("format") == "email":
        return "probe@company-a.example"
    return "probe".ljust(int(schema.get("minLength") or 0), "x")


def _form(route: Any, company: int) -> tuple[dict[str, Any], dict[str, Any]]:
    """The fields and files a form route declares, plus the usual ids for one that declares none."""
    from fastapi import params
    from pydantic import TypeAdapter

    fields: dict[str, Any] = {
        **{field: company if _is_company(field) else COMPANY_B for field in _ID_FIELDS},
        "name": "probe", "title": "probe", "description": "probe", "status": "active", "action": "delete",
        "phone": "0400000000",
    }
    files: dict[str, Any] = {}

    def add(dependant: Any) -> None:
        for field in dependant.body_params:
            if isinstance(field.field_info, params.File):
                files[field.alias] = ("probe.txt", b"probe", "text/plain")
                continue
            try:
                schema = TypeAdapter(field.field_info.annotation).json_schema()
            except Exception:  # noqa: BLE001 - a type with no plain form
                continue
            fields[field.alias] = _for_company(_example(schema, schema.get("$defs", {}), field.alias, 1), company)
            if _is_company(field.alias):
                fields[field.alias] = company
        for child in dependant.dependencies:
            add(child)

    add(route.dependant)
    return {key: value if isinstance(value, list) else str(value) for key, value in fields.items()}, files


class Probe:
    def __init__(self, persona: str, database: Database) -> None:
        self.persona = persona
        self.database = database
        self.cookies: dict[str, str] = {}
        self.headers: dict[str, str] = {}
        self.user_id: int | None = None
        self.shown: dict[str, list[str]] = {}
        self.changed: dict[str, list[str]] = {}
        self.statuses: dict[str, int] = {}
        self.errors: list[str] = []
        self.crash = ""
        self.own: set[str] = set()

    def note_crash(self, message: Any) -> None:
        exception = message.record["exception"]
        if exception is not None and exception.value is not None:
            self.crash = f"{type(exception.value).__name__}: {str(exception.value)[:300]}"

    async def sign_in(self) -> None:
        if self.persona == personas.API_KEY:
            from app.repositories import api_keys

            key, _row = await api_keys.create_api_key(
                description="Probe", expiry_date=None, allowed_company_ids=[COMPANY_A]
            )
            self.headers = {"x-api-key": key}
            return
        from starlette.requests import Request

        from app.core.config import get_settings
        from app.security.session import session_manager

        if self.user_id is None:
            self.user_id = personas.add_user(self.database, self.persona)
        request = Request({
            "type": "http", "method": "GET", "path": "/", "query_string": b"", "headers": [],
            "client": ("127.0.0.1", 1), "server": ("testserver", 80), "scheme": "http",
        })
        session = await session_manager.create_session(self.user_id, request, active_company_id=COMPANY_A)
        name = get_settings().session_cookie_name
        self.cookies = {name: session.session_token, f"{name}_csrf": session.csrf_token}
        self.headers = {"x-csrf-token": session.csrf_token}

    async def run(self, app: Any, *, writes: bool, part: int, parts: int) -> None:
        import httpx

        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False, client=("127.0.0.1", 1))
        await self.sign_in()
        self.database.execute("DELETE FROM _probe_writes")
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            for method, path, route in routes(app)[part - 1 :: parts]:
                if path in _NOT_SENT or method != "GET" and not writes:
                    continue
                # Ask for company B outright, then for B's records as if they were company A's.
                for company in (COMPANY_B, COMPANY_A):
                    await self._send(client, method, path, route, company)

    async def _send(self, client: Any, method: str, path: str, route: Any, company: int) -> None:
        name = f"{method} {path}"
        accept = "application/json" if "/api/" in path or method != "GET" else "text/html"
        request: dict[str, Any] = {
            "params": _query(route, company), "headers": {**self.headers, "accept": accept}, "cookies": self.cookies,
        }
        if method != "GET":
            if route.body_field is not None and type(route.body_field.field_info).__name__ == "Body":
                request["json"] = _json_body(route, company)
            else:
                request["data"], files = _form(route, company)
                if files:
                    request["files"] = files
        for attempt in range(2):
            try:
                response = await asyncio.wait_for(client.request(method, _fill_path(path, company), **request), REQUEST_TIMEOUT)
            except (TimeoutError, asyncio.TimeoutError):
                self.errors.append(f"{name}: no answer")
                return
            except Exception as exc:  # noqa: BLE001 - reported, and the run goes on
                self.errors.append(f"{name}: {type(exc).__name__}: {str(exc)[:200]}")
                return
            lost = self.user_id is not None and (
                response.status_code == 401 or response.headers.get("location", "").startswith("/login")
            )
            if not lost or attempt:
                break
            # An earlier request, such as changing a password, ended the session.
            await self.sign_in()
            request["headers"] = {**self.headers, "accept": accept}
            request["cookies"] = self.cookies
        self.statuses[str(response.status_code)] = self.statuses.get(str(response.status_code), 0) + 1
        if response.status_code >= 500 and response.status_code != 503:
            self.errors.append(f"{name}: {response.status_code} {self.crash}")
        self.crash = ""
        if "acompany-" in response.text:
            self.own.add(name)
        found = sorted(set(re.findall(rf"{CANARY}-[a-z0-9_-]+", response.text.lower())))
        if found:
            self.shown[name] = sorted({*self.shown.get(name, []), *found})[:12]
        changes = self.database.changes()
        if changes:
            self.changed[name] = sorted({*self.changed.get(name, []), *changes})


async def _load_app() -> Any:
    from app.core.config import get_settings
    from app.core.database import db
    from app.core.features import FeatureRegistry, discover_builtin_feature_pack_slugs

    settings = get_settings()
    settings.honeypot_enabled = False

    async def no_jobs(self: Any, state: Any) -> None:
        return None

    FeatureRegistry._start_background_jobs = no_jobs  # type: ignore[method-assign]

    from app import main
    from app.security import rate_limiter
    from app.services import background

    async def unlimited(self: Any, *_args: Any) -> Any:
        return (True, None) if isinstance(self, rate_limiter.SimpleRateLimiter) else (True, None, None)

    rate_limiter.SimpleRateLimiter.check = unlimited  # type: ignore[method-assign]
    rate_limiter.EndpointRateLimiter.check = unlimited  # type: ignore[method-assign]
    background.queue_background_task = lambda *_args, **_kwargs: "not-run"  # type: ignore[assignment]
    await db.connect()
    from app.services import modules

    await modules.ensure_default_modules()
    await main.feature_registry.load_many(discover_builtin_feature_pack_slugs())
    return main.app


async def _main(persona: str, report: Path, part: int = 1, parts: int = 1) -> None:
    from loguru import logger

    logger.remove()
    started = time.time()
    connection = {
        "host": os.environ["DB_HOST"], "port": int(os.environ.get("DB_PORT") or 3306), "user": os.environ["DB_USER"],
        "password": os.environ["DB_PASSWORD"], "database": os.environ["DB_NAME"], "charset": "utf8mb4",
    }
    database = Database(**connection)
    problems = [] if database.prepared else database.prepare()
    _no_side_effects()
    app = await _load_app()
    database.execute("UPDATE integration_modules SET enabled = 1")
    logger.remove()
    probe = Probe(persona, database)
    logger.add(probe.note_crash, level="ERROR", format="{message}")
    await probe.run(app, writes=persona != personas.SUPER_ADMIN, part=part, parts=parts)
    report.write_text(json.dumps({
        "persona": persona,
        "routes": len(routes(app)),
        "tables": len(database.columns),
        "unfilled": problems,
        "statuses": probe.statuses,
        "own": sorted(probe.own),
        "shown": probe.shown,
        "changed": probe.changed,
        "errors": probe.errors,
        "seconds": round(time.time() - started, 1),
    }, indent=1))


if __name__ == "__main__":
    asyncio.run(_main(sys.argv[1], Path(sys.argv[2]), *(int(n) for n in (sys.argv[3] if len(sys.argv) > 3 else "1/1").split("/"))))
    os._exit(0)  # Tasks the app started must not keep the run open.
