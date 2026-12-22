"""Limits how many AI requests run at once, and lets people go first.

An AI server slows down for everyone when it is sent too much work, and
background jobs such as summaries arrive in bursts. Requests a person is waiting
for go to the front of the queue, and background work always leaves one place
free for them.
"""

from __future__ import annotations

import asyncio
import os
import weakref
from collections import deque
from contextlib import asynccontextmanager
from typing import AsyncIterator

DEFAULT_LIMIT = 4


class _Queue:
    def __init__(self) -> None:
        self.running = 0
        self.people: deque[asyncio.Future[None]] = deque()
        self.background: deque[asyncio.Future[None]] = deque()

    def has_room(self, limit: int, interactive: bool) -> bool:
        return self.running < (limit if interactive or limit == 1 else limit - 1)

    def start_next(self, limit: int) -> None:
        for waiting, interactive in ((self.people, True), (self.background, False)):
            while waiting and self.has_room(limit, interactive):
                place = waiting.popleft()
                if not place.done():
                    self.running += 1
                    place.set_result(None)


# One queue per event loop: a future belongs to the loop that made it.
_queues: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _Queue]" = weakref.WeakKeyDictionary()


def limit() -> int:
    """Requests allowed at once in this process; 0 means no limit."""

    try:
        return max(0, int(os.getenv("LLM_MAX_CONCURRENT", "").strip()))
    except ValueError:
        return DEFAULT_LIMIT


@asynccontextmanager
async def place(*, interactive: bool) -> AsyncIterator[None]:
    """Wait for a turn, hold it for the request, then hand it on."""

    allowed = limit()
    if not allowed:
        yield
        return
    queue = _queues.setdefault(asyncio.get_running_loop(), _Queue())
    waiting = queue.people if interactive else queue.background
    if queue.has_room(allowed, interactive) and not waiting:
        queue.running += 1
    else:
        turn: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        waiting.append(turn)
        try:
            await turn
        except asyncio.CancelledError:
            if turn.done() and not turn.cancelled():
                # The turn arrived as the caller gave up, so pass it on.
                queue.running -= 1
                queue.start_next(allowed)
            raise
    try:
        yield
    finally:
        queue.running -= 1
        queue.start_next(allowed)
