from __future__ import annotations

from importlib import import_module
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

# IDs of the automations whose actions led to the event being handled, so an
# automation that updates a ticket can start other automations without ever
# re-triggering itself (directly or via another automation) in an endless loop.
automation_chain: ContextVar[tuple[int, ...]] = ContextVar("automation_chain", default=())


@contextmanager
def continue_chain(automation_ids: Iterable[int]) -> Iterator[None]:
    """Carry on a chain that was saved with work finished later, such as a queued webhook."""

    token = automation_chain.set(tuple(int(automation_id) for automation_id in automation_ids))
    try:
        yield
    finally:
        automation_chain.reset(token)

AutomationEventHandler = Callable[
    [str, Mapping[str, Any] | None],
    Awaitable[list[dict[str, Any]]],
]

_event_handler: AutomationEventHandler | None = None


def register_event_handler(handler: AutomationEventHandler) -> None:
    global _event_handler
    _event_handler = handler


async def handle_event(
    event_name: str,
    context: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    handler = _event_handler
    if handler is None:
        automations_service = import_module("app.services.automations")
        handler = automations_service.handle_event
        register_event_handler(handler)
    return await handler(event_name, context)


async def record_event_not_sent(event_name: str, ticket_id: int, reason: str) -> None:
    automations_service = import_module("app.services.automations")
    await automations_service.record_event_not_sent(event_name, ticket_id, reason)
