"""Extra sign-in rules for super admins.

A super admin account opens every company, so it can be required to sign in with
a passkey, which cannot be phished the way a password and code can. Sign-in
through Microsoft is checked by Microsoft and is not affected.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from app.core.config import get_settings
from app.repositories import auth as auth_repo
from app.repositories import users as user_repo

if TYPE_CHECKING:
    from app.security.session import SessionData

PASSKEY_PAGE_PATH = "/security/passkey"
PASSKEY_REQUIRED_HEADER = "X-MyPortal-Passkey-Required"

# What someone needs to add their first passkey, or to leave.
_EXEMPT_PATHS = frozenset(
    {
        PASSKEY_PAGE_PATH,
        "/auth/logout",
        "/auth/session",
        "/auth/passkeys",
        "/auth/passkeys/register/options",
        "/auth/passkeys/register/verify",
        "/auth/password/change",
    }
)


def passkey_policy_applies(user: Mapping[str, Any]) -> bool:
    """Return whether this account must sign in with a passkey."""
    return bool(getattr(get_settings(), "super_admin_require_passkey", False)) and bool(user.get("is_super_admin"))


async def password_sign_in_refused(user: Mapping[str, Any]) -> bool:
    """Return whether a correct password and code are not enough for this account.

    An account without a passkey may still sign in this way, once, to add one.
    """
    return passkey_policy_applies(user) and await auth_repo.count_passkeys(int(user["id"])) > 0


def is_exempt_path(path: str) -> bool:
    return path in _EXEMPT_PATHS or path.startswith("/auth/totp")


async def must_add_passkey(user: Mapping[str, Any], session: SessionData | None) -> bool:
    """Return whether this session must add a passkey before doing anything else."""
    from app.services.sso_login import AUTHENTICATION_METHOD as MICROSOFT

    if not passkey_policy_applies(user):
        return False
    if session is not None:
        if getattr(session, "impersonator_user_id", None) is not None:
            return False
        if getattr(session, "auth_method", None) == MICROSOFT:
            return False
    return await auth_repo.count_passkeys(int(user["id"])) == 0


async def suggest_passkey(user: Mapping[str, Any], session: SessionData | None) -> bool:
    """Return whether to remind a super admin that they have no passkey."""
    if not user.get("is_super_admin") or not user.get("id"):
        return False
    if session is None or getattr(session, "impersonator_user_id", None) is not None:
        return False
    return await auth_repo.count_passkeys(int(user["id"])) == 0


async def reset_passkeys(email: str) -> int:
    """Remove every passkey of an account whose owner has lost them all.

    Run from the server. They can then sign in with their password and code,
    and are asked to add a new passkey where one is required.
    """
    from app.services import audit

    user = await user_repo.get_user_by_email(email)
    if not user:
        raise LookupError(f"No account uses {email}.")
    user_id = int(user["id"])
    removed = await auth_repo.delete_passkeys_for_user(user_id)
    await auth_repo.deactivate_sessions_for_user(user_id)
    await audit.record(
        action="auth.passkey.reset",
        user_id=None,
        entity_type="user",
        entity_id=user_id,
        metadata={"removed": removed, "source": "server command"},
    )
    return removed
