"""Count what each request asks of the database, to point out expensive pages."""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass


@dataclass(slots=True)
class RequestStats:
    queries: int = 0
    database_seconds: float = 0.0


_current: ContextVar[RequestStats | None] = ContextVar("request_stats", default=None)


def begin() -> RequestStats:
    """Start counting for the current request."""
    stats = RequestStats()
    _current.set(stats)
    return stats


def record_query(seconds: float) -> None:
    stats = _current.get()
    if stats is not None:
        stats.queries += 1
        stats.database_seconds += seconds
