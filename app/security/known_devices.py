"""A signed cookie naming the accounts that have signed in from this browser.

Failed sign-ins are counted per account, so anyone who knows an email address
could keep its owner locked out. A browser holding this cookie for an account
is counted separately, which leaves the owner able to sign in while a stranger
is guessing. The cookie proves nothing else: it never replaces a password or a
second factor, and a stolen one only buys its own limited set of guesses.
"""

from __future__ import annotations

import hashlib
import secrets
from typing import Any

from itsdangerous import BadSignature, URLSafeTimedSerializer
from starlette.requests import Request

from app.core.config import get_settings

COOKIE_NAME = "myportal_known_device"
MAX_AGE_SECONDS = 180 * 24 * 60 * 60
_MAX_ACCOUNTS = 5


def _serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_settings().secret_key, salt="known-device")


def _account(email: str) -> str:
    return hashlib.sha256(str(email or "").strip().lower().encode("utf-8")).hexdigest()[:32]


def _load(request: Request) -> dict[str, Any]:
    raw = request.cookies.get(COOKIE_NAME)
    if raw:
        try:
            return _serializer().loads(raw, max_age=MAX_AGE_SECONDS)
        except BadSignature:
            pass
    return {"device": secrets.token_urlsafe(16), "accounts": []}


def counter_for(request: Request, email: str) -> str | None:
    """Return this browser's own failure counter for ``email``, if it is known."""
    known = _load(request)
    account = _account(email)
    return f"device:{known['device']}:{account}" if account in known["accounts"] else None


def remember(request: Request, email: str) -> str:
    """Return the cookie value to set once ``email`` has signed in here."""
    known = _load(request)
    account = _account(email)
    accounts = [account, *(item for item in known["accounts"] if item != account)]
    return _serializer().dumps({"device": known["device"], "accounts": accounts[:_MAX_ACCOUNTS]})
