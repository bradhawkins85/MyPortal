from __future__ import annotations

from fastapi import Depends, HTTPException, Request, status

from app.core.logging import set_request_context
from app.repositories import company_memberships as membership_repo
from app.repositories import tray as tray_repo
from app.repositories import auth as auth_repo
from app.repositories import user_companies as user_company_repo
from app.repositories import users as user_repo
from app.security import admin_sign_in
from app.security.account_status import is_user_active
from app.security.session import SessionData, session_manager
from app.services import issues as issues_service
from app.services import tray as tray_service
from app.services.role_switching import apply_selected_role, effective_membership


async def get_current_session(request: Request) -> SessionData:
    session = await session_manager.load_session(request)
    if not session:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")
    return session


TOTP_ENROLLMENT_EXEMPT_PATHS = frozenset(
    {
        "/auth/logout",
        "/auth/session",
        "/auth/totp",
        "/auth/totp/setup",
        "/auth/totp/verify",
        "/auth/password/change",
    }
)


def _is_totp_enrollment_exempt_path(path: str) -> bool:
    if path in TOTP_ENROLLMENT_EXEMPT_PATHS:
        return True
    return path.startswith("/auth/totp/")


async def get_current_user(
    request: Request,
    session: SessionData = Depends(get_current_session),
) -> dict:
    user = await user_repo.get_user_by_id(session.user_id)
    if not user:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found")
    if not is_user_active(user):
        await session_manager.revoke_session(session)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Account is inactive")
    # Bind the user id into the logging context so every log line and audit
    # event emitted while handling this request is automatically tagged with
    # the acting user.
    user_id = user.get("id")
    if isinstance(user_id, int):
        set_request_context(user_id=user_id)
        if not _is_totp_enrollment_exempt_path(request.url.path):
            has_totp = await auth_repo.user_has_totp_authenticator(user_id)
            if not has_totp:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Two-factor authentication enrolment is required before continuing",
                    headers={"X-MyPortal-2FA-Enrolment-Required": "true"},
                )
        if not admin_sign_in.is_exempt_path(request.url.path) and await admin_sign_in.must_add_passkey(user, session):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Add a passkey before continuing",
                headers={admin_sign_in.PASSKEY_REQUIRED_HEADER: "true"},
            )
    return await apply_selected_role(request, user, session)


async def require_super_admin(current_user: dict = Depends(get_current_user)):
    if not current_user.get("is_super_admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Super admin privileges required")
    return current_user


async def require_helpdesk_technician(current_user: dict = Depends(get_current_user)):
    if current_user.get("is_super_admin"):
        return current_user
    user_id = current_user.get("id")
    try:
        user_id_int = int(user_id)
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Helpdesk technician privileges required",
        ) from None
    has_permission = await membership_repo.user_has_permission_in_any_company(user_id_int, "helpdesk.technician")
    if not has_permission:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="All tickets permission required",
        )
    return current_user


async def require_issue_tracker_access(current_user: dict = Depends(get_current_user)):
    if current_user.get("is_super_admin"):
        return current_user
    user_id = current_user.get("id")
    try:
        user_id_int = int(user_id)
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Issue tracker access required",
        ) from None
    has_permission = await membership_repo.user_has_permission_in_any_company(
        user_id_int, issues_service.ISSUE_TRACKER_PERMISSION_KEY
    )
    if not has_permission:
        try:
            assignments = await user_company_repo.list_companies_for_user(user_id_int)
        except Exception:  # pragma: no cover - defensive guard against DB issues
            assignments = []
        has_permission = any(bool(entry.get("can_manage_issues")) for entry in assignments)
    if not has_permission:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Issue tracker access required",
        )
    return current_user


async def get_optional_user(request: Request) -> dict | None:
    session = await session_manager.load_session(request)
    if not session:
        return None
    request.state.session = session
    user = await user_repo.get_user_by_id(session.user_id)
    if not user:
        return None
    if not is_user_active(user):
        await session_manager.revoke_session(session)
        return None
    user_id = user.get("id")
    if isinstance(user_id, int):
        set_request_context(user_id=user_id)
        # Treat a user who has not enrolled 2FA as anonymous here, matching
        # the enrolment gate that get_current_user applies.
        if not _is_totp_enrollment_exempt_path(request.url.path):
            if not await auth_repo.user_has_totp_authenticator(user_id):
                return None
        if not admin_sign_in.is_exempt_path(request.url.path) and await admin_sign_in.must_add_passkey(user, session):
            return None
    user = await apply_selected_role(request, user, session)
    request.state.active_company_id = session.active_company_id
    if session.active_company_id is not None:
        try:
            membership = await user_company_repo.get_user_company(user["id"], int(session.active_company_id))
        except Exception:  # pragma: no cover - defensive
            membership = None
        membership = effective_membership(request, membership)
        if membership is not None:
            request.state.active_membership = membership
    return user


async def get_current_tray_device(request: Request) -> dict:
    """Authenticate a tray-app request using the bearer ``auth_token``.

    The token is extracted from the ``Authorization: Bearer <token>`` header
    or the ``X-Tray-Token`` header (used by the WS handshake).  The lookup is
    by HMAC-SHA256 of the token, so the raw value is never compared.

    Raises :class:`HTTPException` with 401 when the token is missing or
    unknown, or when the matching device has been revoked.
    """

    token = ""
    auth_header = request.headers.get("Authorization", "")
    if auth_header.lower().startswith("bearer "):
        token = auth_header.split(" ", 1)[1].strip()
    if not token:
        token = request.headers.get("X-Tray-Token", "").strip()
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Tray device authentication required",
        )
    token_hash = tray_service.hash_token(token)
    device = await tray_repo.get_device_by_auth_hash(token_hash)
    if not device:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Tray device authentication failed",
        )
    if not device.get("asset_id"):
        await tray_service.provision_device_for_checkin(device)
    return device


async def get_tray_ui_device(request: Request) -> dict:
    """Authenticate a request from the tray UI that runs as the signed-in user.

    Accepts the device's low-privilege UI token, which only the endpoints that
    use this dependency honour (chat, ticket form, Outlook signatures and
    menu scripts). The device token is still accepted so a UI from an older
    release keeps working until its service is upgraded.
    """

    token = ""
    auth_header = request.headers.get("Authorization", "")
    if auth_header.lower().startswith("bearer "):
        token = auth_header.split(" ", 1)[1].strip()
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Tray device authentication required",
        )
    token_hash = tray_service.hash_token(token)
    device = await tray_repo.get_device_by_ui_token_hash(token_hash)
    if not device:
        device = await tray_repo.get_device_by_auth_hash(token_hash)
    if not device:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Tray device authentication failed",
        )
    if not device.get("asset_id"):
        await tray_service.provision_device_for_checkin(device)
    return device
