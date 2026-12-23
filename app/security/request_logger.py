from __future__ import annotations

import re
import time
from typing import Iterable
from uuid import uuid4

from fastapi import Request
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.logging import (
    TRAY_HEARTBEAT_PATH,
    log_debug,
    log_error,
    log_info,
    log_warning,
    reset_request_context,
    set_request_context,
)
from app.core import request_stats
from app.core.config import get_settings
from app.core.log_redaction import redact_headers
from app.security.client_ip import get_client_ip


_SAFE_REQUEST_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}")


def resolve_request_id(header_value: str | None) -> str:
    """Return the caller's ``X-Request-ID`` when it is a plain token, else a new id.

    The id is written into every log line for the request, including the
    lines Fail2ban reads. Spaces, ``|`` or other punctuation from a client
    could forge extra log columns and get a different address banned.
    """

    candidate = (header_value or "").strip()
    if _SAFE_REQUEST_ID.fullmatch(candidate):
        return candidate
    return str(uuid4())


class RequestLoggingMiddleware:
    """Middleware to log all HTTP requests and responses."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        exempt_paths: Iterable[str] | None = None,
    ) -> None:
        self.app = app
        self.exempt_paths = tuple(exempt_paths or ())

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope)
        path = request.url.path
        request_id = resolve_request_id(request.headers.get("x-request-id"))
        request.state.request_id = request_id
        status_code = 500

        async def send_with_request_id(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message["status"])
                MutableHeaders(scope=message)["X-Request-ID"] = request_id
            await send(message)

        # Skip logging for exempt paths (e.g., static files) but still bind the
        # request id into the response so callers can correlate any errors.
        if any(path.startswith(prefix) for prefix in self.exempt_paths):
            tokens = set_request_context(request_id=request_id, route=path)
            try:
                await self.app(scope, receive, send_with_request_id)
            finally:
                reset_request_context(tokens)
            return

        # Get client IP in a proxy-aware way that honours TRUSTED_PROXIES.
        client_ip = get_client_ip(request, default="unknown")

        # Bind contextvars so every log line emitted while processing this
        # request is automatically tagged with request_id, route and IP.
        tokens = set_request_context(
            request_id=request_id,
            route=path,
            client_ip=client_ip,
        )

        # Log incoming request
        # Log incoming request with redacted headers to avoid leaking
        # Authorization/Cookie/X-API-Key values into log aggregation systems.
        start_time = time.time()
        stats = request_stats.begin()
        log_debug(
            "Incoming request",
            method=request.method,
            user_agent=request.headers.get("user-agent", "unknown"),
            headers=redact_headers(dict(request.headers)),
        )

        # Process request
        try:
            await self.app(scope, receive, send_with_request_id)
        except Exception as exc:  # pragma: no cover - defensive logging
            duration = time.time() - start_time
            log_error(
                "Request raised unhandled exception",
                exc=exc,
                event="request.unhandled_exception",
                method=request.method,
                duration_ms=round(duration * 1000, 2),
            )
            reset_request_context(tokens)
            raise

        # Calculate request duration
        duration = time.time() - start_time

        # Log response
        if path == TRAY_HEARTBEAT_PATH and status_code < 500:
            log_function = log_debug
        else:
            log_function = log_error if status_code >= 500 else log_info
        message = (
            "Request completed with server error"
            if status_code >= 500
            else "Request completed"
        )

        log_function(
            message,
            method=request.method,
            status_code=status_code,
            duration_ms=round(duration * 1000, 2),
        )

        settings = get_settings()
        database_ms = stats.database_seconds * 1000
        if (0 < settings.slow_request_queries <= stats.queries) or (
            0 < settings.slow_request_database_ms <= database_ms
        ):
            log_warning(
                "Request used the database heavily",
                event="request.database_heavy",
                method=request.method,
                queries=stats.queries,
                database_ms=round(database_ms, 2),
                duration_ms=round(duration * 1000, 2),
            )

        reset_request_context(tokens)
