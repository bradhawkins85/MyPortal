"""Ask the signed-in person to prove who they are before a risky action.

RMM can run code on every managed device, so a stolen session on its own must
not be enough to do it. Someone running an ad hoc command, opening live tools or
changing several devices at once confirms with a passkey, or with a code from
their authenticator app. The confirmation belongs to their session and lasts
:data:`CONFIRMATION_LIFETIME`.

``RMM_REQUIRE_CONFIRMATION=false`` turns the check off.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from fastapi import HTTPException, Request, status

from app.core.config import get_settings
from app.security.session import SessionData, ensure_datetime, session_manager

CONFIRMATION_LIFETIME = timedelta(minutes=15)
CONFIRMATION_HEADER = "X-MyPortal-Confirmation-Required"
CONFIRMATION_PAGE_PATH = "/security/confirm"


class ConfirmationRequired(HTTPException):
    """The action was refused until the person confirms who they are."""

    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Confirm it's you, then try again.",
            headers={CONFIRMATION_HEADER: "true"},
        )


def is_enabled() -> bool:
    return bool(getattr(get_settings(), "rmm_require_confirmation", True))


def confirmed_until(session: SessionData) -> datetime | None:
    """Return when the session's confirmation runs out, or ``None`` without a current one."""
    confirmed_at = getattr(session, "confirmed_at", None)
    if confirmed_at is None:
        return None
    until = ensure_datetime(confirmed_at).replace(tzinfo=None) + CONFIRMATION_LIFETIME
    return until if until > datetime.utcnow() else None


def confirming_user_id(session: SessionData) -> int:
    """Return whose passkey or code counts: the person at the keyboard.

    While impersonating, that is the administrator, not the account they opened.
    """
    return int(session.impersonator_user_id or session.user_id)


async def require_confirmation(request: Request) -> None:
    """Refuse the request unless its session was confirmed recently."""
    if not is_enabled():
        return
    session = getattr(request.state, "session", None) or await session_manager.load_session(request)
    if session is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")
    if confirmed_until(session) is None:
        raise ConfirmationRequired()
