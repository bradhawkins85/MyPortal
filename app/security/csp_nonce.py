"""The one-time value that lets a page's own inline scripts run.

Every response gets a new random nonce in its content security policy, and
templates mark their scripts with ``nonce="{{ csp_nonce }}"``. A script that an
attacker manages to inject does not know the value, so browsers refuse it.
"""

from __future__ import annotations

import secrets
from contextvars import ContextVar, Token

_nonce: ContextVar[str] = ContextVar("csp_nonce", default="")


def start_nonce() -> Token[str]:
    """Create the nonce for the current request."""
    return _nonce.set(secrets.token_urlsafe(18))


def end_nonce(token: Token[str]) -> None:
    _nonce.reset(token)


def get_nonce() -> str:
    """Return the current request's nonce, or an empty string outside one."""
    return _nonce.get()


class TemplateNonce:
    """Template global that prints the nonce of the request being answered."""

    def __str__(self) -> str:
        return get_nonce()

    __html__ = __str__
