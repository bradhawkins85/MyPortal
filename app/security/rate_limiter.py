from __future__ import annotations

import hashlib
import inspect

import asyncio
import time
from collections import deque
from typing import Awaitable, Callable, Deque, Dict, Iterable

from fastapi import Request
from redis.asyncio import Redis
from redis.exceptions import RedisError
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from app.core.logging import log_warning
from app.security.client_ip import get_client_ip
from app.services import rate_limit_store

# How long to count in this process only after Redis stops answering.
_REDIS_RETRY_SECONDS = 30.0


def _rate_limited_response(
    request: Request, *, detail: str, retry_after: float | None, retry_seconds: int
) -> Response:
    """Tell people in plain words, and scripts in JSON, to slow down.

    The page is self-contained: rendering the portal layout would load the
    user and menu from the database for a request that was just refused.
    """

    headers = {"Retry-After": str(retry_seconds)}
    accept = (request.headers.get("accept") or "").lower()
    wants_page = (
        request.method in {"GET", "HEAD"}
        and "text/html" in accept
        and "application/json" not in accept
        and not request.url.path.startswith("/api/")
    )
    if not wants_page:
        return JSONResponse(
            status_code=429,
            content={"detail": detail, "retry_after": retry_after},
            headers=headers,
        )
    wait = "a second" if retry_seconds <= 1 else f"{retry_seconds} seconds"
    return HTMLResponse(
        status_code=429,
        headers={**headers, "Cache-Control": "no-store"},
        content=(
            '<!doctype html><html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            "<title>Too many requests</title>"
            '<link rel="stylesheet" href="/static/css/app.css"></head>'
            '<body><main class="card card--panel standalone-message">'
            '<h1 class="card__title">Too many pages at once</h1>'
            f"<p>MyPortal has had a lot of requests from you in a short time. Wait {wait}, "
            "then refresh this page. Nothing you saved has been lost.</p>"
            '<p><a class="button" href="">Try again</a></p>'
            "</main></body></html>"
        ),
    )


class SimpleRateLimiter:
    def __init__(
        self,
        limit: int,
        window_seconds: int,
        *,
        redis_client: Redis | None = None,
        namespace: str = "rate-limit",
    ) -> None:
        self.limit = limit
        self.window_seconds = window_seconds
        self._events: Dict[str, Deque[float]] = {}
        self._lock = asyncio.Lock()
        self._redis = redis_client
        self._namespace = namespace
        self._redis_retry_at = 0.0
        self._next_sweep = time.monotonic() + window_seconds

    def _forget_idle_keys(self, now: float) -> None:
        """Drop visitors with nothing inside the window, once per window."""
        if now < self._next_sweep:
            return
        self._next_sweep = now + self.window_seconds
        self._events = {
            key: bucket
            for key, bucket in self._events.items()
            if bucket and now - bucket[-1] <= self.window_seconds
        }

    async def _check_in_memory(self, key: str) -> tuple[bool, float | None]:
        now = time.monotonic()
        async with self._lock:
            self._forget_idle_keys(now)
            bucket = self._events.setdefault(key, deque())
            while bucket and now - bucket[0] > self.window_seconds:
                bucket.popleft()
            if len(bucket) >= self.limit:
                retry_after = self.window_seconds - (now - bucket[0])
                return False, max(retry_after, 0.0)
            bucket.append(now)
            return True, None

    async def check(self, key: str) -> tuple[bool, float | None]:
        if self._redis is not None and time.monotonic() >= self._redis_retry_at:
            namespaced_key = f"{self._namespace}:{key}"
            try:
                return await rate_limit_store.acquire_slot(
                    self._redis,
                    key=namespaced_key,
                    limit=self.limit,
                    window_seconds=self.window_seconds,
                )
            except RedisError as exc:
                # Count locally for a while, then go back to the shared limit.
                self._redis_retry_at = time.monotonic() + _REDIS_RETRY_SECONDS
                log_warning("Redis rate limiter unavailable", error=str(exc))
        return await self._check_in_memory(key)


class EndpointRateLimiter:
    """Rate limiter that supports per-endpoint limits with custom key generation."""

    def __init__(self, *, redis_client: Redis | None = None) -> None:
        self._limiters: Dict[str, SimpleRateLimiter] = {}
        self._path_configs: list[tuple[str, str, SimpleRateLimiter, Callable[[Request], str], bool]] = []
        self._redis = redis_client

    def add_limit(
        self,
        path: str,
        method: str,
        limit: int,
        window_seconds: int,
        key_func: Callable[[Request], str] | None = None,
        prefix: bool = False,
    ) -> None:
        """Add a rate limit for a specific endpoint, or every path under ``path`` when ``prefix``.

        Args:
            path: URL path to rate limit (e.g., "/auth/login")
            method: HTTP method (e.g., "POST")
            limit: Maximum number of requests
            window_seconds: Time window in seconds
            key_func: Function to generate rate limit key from request (defaults to IP-based)
        """
        config_key = f"{method}:{path}"
        if config_key in self._limiters:  # a second limit on the same endpoint (e.g. per link as well as per IP)
            config_key = f"{config_key}#{len(self._path_configs)}"
        limiter = SimpleRateLimiter(
            limit=limit,
            window_seconds=window_seconds,
            redis_client=self._redis,
            namespace=f"endpoint-rate:{config_key}",
        )
        self._limiters[config_key] = limiter

        if key_func is None:
            key_func = self._default_key_func

        self._path_configs.append((path, method.upper(), limiter, key_func, prefix))

    @staticmethod
    def _default_key_func(request: Request) -> str:
        """Extract client IP from request, honouring TRUSTED_PROXIES."""
        return get_client_ip(request, default="anonymous") or "anonymous"

    async def check(self, request: Request) -> tuple[bool, float | None, str | None]:
        """Check if request is allowed by every limit configured for it.

        Returns:
            Tuple of (allowed, retry_after, reason)
        """
        path = request.url.path
        method = request.method.upper()

        for config_path, config_method, limiter, key_func, prefix in self._path_configs:
            matches = path.startswith(config_path) if prefix else path == config_path
            if matches and method == config_method:
                allowed, retry_after = await limiter.check(key_func(request))
                if not allowed:
                    return False, retry_after, f"{method} {path}"

        return True, None, None


def path_segment_key(prefix: str) -> Callable[[Request], str]:
    """A key for the path segment after ``prefix`` (e.g. a booking link's token), hashed so it isn't stored."""

    def key_func(request: Request) -> str:
        segment = request.url.path[len(prefix):].split("/", 1)[0]
        return "segment:" + hashlib.sha256(segment.encode("utf-8")).hexdigest()

    return key_func


class RateLimiterMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        *,
        rate_limiter: SimpleRateLimiter,
        exempt_paths: Iterable[str] | None = None,
        key_func: Callable[[Request], str | Awaitable[str]] | None = None,
    ) -> None:
        self.app = app
        self.rate_limiter = rate_limiter
        self.exempt_paths = tuple(exempt_paths or ())
        self.key_func = key_func or self._default_key_func

    @staticmethod
    def _default_key_func(request: Request) -> str:
        client_ip = get_client_ip(request, default="anonymous")
        return f"ip:{client_ip or 'anonymous'}"

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        path = request.url.path
        if any(path.startswith(prefix) for prefix in self.exempt_paths):
            await self.app(scope, receive, send)
            return

        client_ip = get_client_ip(request, default="anonymous")
        key = self.key_func(request)
        if inspect.isawaitable(key):
            key = await key

        allowed, retry_after = await self.rate_limiter.check(key)
        if not allowed:
            log_warning(
                "Rate limit exceeded",
                client_ip=client_ip,
                path=path,
                retry_after=retry_after,
            )
            response = _rate_limited_response(
                request,
                detail="Rate limit exceeded",
                retry_after=retry_after,
                retry_seconds=int(retry_after or self.rate_limiter.window_seconds),
            )
            await response(scope, receive, send)
            return

        await self.app(scope, receive, send)


class EndpointRateLimiterMiddleware:
    """Middleware for endpoint-specific rate limiting."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        endpoint_limiter: EndpointRateLimiter,
        exempt_paths: Iterable[str] | None = None,
    ) -> None:
        self.app = app
        self.endpoint_limiter = endpoint_limiter
        self.exempt_paths = tuple(exempt_paths or ())

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        path = request.url.path
        if any(path.startswith(prefix) for prefix in self.exempt_paths):
            await self.app(scope, receive, send)
            return

        allowed, retry_after, reason = await self.endpoint_limiter.check(request)
        if not allowed:
            client_ip = get_client_ip(request, default="anonymous")

            log_warning(
                "Endpoint rate limit exceeded",
                client_ip=client_ip,
                endpoint=reason,
                retry_after=retry_after,
            )
            response = _rate_limited_response(
                request,
                detail=f"Rate limit exceeded for {reason}",
                retry_after=retry_after,
                retry_seconds=int(retry_after or 60),
            )
            await response(scope, receive, send)
            return

        await self.app(scope, receive, send)
