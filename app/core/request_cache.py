"""Remember repeated reads for the length of one page load.

Building a page asks for the same few records many times: the signed-in user,
their memberships, integration modules. Functions marked with
:func:`cached_per_request` answer the repeats from memory.

Access decisions depend on these records, so the cache is deliberately narrow:

* it exists only while a ``GET`` or ``HEAD`` request is being handled, and is
  never shared between requests;
* any write through :class:`app.core.database.Database` in that request empties
  it;
* entries expire after a few seconds, so long polls and streams still see
  changes made elsewhere;
* callers get their own copy, so changing a result cannot affect the next one.
"""

from __future__ import annotations

import copy
import functools
import time
from collections.abc import Awaitable, Callable, Hashable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, ParamSpec, TypeVar

from starlette.types import ASGIApp, Receive, Scope, Send

P = ParamSpec("P")
T = TypeVar("T")

MAX_AGE_SECONDS = 3.0


class _Cache:
    __slots__ = ("entries", "generation", "open")

    def __init__(self) -> None:
        self.entries: dict[Hashable, tuple[float, Any]] = {}
        # Counts writes, so a read that overlapped one is not remembered.
        self.generation = 0
        # Tasks started by a request keep its context after it ends.
        self.open = True


_current: ContextVar[_Cache | None] = ContextVar("request_cache", default=None)
_single_query: ContextVar[bool] = ContextVar("request_cache_single_query", default=False)


def clear() -> None:
    """Forget everything read so far in this request."""
    cache = _current.get()
    if cache is not None:
        cache.entries.clear()
        cache.generation += 1


@contextmanager
def single_query() -> Iterator[None]:
    """Mark a connection borrowed for one of the database helpers' own queries.

    Those clear the cache themselves when they write.
    """
    token = _single_query.set(True)
    try:
        yield
    finally:
        _single_query.reset(token)


def clear_after_borrow() -> None:
    """Forget earlier reads once a caller has finished with its own connection."""
    if not _single_query.get():
        clear()


def cleared_after(func: Callable[P, Awaitable[T]]) -> Callable[P, Awaitable[T]]:
    """Forget earlier reads once ``func``, a write, has finished or failed."""

    @functools.wraps(func)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> T:
        try:
            return await func(*args, **kwargs)
        finally:
            clear()

    return wrapper


def cached_per_request(func: Callable[P, Awaitable[T]]) -> Callable[P, Awaitable[T]]:
    """Reuse ``func``'s result for the same arguments within one request."""

    @functools.wraps(func)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> T:
        cache = _current.get()
        if cache is None or not cache.open:
            return await func(*args, **kwargs)
        key = (func, args, tuple(sorted(kwargs.items())))
        entry = cache.entries.get(key)
        if entry is not None and time.monotonic() - entry[0] < MAX_AGE_SECONDS:
            return copy.deepcopy(entry[1])
        generation = cache.generation
        started = time.monotonic()
        result = await func(*args, **kwargs)
        if generation == cache.generation:
            cache.entries[key] = (started, copy.deepcopy(result))
        return result

    return wrapper


class RequestCacheMiddleware:
    """Give each page load its own cache."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("method") not in {"GET", "HEAD"}:
            await self.app(scope, receive, send)
            return
        cache = _Cache()
        token = _current.set(cache)
        try:
            await self.app(scope, receive, send)
        finally:
            cache.open = False
            cache.entries.clear()
            _current.reset(token)
