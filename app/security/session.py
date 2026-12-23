from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Optional
from urllib.parse import unquote

from fastapi import Request, Response

from app.core.config import get_settings
from app.core.logging import set_impersonation_context
from app.repositories import auth as auth_repo
from app.security.account_status import is_user_active
from app.security.client_ip import get_client_ip
from app.security.encryption import decrypt_secret, encrypt_secret


# Pages fire several requests each (the page, htmx fragments, polls), and
# writing last_seen_at/expires_at on every one cost a database write per
# request. Within this window the stored values are kept, so last_seen_at can
# trail real activity, and the sliding idle expiry shorten, by at most this.
SESSION_TOUCH_INTERVAL = timedelta(seconds=60)


@dataclass
class SessionData:
    id: int
    user_id: int
    session_token: str
    csrf_token: str
    created_at: datetime
    expires_at: datetime
    last_seen_at: datetime
    ip_address: str | None
    user_agent: str | None
    active_company_id: int | None = None
    pending_totp_secret: str | None = None
    impersonator_user_id: int | None = None
    impersonator_session_id: int | None = None
    impersonation_started_at: datetime | None = None
    selected_role_id: int | None = None
    auth_method: str | None = None
    confirmed_at: datetime | None = None


class SessionManager:
    def __init__(self) -> None:
        self._settings = get_settings()
        self.session_cookie_name = self._settings.session_cookie_name
        self.csrf_cookie_name = f"{self.session_cookie_name}_csrf"
        self.session_ttl = timedelta(hours=12)
        # Sliding the idle expiry on every request would otherwise keep a
        # session (or a stolen cookie) alive forever, so cap it from creation.
        self.session_absolute_ttl = timedelta(
            hours=int(getattr(self._settings, "session_absolute_ttl_hours", 168) or 168)
        )
        self.impersonation_ttl = timedelta(
            minutes=int(getattr(self._settings, "impersonation_max_minutes", 60) or 60)
        )
        # A super admin session opens every company, so it ends sooner.
        self.super_admin_ttl = min(
            self.session_ttl,
            timedelta(minutes=int(getattr(self._settings, "super_admin_session_idle_minutes", 120) or 120)),
        )
        self.super_admin_absolute_ttl = min(
            self.session_absolute_ttl,
            timedelta(hours=int(getattr(self._settings, "super_admin_session_max_hours", 12) or 12)),
        )
        self.session_touch_interval = SESSION_TOUCH_INTERVAL

    def _recently_touched(
        self,
        record: dict[str, Any],
        *,
        now: datetime,
        new_expires_at: datetime,
    ) -> bool:
        """Return whether the stored session was refreshed recently enough to skip a write."""

        last_seen_at = record.get("last_seen_at")
        expires_at = record.get("expires_at")
        if not last_seen_at or not expires_at:
            return False
        last_seen_at = ensure_datetime(last_seen_at)
        expires_at = ensure_datetime(expires_at)
        if last_seen_at.tzinfo is not None or expires_at.tzinfo is not None:
            return False
        # DATETIME columns drop or round fractional seconds, so allow a second
        # of skew either way.
        skew = timedelta(seconds=1)
        if not -skew <= now - last_seen_at < self.session_touch_interval:
            return False
        # The stored expiry must already be the slid value (not past the
        # absolute cap, and no more than the window behind it).
        return -skew <= new_expires_at - expires_at < self.session_touch_interval

    def _is_secure(self) -> bool:
        return self._settings.environment.lower() == "production"

    async def create_session(
        self,
        user_id: int,
        request: Request,
        *,
        active_company_id: int | None = None,
        impersonator_user_id: int | None = None,
        impersonator_session_id: int | None = None,
        auth_method: str | None = None,
    ) -> SessionData:
        now = datetime.utcnow()
        expires_at = now + self.session_ttl
        if impersonator_user_id is not None:
            expires_at = min(expires_at, now + self.impersonation_ttl)
        session_token = secrets_token()
        csrf_token = secrets_token()
        ip_address = get_client_ip(request, default=None)
        user_agent = request.headers.get("user-agent")
        record = await auth_repo.create_session(
            user_id=user_id,
            active_company_id=active_company_id,
            session_token=session_token,
            csrf_token=csrf_token,
            created_at=now,
            expires_at=expires_at,
            last_seen_at=now,
            ip_address=ip_address,
            user_agent=user_agent,
            impersonator_user_id=impersonator_user_id,
            impersonator_session_id=impersonator_session_id,
            impersonation_started_at=now if impersonator_user_id is not None else None,
            auth_method=auth_method,
        )
        # The repository stores only a hash of the session token. Keep the raw
        # token in the in-memory session returned to the login handler so the
        # browser receives the usable token, not the database digest.
        record = dict(record)
        record["session_token"] = session_token
        return self._map_session(record)

    async def load_session(
        self,
        request: Request,
        *,
        allow_inactive: bool = False,
    ) -> Optional[SessionData]:
        cached: SessionData | None = getattr(request.state, "session", None)
        if cached:
            set_impersonation_context(cached.impersonator_user_id, cached.user_id)
            return cached
        tokens = self._session_cookie_candidates(request)
        if not tokens:
            return None

        record = None
        for token in tokens:
            record = await auth_repo.get_session_by_token(token)
            if record:
                break
        if not record:
            return None
        if not allow_inactive and int(record.get("is_active", 0)) != 1:
            return None
        # A restored backup can bring back an anonymised account's sessions
        # until the erasure ledger re-applies the anonymisation.
        from app.services import erasure_ledger

        if await erasure_ledger.blocks_session(record.get("user_id")):
            await auth_repo.update_session(record["id"], is_active=False)
            return None
        expires_at = ensure_datetime(record.get("expires_at"))
        now = datetime.utcnow()
        if expires_at and expires_at < now:
            await auth_repo.update_session(record["id"], is_active=False)
            return None
        is_super_admin = bool(record.get("user_is_super_admin"))
        idle_ttl = self.super_admin_ttl if is_super_admin else self.session_ttl
        absolute_ttl = self.super_admin_absolute_ttl if is_super_admin else self.session_absolute_ttl
        if is_super_admin and record.get("last_seen_at"):
            # The stored expiry can still be the longer one, for example when
            # the account became a super admin after signing in.
            last_seen_at = ensure_datetime(record.get("last_seen_at")).replace(tzinfo=None)
            if last_seen_at + idle_ttl + self.session_touch_interval <= now:
                await auth_repo.update_session(record["id"], is_active=False)
                return None
        absolute_expiry: datetime | None = None
        if record.get("created_at"):
            absolute_expiry = ensure_datetime(record.get("created_at")) + absolute_ttl
            if absolute_expiry.tzinfo is not None:
                absolute_expiry = absolute_expiry.replace(tzinfo=None)
            if absolute_expiry <= now:
                await auth_repo.update_session(record["id"], is_active=False)
                return None
        session = self._map_session(record)
        if session.impersonator_user_id is not None:
            impersonation_expiry = await self._impersonation_expiry(session)
            if impersonation_expiry is None or impersonation_expiry <= now:
                await auth_repo.update_session(session.id, is_active=False)
                return None
            if absolute_expiry is None or impersonation_expiry < absolute_expiry:
                absolute_expiry = impersonation_expiry
        new_expires_at = now + idle_ttl
        if absolute_expiry is not None and absolute_expiry < new_expires_at:
            new_expires_at = absolute_expiry
        if not self._recently_touched(record, now=now, new_expires_at=new_expires_at):
            await auth_repo.update_session(
                session.id,
                last_seen_at=now,
                expires_at=new_expires_at,
            )
            session.expires_at = new_expires_at
            session.last_seen_at = now
        set_impersonation_context(session.impersonator_user_id, session.user_id)
        request.state.session = session
        request.state.active_company_id = session.active_company_id
        if session.impersonator_user_id is not None:
            request.state.impersonator_user_id = session.impersonator_user_id
        if session.impersonator_session_id is not None:
            request.state.impersonator_session_id = session.impersonator_session_id
        return session

    async def _impersonation_expiry(self, session: SessionData) -> datetime | None:
        """Return when an impersonated session must end, or ``None`` if it must end now.

        It is only as good as the administrator behind it, so it stops as soon
        as they are disabled, lose super admin, or have the session they
        started from revoked.
        """
        from app.repositories import users as user_repo

        if session.impersonator_user_id is None or session.impersonator_session_id is None:
            return None
        original = await auth_repo.get_session_by_id(session.impersonator_session_id)
        if (
            not original
            or int(original.get("is_active") or 0) != 1
            or original.get("user_id") != session.impersonator_user_id
        ):
            return None
        impersonator = await user_repo.get_user_by_id(session.impersonator_user_id)
        if not impersonator or not is_user_active(impersonator) or not impersonator.get("is_super_admin"):
            return None
        started_at = session.impersonation_started_at or session.created_at
        return started_at.replace(tzinfo=None) + self.impersonation_ttl

    async def refresh_csrf(self, session: SessionData) -> SessionData:
        new_token = secrets_token()
        await auth_repo.update_session(session.id, csrf_token=new_token)
        session.csrf_token = new_token
        return session

    async def rotate_session_token(self, session: SessionData) -> SessionData:
        """Issue a new raw token for an existing session.

        Only the digest of a session token is stored, so a session restored
        from its database record has no usable raw token. Rotating gives the
        browser a fresh token while keeping the session's state.
        """
        new_token = secrets_token()
        await auth_repo.rotate_session_token(session.id, new_token)
        session.session_token = new_token
        return session

    async def store_pending_totp_secret(self, session: SessionData, secret: str) -> None:
        encrypted = encrypt_secret(secret)
        await auth_repo.update_session(session.id, pending_totp_secret=encrypted)
        session.pending_totp_secret = secret

    async def clear_pending_totp_secret(self, session: SessionData) -> None:
        await auth_repo.update_session(session.id, pending_totp_secret=None)
        session.pending_totp_secret = None

    async def revoke_session(self, session: SessionData) -> None:
        await auth_repo.deactivate_session(session.id)

    async def mark_confirmed(self, session: SessionData) -> None:
        """Record that the signed-in person has just proved who they are again."""
        now = datetime.utcnow()
        await auth_repo.update_session(session.id, confirmed_at=now)
        session.confirmed_at = now

    async def set_active_company(self, session: SessionData, company_id: int | None) -> None:
        await auth_repo.update_session(session.id, active_company_id=company_id)
        session.active_company_id = company_id

    async def set_selected_role(self, session: SessionData, role_id: int | None) -> None:
        await auth_repo.update_session(session.id, selected_role_id=role_id)
        session.selected_role_id = role_id

    def hydrate_session(self, record: dict[str, Any]) -> SessionData:
        """Create session data from a database record without mutating state."""
        return self._map_session(record)

    def apply_session_cookies(self, response: Response, session: SessionData, request: Request | None = None) -> None:
        max_age = int(self.session_ttl.total_seconds())
        # Always mark cookies Secure in production, and also when the current
        # request is served over HTTPS regardless of environment. This ensures
        # staging / HTTPS-enabled dev deployments still get the secure flag.
        secure = self._is_secure()
        if request is not None:
            try:
                scheme = (request.url.scheme or "").lower()
                if scheme == "https" or request.headers.get("x-forwarded-proto", "").lower() == "https":
                    secure = True
            except Exception:  # pragma: no cover - defensive
                secure = self._is_secure()
        response.set_cookie(
            self.session_cookie_name,
            session.session_token,
            httponly=True,
            secure=secure,
            max_age=max_age,
            samesite="lax",
        )
        response.set_cookie(
            self.csrf_cookie_name,
            session.csrf_token,
            httponly=False,
            secure=secure,
            max_age=max_age,
            samesite="lax",
        )

    def clear_session_cookies(self, response: Response) -> None:
        response.delete_cookie(self.session_cookie_name)
        response.delete_cookie(self.csrf_cookie_name)

    def _session_cookie_candidates(self, request: Request) -> list[str]:
        """Return all candidate session cookie values sent by the browser.

        Browsers can send duplicate cookie names when a deployment changes
        cookie scope (for example from a domain cookie to a host-only cookie).
        Starlette's parsed cookie mapping keeps only one value, so try every
        matching value from the raw Cookie header before treating the user as
        unauthenticated.
        """

        candidates: list[str] = []
        parsed_token = request.cookies.get(self.session_cookie_name)
        if parsed_token:
            candidates.append(parsed_token)

        raw_cookie = request.headers.get("cookie", "")
        if raw_cookie:
            cookie_prefix = f"{self.session_cookie_name}="
            for part in raw_cookie.split(";"):
                item = part.strip()
                if not item.startswith(cookie_prefix):
                    continue
                raw_value = item[len(cookie_prefix) :]
                if not raw_value:
                    continue
                value = unquote(raw_value.strip('"'))
                if value not in candidates:
                    candidates.append(value)

        return candidates

    def _map_session(self, record: dict[str, Any]) -> SessionData:
        pending_secret = record.get("pending_totp_secret")
        if pending_secret:
            pending_secret = decrypt_secret(pending_secret)
        return SessionData(
            id=record["id"],
            user_id=record["user_id"],
            session_token=record["session_token"],
            csrf_token=record["csrf_token"],
            created_at=ensure_datetime(record.get("created_at")),
            expires_at=ensure_datetime(record.get("expires_at")),
            last_seen_at=ensure_datetime(record.get("last_seen_at")),
            ip_address=record.get("ip_address"),
            user_agent=record.get("user_agent"),
            active_company_id=(
                int(record["active_company_id"])
                if record.get("active_company_id") is not None
                else None
            ),
            pending_totp_secret=pending_secret,
            auth_method=record.get("auth_method"),
            confirmed_at=ensure_datetime(record["confirmed_at"]) if record.get("confirmed_at") else None,
            impersonator_user_id=(
                int(record["impersonator_user_id"])
                if record.get("impersonator_user_id") is not None
                else None
            ),
            impersonator_session_id=(
                int(record["impersonator_session_id"])
                if record.get("impersonator_session_id") is not None
                else None
            ),
            impersonation_started_at=(
                ensure_datetime(record.get("impersonation_started_at"))
                if record.get("impersonation_started_at")
                else None
            ),
            selected_role_id=(
                int(record["selected_role_id"])
                if record.get("selected_role_id") is not None
                else None
            ),
        )


def ensure_datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value
    if value is None:
        return datetime.utcnow()
    if not isinstance(value, str):
        return datetime.strptime(str(value), "%Y-%m-%d %H:%M:%S")
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return datetime.strptime(value, "%Y-%m-%d %H:%M:%S")


def secrets_token() -> str:
    import secrets

    return secrets.token_hex(32)


session_manager = SessionManager()
