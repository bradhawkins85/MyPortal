from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from html import escape
from io import BytesIO
from typing import Any, NoReturn
from urllib.parse import quote

import aiomysql
import pyotp
import qrcode
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import JSONResponse, RedirectResponse
from itsdangerous import BadSignature
from loguru import logger

from app.api.dependencies.auth import (
    get_current_session,
    get_current_user,
    require_super_admin,
)
from app.api.dependencies.database import require_database
from app.core.config import get_settings
from app.core.legal import LEGAL_POLICIES_UPDATED
from app.core.logging import log_error, log_info, log_warning
from app.repositories import auth as auth_repo
from app.repositories import companies as company_repo
from app.repositories import staff as staff_repo
from app.repositories import users as user_repo
from app.repositories import user_companies as user_company_repo
from app.repositories import user_sso_identities as sso_identity_repo
from app.schemas.auth import (
    ImpersonationRequest,
    LoginRequest,
    LoginResponse,
    PasskeyBeginRegistrationRequest,
    PasskeyChallengeResponse,
    PasskeyCredentialRequest,
    PasskeyDeleteRequest,
    PasskeyFinishRegistrationRequest,
    PasskeyItem,
    PasskeyListResponse,
    PasskeyRenameRequest,
    PasswordChangeRequest,
    PasswordResetConfirm,
    PasswordResetRequest,
    PasswordResetStatus,
    RegistrationPendingResponse,
    RegistrationRequest,
    SessionInfo,
    SSODiscoverRequest,
    SSODiscoverResponse,
    SessionResponse,
    TOTPAuthenticator,
    TOTPListResponse,
    TOTPSetupResponse,
    TOTPDeleteRequest,
    TOTPVerifyRequest,
)
from app.schemas.users import UserResponse
from app.security import admin_sign_in, known_devices
from app.security.flash import _safe_redirect_target, flash_redirect
from app.security.oauth_state import oauth_state_serializer
from app.security.passwords import get_dummy_password_hash, verify_password
from app.security.session import SessionData, ensure_datetime, session_manager
from app.security.setup_code import is_setup_code
from app.services import company_access
from app.services import audit as audit_service
from app.services import impersonation as impersonation_service
from app.services import message_templates as message_templates_service
from app.services import email as email_service
from app.services import m365 as m365_service
from app.services import m365_oauth_transactions, sso_login, sso_policy
from app.services import passkeys as passkeys_service
from app.services import staff_access as staff_access_service


router = APIRouter(prefix="/auth", tags=["Authentication"])
settings = get_settings()
LOGIN_RATE_LIMIT_WINDOW = 300  # 5 minutes
LOGIN_RATE_LIMIT_ATTEMPTS = 5
# Microsoft sign-in start/discover are per client IP, shared by whole offices.
SSO_RATE_LIMIT_ATTEMPTS = 30
# Per-account failed sign-in limit, independent of the client address.
ACCOUNT_LOCKOUT_WINDOW = 900  # 15 minutes
ACCOUNT_LOCKOUT_ATTEMPTS = 10
ACCOUNT_LOCKOUT_MAX_WINDOW = 3600  # 1 hour
LOCKOUT_HISTORY_WINDOW = 86400  # 1 day
_ACCOUNT_LOCKOUT_PREFIX = "account:"
# Wrong passwords allowed when a signed-in user is asked for theirs again,
# before that session is ended.
REAUTHENTICATION_ATTEMPTS = 5
REAUTHENTICATION_WINDOW = 86400  # 1 day
# Microsoft 365 single sign-on.
SSO_BINDING_COOKIE = "myportal_sso_binding"
SSO_PENDING_COOKIE = "myportal_sso_pending"
SSO_PENDING_TTL_SECONDS = 300
SSO_EXPIRED_MESSAGE = "Your Microsoft sign-in session expired. Please try again."
SSO_MICROSOFT_FAILED_MESSAGE = "Microsoft sign-in was cancelled or failed. Please try again."
SSO_UNAVAILABLE_MESSAGE = (
    "Microsoft sign-in isn't available right now. Use your password or contact your administrator."
)
SSO_INVALID_TOTP_MESSAGE = "Invalid authenticator code. Start Microsoft sign-in again."
# Flashes that mean a Microsoft sign-in just failed; the login page must not
# send the visitor straight back to Microsoft after one of these.
SSO_FAILURE_MESSAGES = frozenset(
    {
        SSO_EXPIRED_MESSAGE,
        SSO_MICROSOFT_FAILED_MESSAGE,
        SSO_UNAVAILABLE_MESSAGE,
        SSO_INVALID_TOTP_MESSAGE,
        sso_login.GENERIC_FAILURE,
        sso_login.TENANT_NOT_ENABLED_MESSAGE,
    }
)
_SSO_LOGIN_FLOW = "sso_login"
_SSO_TOTP_FLOW = "sso_totp"
# A concurrent auto-link of the same Microsoft account hits the unique key.
_SSO_INTEGRITY_ERRORS = (aiomysql.IntegrityError, sqlite3.IntegrityError)


def _account_lockout_identifier(email: str) -> str:
    return f"{_ACCOUNT_LOCKOUT_PREFIX}{str(email or '').strip().lower()}"


def _lockout_history_identifier(identifier: str) -> str:
    return "lockouts:" + hashlib.sha256(identifier.encode("utf-8")).hexdigest()


async def _lockout_window(identifier: str) -> int:
    """Return how long failures count, and so how long a lockout lasts.

    Each lockout within a day doubles it, so guessing slows down the longer it
    goes on.
    """
    lockouts = await auth_repo.get_login_attempt_count(
        _lockout_history_identifier(identifier), window_seconds=LOCKOUT_HISTORY_WINDOW
    )
    return min(ACCOUNT_LOCKOUT_WINDOW * 2 ** max(lockouts - 1, 0), ACCOUNT_LOCKOUT_MAX_WINDOW)


async def _is_locked_out(identifier: str) -> bool:
    failures = await auth_repo.get_login_attempt_count(
        identifier, window_seconds=await _lockout_window(identifier)
    )
    return failures >= ACCOUNT_LOCKOUT_ATTEMPTS


async def _record_login_failure(identifier: str) -> None:
    below_limit = await auth_repo.register_login_attempt(
        identifier,
        window_seconds=await _lockout_window(identifier),
        max_attempts=ACCOUNT_LOCKOUT_ATTEMPTS - 1,
    )
    if not below_limit:
        await auth_repo.register_login_attempt(
            _lockout_history_identifier(identifier),
            window_seconds=LOCKOUT_HISTORY_WINDOW,
            max_attempts=1,
        )


async def _clear_login_failures(identifier: str) -> None:
    await auth_repo.clear_login_attempts(identifier)
    await auth_repo.clear_login_attempts(_lockout_history_identifier(identifier))


def _totp_qr_code_data_uri(provisioning_uri: str) -> str:
    """Render a provisioning URI locally so it is never sent to a third party."""
    image = qrcode.make(provisioning_uri)
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    return f"data:image/png;base64,{encoded}"

def _matching_totp_step(
    secret: str,
    code: str | None,
    last_used_step: int | None,
    *,
    at: float | None = None,
) -> int | None:
    """Return the time-step *code* is valid for, or ``None``.

    Accepts the current step and one either side (clock drift), but never a
    step at or before *last_used_step*, so an accepted code cannot be
    replayed while it is still inside its validity window.
    """
    candidate = str(code or "").strip()
    if not candidate:
        return None
    totp = pyotp.TOTP(secret)
    current = int(at if at is not None else time.time()) // totp.interval
    floor = int(last_used_step) if last_used_step is not None else None
    for step in (current - 1, current, current + 1):
        if floor is not None and step <= floor:
            continue
        if hmac.compare_digest(totp.generate_otp(step), candidate):
            return step
    return None


async def _verify_and_claim_totp(devices: list[dict[str, Any]], code: str | None) -> bool:
    for device in devices:
        step = _matching_totp_step(device["secret"], code, device.get("last_used_step"))
        if step is not None and await auth_repo.claim_totp_step(int(device["id"]), step):
            return True
    return False


def _html_to_text(html: str) -> str:
    text = re.sub(r"<\s*br\s*/?\s*>", "\n", html, flags=re.IGNORECASE)
    text = re.sub(r"</p\s*>", "\n\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    return text.replace("&nbsp;", " ").strip()


def _template_context(*, user: dict[str, Any], token: str, link: str, company: dict[str, Any] | None = None) -> dict[str, Any]:
    first_name = user.get("first_name") or ""
    last_name = user.get("last_name") or ""
    full_name = " ".join(part for part in (first_name, last_name) if part).strip() or user.get("email") or "there"
    portal_url = str(settings.portal_url).rstrip("/") if settings.portal_url else ""
    return {
        "app": {"name": settings.app_name},
        "portal": {"url": portal_url, "login_url": f"{portal_url}/login" if portal_url else "/login"},
        "user": {
            "email": user.get("email") or "",
            "first_name": first_name,
            "last_name": last_name,
            "name": full_name,
        },
        "company": {"name": (company or {}).get("name") or ""},
        "token": token,
        "link": link,
        "verification": {"link": link, "token": token},
        "invitation": {"link": link, "token": token},
    }


async def _render_email_template(slug: str, context: dict[str, Any], default_html: str) -> tuple[str, str]:
    rendered, content_type = await message_templates_service.render_template_content(
        slug,
        context,
        default_content=default_html,
        default_content_type="text/html",
    )
    if content_type == "text/html":
        return rendered, _html_to_text(rendered)
    text_body = rendered
    html_body = "<p>" + escape(text_body).replace("\n\n", "</p><p>").replace("\n", "<br>") + "</p>"
    return html_body, text_body


async def _send_signup_verification_email(user: dict[str, Any], token: str) -> None:
    base_url = str(settings.portal_url).rstrip("/") if settings.portal_url else None
    verify_path = f"/auth/verify-email?token={token}"
    verify_link = f"{base_url}{verify_path}" if base_url else verify_path
    context = _template_context(user=user, token=token, link=verify_link)
    default_html = (
        "<p>Hello {{ user.name }},</p>"
        "<p>Thanks for signing up for {{ app.name }}. Please verify your email address before signing in.</p>"
        "<p><a href=\"{{ verification.link }}\">Verify your signup</a></p>"
        "<p>This link expires in 24 hours. If you did not create this account, you can ignore this email.</p>"
    )
    html_body, text_body = await _render_email_template("signup_verification", context, default_html)
    try:
        sent, event_metadata = await email_service.send_email(
            subject=f"Verify your {settings.app_name} signup",
            recipients=[user["email"]],
            text_body=text_body,
            html_body=html_body,
        )
        if not sent:
            logger.warning(
                "Signup verification email skipped because SMTP is not configured",
                user_id=user["id"],
                event_id=(event_metadata or {}).get("id") if isinstance(event_metadata, dict) else None,
            )
    except email_service.EmailDispatchError as exc:  # pragma: no cover - log and continue
        logger.error("Failed to dispatch signup verification email", user_id=user["id"], error=str(exc))


def _serialize_session(session: SessionData) -> SessionInfo:
    return SessionInfo(
        id=session.id,
        user_id=session.user_id,
        created_at=session.created_at,
        expires_at=session.expires_at,
        last_seen_at=session.last_seen_at,
        ip_address=session.ip_address,
        user_agent=session.user_agent,
        csrf_token=session.csrf_token,
        active_company_id=session.active_company_id,
        impersonator_user_id=session.impersonator_user_id,
        impersonator_session_id=session.impersonator_session_id,
        impersonation_started_at=session.impersonation_started_at,
    )


def _build_login_response(
    user: dict,
    session: SessionData,
    *,
    requires_totp_enrollment: bool = False,
    redirect: str | None = None,
) -> LoginResponse:
    return LoginResponse(
        user=UserResponse.model_validate(user),
        session=_serialize_session(session),
        requires_totp_enrollment=requires_totp_enrollment,
        redirect=redirect,
    )


async def _determine_active_company_id(user: dict[str, Any]) -> int | None:
    return await company_access.first_accessible_company_id(user)


def _client_ip(request: Request) -> str:
    from app.security.client_ip import get_client_ip
    return get_client_ip(request, default="unknown") or "unknown"


def _hash_email(email: str) -> str:
    """Return a short hash of *email* for structured log fields.

    The full address is never written to logs, protecting user privacy in log
    aggregation systems while still allowing correlation of events for the same
    account.
    """
    return hashlib.sha256(email.encode()).hexdigest()[:12]


def _user_agent(request: Request) -> str:
    return request.headers.get("user-agent", "unknown")


def _log_login_failure(request: Request, email: str, reason: str) -> None:
    normalized_email = str(email or "").lower()
    ip = _client_ip(request)
    log_error(
        "AUTH LOGIN FAIL",
        email_hash=_hash_email(normalized_email),
        ip=ip,
        reason=reason,
        user_agent=_user_agent(request),
    )


SSO_REQUIRED_DETAIL = "Your organisation requires Microsoft sign-in."


async def _refuse_sso_required(
    request: Request, user: dict[str, Any], email: str, *, authentication_method: str
) -> Response:
    """Refuse a non-SSO sign-in for a user whose company requires Microsoft sign-in."""
    _log_login_failure(request, email, "sso_required")
    await audit_service.record(
        action="auth.sso.fail",
        request=request,
        user_id=int(user["id"]),
        entity_type="user",
        entity_id=int(user["id"]),
        metadata={
            "reason": "password_login_refused",
            "authentication_method": authentication_method,
            "outcome": "failure",
        },
    )
    return JSONResponse(
        status_code=status.HTTP_403_FORBIDDEN,
        content={"detail": SSO_REQUIRED_DETAIL, "sso_required": True},
    )


def _log_login_success(request: Request, user: dict[str, Any], *, auth_method: str = "password") -> None:
    email = str(user.get("email", "")).lower()
    ip = _client_ip(request)
    user_id = user.get("id")
    log_info(
        "AUTH LOGIN SUCCESS",
        email_hash=_hash_email(email),
        user_id=user_id,
        ip=ip,
        user_agent=_user_agent(request),
        auth_method=auth_method,
    )


def _build_passkey_item(record: dict[str, Any]) -> PasskeyItem:
    return PasskeyItem(
        id=int(record["id"]),
        name=str(record.get("display_name") or "Passkey"),
        created_at=ensure_datetime(record.get("created_at")),
        last_used_at=(
            ensure_datetime(record.get("last_used_at"))
            if record.get("last_used_at")
            else None
        ),
        transports=passkeys_service.parse_transports(record.get("transports")),
        credential_device_type=record.get("credential_device_type"),
        credential_backed_up=bool(record.get("credential_backed_up")),
    )


def _passkey_summary(record: dict[str, Any]) -> dict[str, Any]:
    return _build_passkey_item(record).model_dump(mode="json")


def _passkey_login_cookie_name() -> str:
    return f"{settings.session_cookie_name}_passkey_login"


def _passkey_request_origin(request: Request) -> str:
    """Use the browser Origin when present, otherwise the request's own origin."""
    return request.headers.get("origin") or f"{request.url.scheme}://{request.url.netloc}"


def _request_is_secure(request: Request) -> bool:
    if settings.environment.lower() == "production":
        return True
    scheme = (request.url.scheme or "").lower()
    return scheme == "https"


def _set_passkey_login_cookie(response: Response, request: Request, token: str) -> None:
    # Keep the sink guarded as well as its callers.  Besides providing defence
    # in depth, this makes the request-cookie-to-response-cookie trust boundary
    # explicit for static analysis.
    if not passkeys_service.is_valid_browser_binding_token(token):
        raise ValueError("Invalid passkey browser binding token")
    # Encode before writing so cookie structure cannot be influenced even if
    # upstream validation changes in the future.
    cookie_value = quote(token, safe="")
    response.set_cookie(
        _passkey_login_cookie_name(),
        cookie_value,
        httponly=True,
        secure=_request_is_secure(request),
        max_age=passkeys_service.PASSKEY_CHALLENGE_TTL_SECONDS,
        samesite="lax",
    )


def _validated_passkey_login_cookie(request: Request) -> str | None:
    token = request.cookies.get(_passkey_login_cookie_name())
    if not passkeys_service.is_valid_browser_binding_token(token):
        return None
    return token


def _new_passkey_login_binding() -> str:
    token = passkeys_service.generate_browser_binding_token()
    if not passkeys_service.is_valid_browser_binding_token(token):
        raise RuntimeError("Passkey browser binding token generation failed")
    return token


def _get_passkey_credential_id(credential: dict[str, Any]) -> str:
    credential_id = credential.get("id")
    if not isinstance(credential_id, str) or not credential_id.strip():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Credential identifier is required")
    return credential_id.strip()


async def require_password_reauthentication(
    request: Request, current_user: dict[str, Any], current_password: str
) -> None:
    """Check the signed-in user's password again before a sensitive change.

    Someone using a borrowed or stolen session could otherwise guess here
    without limit, so repeated wrong passwords end the session. Counting per
    session leaves the user's other sessions alone.
    """
    session = getattr(request.state, "session", None)
    session_id = getattr(session, "id", None)
    identifier = (
        f"reauth:session:{session_id}"
        if session_id is not None
        else f"reauth:user:{current_user['id']}"
    )
    # Counted before the password is checked so parallel guesses cannot slip past.
    within_limit = await auth_repo.register_login_attempt(
        identifier,
        window_seconds=REAUTHENTICATION_WINDOW,
        max_attempts=REAUTHENTICATION_ATTEMPTS,
    )
    stored_hash = current_user.get("password_hash")
    if within_limit and stored_hash and verify_password(current_password, stored_hash):
        await auth_repo.clear_login_attempts(identifier)
        return
    await refuse_reauthentication(
        request,
        current_user,
        identifier,
        wrong="Current password is incorrect",
        too_many="Too many incorrect passwords. You have been signed out. Please sign in again.",
        reason="too_many_wrong_passwords",
    )


async def refuse_reauthentication(
    request: Request,
    current_user: dict[str, Any],
    identifier: str,
    *,
    wrong: str,
    too_many: str,
    reason: str,
) -> NoReturn:
    """Refuse a wrong password or code, ending the session after too many."""
    session = getattr(request.state, "session", None)
    session_id = getattr(session, "id", None)
    attempts = await auth_repo.get_login_attempt_count(
        identifier, window_seconds=REAUTHENTICATION_WINDOW
    )
    if attempts < REAUTHENTICATION_ATTEMPTS:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=wrong)
    if session_id is not None:
        await session_manager.revoke_session(session)
    await audit_service.record(
        action="auth.reauthentication.lock",
        request=request,
        user_id=int(current_user["id"]),
        entity_type="user",
        entity_id=int(current_user["id"]),
        metadata={"outcome": "failure", "reason": reason},
    )
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=too_many,
    )


async def _ensure_passkey_user_handle(current_user: dict[str, Any]) -> str:
    existing = str(current_user.get("passkey_user_handle") or "").strip()
    if existing:
        return existing
    handle = passkeys_service.generate_user_handle()
    await user_repo.update_user(int(current_user["id"]), passkey_user_handle=handle)
    current_user["passkey_user_handle"] = handle
    return handle


async def _complete_login_response(
    *,
    request: Request,
    user: dict[str, Any],
    auth_method: str,
    passkey_record: dict[str, Any] | None = None,
    totp_devices: list[dict[str, Any]] | None = None,
    skip_totp_enrollment: bool = False,
    redirect_to: str | None = None,
    extra_audit_metadata: dict[str, Any] | None = None,
) -> Response:
    if skip_totp_enrollment:
        requires_totp_enrollment = False
    else:
        if totp_devices is None:
            totp_devices = await auth_repo.get_totp_authenticators(user["id"])
        requires_totp_enrollment = not bool(totp_devices)
    login_timestamp = datetime.now(timezone.utc).replace(tzinfo=None)
    user = await user_repo.record_login(user["id"], login_timestamp)
    active_company_id = await _determine_active_company_id(user)
    session = await session_manager.create_session(
        user["id"], request, active_company_id=active_company_id, auth_method=auth_method
    )
    if active_company_id is not None:
        user["company_id"] = active_company_id
    response_model = _build_login_response(
        user,
        session,
        requires_totp_enrollment=requires_totp_enrollment,
        redirect="/security/2fa" if requires_totp_enrollment else None,
    )
    response: Response
    if redirect_to is not None:
        response = RedirectResponse(
            url=response_model.redirect or redirect_to, status_code=status.HTTP_303_SEE_OTHER
        )
    else:
        response = JSONResponse(content=response_model.model_dump(mode="json"))
    session_manager.apply_session_cookies(response, session, request)
    response.set_cookie(
        known_devices.COOKIE_NAME,
        known_devices.remember(request, str(user.get("email") or "")),
        max_age=known_devices.MAX_AGE_SECONDS,
        path="/auth",
        httponly=True,
        secure=_request_is_secure(request),
        samesite="lax",
    )
    _log_login_success(request, user, auth_method=auth_method)
    await audit_service.record(
        action="auth.login.succeed",
        request=request,
        user_id=int(user["id"]),
        entity_type="user",
        entity_id=int(user["id"]),
        metadata={
            **(extra_audit_metadata or {}),
            "authentication_method": auth_method,
            "outcome": "success",
        },
    )
    if passkey_record is not None:
        await audit_service.record(
            action="auth.passkey.authenticate",
            user_id=int(user["id"]),
            entity_type="user_passkey",
            entity_id=int(passkey_record["id"]),
            metadata={
                "credential_id_hash": passkeys_service.credential_id_hash(str(passkey_record["credential_id"])),
                "outcome": "success",
            },
            request=request,
        )
    return response


async def _resolve_first_user_company_id(requested_company_id: int | None) -> int:
    """Return the company for the initial super administrator.

    ``users.company_id`` is mandatory, but a freshly installed portal gives the
    first user no way to know a company identifier, so the field is optional on
    the registration form. Fall back to the first existing company (normally
    the demo company seeded at startup) and create one when none exists yet.
    """

    if requested_company_id is not None:
        if not await company_repo.get_company_by_id(requested_company_id):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Company {requested_company_id} does not exist",
            )
        return requested_company_id

    companies = await company_repo.list_companies(include_archived=True)
    if companies:
        return int(min(int(company["id"]) for company in companies))
    company = await company_repo.create_company(name="Default Company")
    return int(company["id"])


REGISTRATION_PENDING_DETAIL = (
    "Thanks. Check your email for a link to finish setting up your account "
    "before signing in."
)


def _registration_restricted() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Registration is restricted to approved company domains or existing staff records",
    )


async def _match_registration_company(
    email: str,
) -> tuple[int, dict[str, Any] | None]:
    """Return the company (and any staff record) a self-registration joins.

    Raises 403 when the email matches neither an enabled staff record nor an
    approved company domain. This depends only on the address, never on
    whether an account already exists for it.
    """
    staff_matches = await staff_repo.list_staff_by_email(email)
    active_staff_matches = [staff for staff in staff_matches if bool(staff.get("enabled", True))]
    matched_staff: dict[str, Any] | None = None
    matched_company_id: int | None = None
    if active_staff_matches:
        matched_staff = active_staff_matches[0]
        raw_staff_company_id = matched_staff.get("company_id")
        try:
            matched_company_id = int(raw_staff_company_id) if raw_staff_company_id is not None else None
        except (TypeError, ValueError):
            matched_company_id = None

    if matched_company_id is None:
        domain = email.split("@")[-1].strip().lower()
        matched = await company_repo.get_company_by_email_domain(domain)
        if not matched or matched.get("id") is None:
            raise _registration_restricted()
        try:
            matched_company_id = int(matched["id"])
        except (TypeError, ValueError) as exc:
            log_error(
                "Failed to coerce matched company identifier during registration",
                error=str(exc),
            )
            raise _registration_restricted() from exc

    return matched_company_id, matched_staff


async def _notify_existing_account_registration(user: dict[str, Any]) -> None:
    """Tell an existing account holder someone tried to register their email.

    An invited account that has not been set up yet gets a password link to
    finish setup (what the sign-up form used to offer inline); anyone else
    gets a notice pointing at sign-in and password reset.
    """
    try:
        if int(user.get("force_password_change") or 0) == 1:
            await _issue_password_reset_email(user)
            return
        base_url = str(settings.portal_url).rstrip("/") if settings.portal_url else ""
        login_link = f"{base_url}/login" if base_url else "/login"
        forgot_link = f"{base_url}/forgot-password" if base_url else "/forgot-password"
        name = user.get("first_name") or "there"
        text_body = (
            f"Hello {name},\n\n"
            f"Someone tried to create a new {settings.app_name} account with this email "
            "address, but you already have one.\n\n"
            f"Sign in: {login_link}\n"
            f"Forgotten your password? Reset it here: {forgot_link}\n\n"
            "If this wasn't you, you can ignore this email."
        )
        html_body = (
            f"<p>Hello {escape(name)},</p>"
            f"<p>Someone tried to create a new {escape(settings.app_name)} account with this "
            "email address, but you already have one.</p>"
            f"<p><a href=\"{escape(login_link)}\">Sign in</a> or "
            f"<a href=\"{escape(forgot_link)}\">reset your password</a>.</p>"
            "<p>If this wasn't you, you can ignore this email.</p>"
        )
        await email_service.send_email(
            subject=f"You already have a {settings.app_name} account",
            recipients=[user["email"]],
            text_body=text_body,
            html_body=html_body,
        )
    except Exception as exc:  # pragma: no cover - background task, log and continue
        logger.error(
            "Failed to notify existing account about a registration attempt",
            user_id=user.get("id"),
            error=str(exc),
        )


async def _send_signup_verification_email_safely(user: dict[str, Any], token: str) -> None:
    try:
        await _send_signup_verification_email(user, token)
    except Exception as exc:  # pragma: no cover - background task, log and continue
        logger.error("Failed to send signup verification email", user_id=user.get("id"), error=str(exc))


def _registration_pending_response(background_tasks: BackgroundTasks) -> JSONResponse:
    return JSONResponse(
        content={"detail": REGISTRATION_PENDING_DETAIL, "verification_required": True},
        status_code=status.HTTP_202_ACCEPTED,
        background=background_tasks,
    )


async def _require_setup_code(payload: RegistrationRequest, request: Request) -> None:
    """Raise 403 unless the first account's request carries the setup code."""
    if is_setup_code(payload.setup_code):
        return
    await audit_service.record(
        action="auth.register.setup_code_failed",
        request=request,
        user_id=None,
        entity_type="user",
        metadata={"supplied": bool(payload.setup_code.strip())},
    )
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=(
            "Enter the setup code for this portal. To see it, run "
            "'python manage.py setup-code' on the server."
        ),
    )


async def _register_first_user(payload: RegistrationRequest, request: Request) -> Response:
    first_user_company_id = await _resolve_first_user_company_id(payload.company_id)
    created = await user_repo.create_user(
        email=payload.email,
        password=payload.password,
        first_name=payload.first_name,
        last_name=payload.last_name,
        mobile_phone=payload.mobile_phone,
        company_id=first_user_company_id,
        is_super_admin=True,
    )
    await user_repo.update_user(
        created["id"],
        policies_accepted_version=LEGAL_POLICIES_UPDATED,
        policies_accepted_at=datetime.utcnow(),
    )
    await audit_service.record(
        action="auth.register.policy_accepted",
        request=request,
        user_id=created["id"],
        entity_type="user",
        entity_id=created["id"],
        metadata={"policies_version": LEGAL_POLICIES_UPDATED},
    )
    await staff_access_service.apply_pending_access_for_user(created)

    active_company_id = await _determine_active_company_id(created)
    session = await session_manager.create_session(
        created["id"], request, active_company_id=active_company_id, auth_method="password"
    )
    if active_company_id is not None:
        created["company_id"] = active_company_id
    response_model = _build_login_response(
        created,
        session,
        requires_totp_enrollment=True,
        redirect="/security/2fa",
    )
    response = JSONResponse(
        content=response_model.model_dump(mode="json"),
        status_code=status.HTTP_201_CREATED,
    )
    session_manager.apply_session_cookies(response, session, request)
    return response


@router.post(
    "/register",
    response_model=LoginResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Register a new account",
    description=(
        "Creates the first super administrator when no users exist and issues a "
        "session cookie; this needs the ``setup_code`` shown by "
        "``python manage.py setup-code`` on the server. For subsequent sign-ups the account is created pending "
        "email verification. The caller must set ``accept_policies`` to ``true`` "
        "to confirm agreement with the portal's Terms and Conditions, Acceptable "
        "Use Policy, and Privacy Policy; registration is rejected with HTTP 400 "
        "when it is missing or ``false``."
    ),
    responses={
        status.HTTP_202_ACCEPTED: {
            "model": RegistrationPendingResponse,
            "description": (
                "Registration accepted; next steps were emailed. The same response "
                "is returned whether or not the email already has an account."
            ),
        },
        status.HTTP_400_BAD_REQUEST: {
            "description": "Policy agreement not accepted.",
        },
        status.HTTP_403_FORBIDDEN: {
            "description": (
                "The setup code for the first account is missing or wrong, or the "
                "address does not belong to an approved company."
            ),
        },
    },
)
async def register(
    payload: RegistrationRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    _: None = Depends(require_database),
) -> Response:
    # The policy-agreement checkbox is mandatory before any account can be
    # created, including the first super-administrator bootstrap.  A 400
    # response with a clear message is returned when it is false or missing.
    if not payload.accept_policies:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="You must agree to the Terms and Conditions and Acceptable Use Policy before creating an account.",
        )

    # Only one request may create the initial super administrator. Serialise
    # the bootstrap on a database lock and re-check inside it; a request that
    # loses the race continues as an ordinary self-registration.
    if await user_repo.count_users() == 0:
        async with auth_repo.first_user_registration_lock():
            if await user_repo.count_users() == 0:
                await _require_setup_code(payload, request)
                return await _register_first_user(payload, request)

    matched_company_id, matched_staff = await _match_registration_company(payload.email)

    # Do not reveal whether the email already has an account: respond exactly
    # as for a new signup and email the existing account holder instead. The
    # password hash keeps the work (and timing) the same as creating a user.
    existing_user = await user_repo.get_user_by_email(payload.email)
    if existing_user:
        verify_password(payload.password, get_dummy_password_hash())
        background_tasks.add_task(_notify_existing_account_registration, existing_user)
        return _registration_pending_response(background_tasks)

    created = await user_repo.create_user(
        email=payload.email,
        password=payload.password,
        first_name=payload.first_name or (matched_staff or {}).get("first_name"),
        last_name=payload.last_name or (matched_staff or {}).get("last_name"),
        mobile_phone=payload.mobile_phone or (matched_staff or {}).get("mobile_phone"),
        company_id=matched_company_id,
        is_super_admin=False,
    )
    await user_repo.update_user(
        created["id"],
        policies_accepted_version=LEGAL_POLICIES_UPDATED,
        policies_accepted_at=datetime.utcnow(),
    )
    await audit_service.record(
        action="auth.register.policy_accepted",
        request=request,
        user_id=created["id"],
        entity_type="user",
        entity_id=created["id"],
        metadata={"policies_version": LEGAL_POLICIES_UPDATED},
    )
    await user_company_repo.assign_user_to_company(
        user_id=created["id"],
        company_id=matched_company_id,
    )
    await staff_access_service.apply_pending_access_for_user(created)

    await user_repo.update_user(created["id"], is_active=0, email_verified_at=None)
    token = secrets.token_hex(32)
    expires_at = datetime.utcnow() + timedelta(hours=24)
    await auth_repo.create_account_verification_token(
        user_id=created["id"], token=token, expires_at=expires_at
    )
    background_tasks.add_task(_send_signup_verification_email_safely, created, token)
    return _registration_pending_response(background_tasks)


@router.get(
    "/verify-email",
    summary="Verify a signup email address",
)
async def verify_email(token: str, _: None = Depends(require_database)) -> Response:
    token = token.strip()
    record = await auth_repo.get_account_verification_token(token)
    if not record:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid or expired verification link")

    user = await user_repo.get_user_by_id(record["user_id"])
    if not user:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid or expired verification link")

    if user.get("email_verified_at"):
        return RedirectResponse(url="/login?verified=1", status_code=status.HTTP_303_SEE_OTHER)

    if int(record.get("used", 0)) == 1:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid or expired verification link")

    expires_at = record.get("expires_at")
    if expires_at and datetime.utcnow() > ensure_datetime(expires_at):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid or expired verification link")

    # Only a never-verified signup reaches this point (a verified account
    # returned above), so the link can complete signup but can never
    # re-enable an account an administrator deactivated after verification.
    # Deactivation also retires outstanding links for unverified accounts.
    await user_repo.update_user(record["user_id"], is_active=1, email_verified_at=datetime.utcnow())
    await auth_repo.mark_account_verification_token_used(token)
    await auth_repo.invalidate_account_verification_tokens_for_user(int(record["user_id"]))
    return RedirectResponse(url="/login?verified=1", status_code=status.HTTP_303_SEE_OTHER)


@router.post(
    "/login",
    response_model=LoginResponse,
    summary="Authenticate a user and establish a session",
)
async def login(
    payload: LoginRequest,
    request: Request,
    _: None = Depends(require_database),
) -> Response:
    identifier_parts = [payload.email.lower()]
    if request.client:
        identifier_parts.append(request.client.host)
    identifier = ":".join(identifier_parts)

    allowed = await auth_repo.register_login_attempt(
        identifier, window_seconds=LOGIN_RATE_LIMIT_WINDOW, max_attempts=LOGIN_RATE_LIMIT_ATTEMPTS
    )
    if not allowed:
        _log_login_failure(request, payload.email, "rate_limited")
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="Too many login attempts")

    # The per-IP limit above does not stop guessing spread across many
    # addresses, so failures are also counted per account (keyed on the
    # email alone, whether or not it is registered). A locked account gets
    # the same generic error as a wrong password. A browser that has signed
    # in to the account before has its own count, so a stranger's guesses
    # cannot lock the owner out of it.
    account_identifier = known_devices.counter_for(
        request, payload.email
    ) or _account_lockout_identifier(payload.email)
    if await _is_locked_out(account_identifier):
        verify_password(payload.password, get_dummy_password_hash())
        _log_login_failure(request, payload.email, "account_locked")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid credentials")

    user = await user_repo.get_user_by_email(payload.email)
    # Always run one password check, against a dummy hash for unknown
    # accounts, so response timing does not reveal which emails exist.
    stored_hash = (user or {}).get("password_hash") or get_dummy_password_hash()
    password_ok = verify_password(payload.password, stored_hash)
    if not user or not user.get("password_hash") or not password_ok:
        await _record_login_failure(account_identifier)
        _log_login_failure(request, payload.email, "invalid_credentials")
        # Do not create database audit rows for arbitrary unknown identifiers:
        # that would provide an attacker with an unbounded audit-log write
        # primitive.  Identified accounts are useful, attributable signals.
        if user:
            await audit_service.record(
                action="auth.login.fail",
                request=request,
                user_id=int(user["id"]),
                entity_type="user",
                entity_id=int(user["id"]),
                metadata={
                    "authentication_method": "password",
                    "outcome": "failure",
                    "reason": "invalid_credentials",
                    "identifier_hash": _hash_email(payload.email.lower()),
                },
            )
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid credentials")

    if int(user.get("is_active", 1)) != 1:
        _log_login_failure(request, payload.email, "account_disabled")
        await audit_service.record(
            action="auth.login.fail",
            request=request,
            user_id=int(user["id"]),
            entity_type="user",
            entity_id=int(user["id"]),
            metadata={"authentication_method": "password", "outcome": "failure", "reason": "account_disabled"},
        )
        detail = "Please verify your email address before signing in." if not user.get("email_verified_at") else "Account is disabled"
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)

    totp_devices = await auth_repo.get_totp_authenticators(user["id"])
    if totp_devices:
        if not payload.totp_code:
            _log_login_failure(request, payload.email, "totp_required")
            await audit_service.record(
                action="auth.login.fail", request=request, user_id=int(user["id"]),
                entity_type="user", entity_id=int(user["id"]),
                metadata={"authentication_method": "password_totp", "outcome": "failure", "reason": "totp_required"},
            )
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="TOTP code required")
        verified = await _verify_and_claim_totp(totp_devices, payload.totp_code)
        if not verified:
            # Count wrong codes toward the account lockout so TOTP guessing
            # with a known password is bounded too.
            await _record_login_failure(account_identifier)
            _log_login_failure(request, payload.email, "invalid_totp")
            await audit_service.record(
                action="auth.login.fail", request=request, user_id=int(user["id"]),
                entity_type="user", entity_id=int(user["id"]),
                metadata={"authentication_method": "password_totp", "outcome": "failure", "reason": "invalid_totp"},
            )
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid TOTP code")

    await _clear_login_failures(account_identifier)
    await auth_repo.clear_login_attempts(identifier)
    if not await sso_policy.password_login_allowed(user):
        return await _refuse_sso_required(
            request, user, payload.email, authentication_method="password"
        )
    if await admin_sign_in.password_sign_in_refused(user):
        _log_login_failure(request, payload.email, "passkey_required")
        await audit_service.record(
            action="auth.login.fail", request=request, user_id=int(user["id"]),
            entity_type="user", entity_id=int(user["id"]),
            metadata={"authentication_method": "password_totp", "outcome": "failure", "reason": "passkey_required"},
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Super admins must sign in with a passkey. Choose the passkey option to continue.",
        )
    return await _complete_login_response(
        request=request,
        user=user,
        auth_method="password",
        totp_devices=totp_devices,
    )


@router.post(
    "/impersonate",
    response_model=LoginResponse,
    summary="Begin impersonating a user with assigned permissions",
)
async def impersonate_user(
    payload: ImpersonationRequest,
    request: Request,
    current_user: dict = Depends(require_super_admin),
    session: SessionData = Depends(get_current_session),
) -> Response:
    try:
        target_user, impersonated_session = await impersonation_service.start_impersonation(
            request=request,
            actor_user=current_user,
            actor_session=session,
            target_user_id=payload.user_id,
        )
    except impersonation_service.SelfImpersonationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except impersonation_service.AlreadyImpersonatingError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    except impersonation_service.NotImpersonatableError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(exc),
        ) from exc

    response_model = _build_login_response(target_user, impersonated_session)
    response = JSONResponse(content=response_model.model_dump(mode="json"))
    session_manager.apply_session_cookies(response, impersonated_session, request)
    request.state.session = impersonated_session
    request.state.active_company_id = impersonated_session.active_company_id
    request.state.impersonator_user_id = impersonated_session.impersonator_user_id
    request.state.impersonator_session_id = impersonated_session.impersonator_session_id
    return response


@router.post(
    "/impersonation/exit",
    response_model=LoginResponse,
    summary="Exit impersonation mode and restore the original session",
)
async def exit_impersonation(
    request: Request,
    session: SessionData = Depends(get_current_session),
) -> Response:
    try:
        restored_user, restored_session = await impersonation_service.end_impersonation(
            request=request,
            session=session,
        )
    except impersonation_service.NotImpersonatingError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except impersonation_service.OriginalSessionUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc

    accept_header = request.headers.get("accept", "").lower()
    prefers_html = (
        ("text/html" in accept_header or "application/xhtml+xml" in accept_header)
        and "application/json" not in accept_header
    )

    if prefers_html:
        response = RedirectResponse(
            url="/admin/impersonation",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    else:
        response_model = _build_login_response(restored_user, restored_session)
        response = JSONResponse(content=response_model.model_dump(mode="json"))
    session_manager.apply_session_cookies(response, restored_session, request)
    request.state.session = restored_session
    request.state.active_company_id = restored_session.active_company_id
    if hasattr(request.state, "impersonator_user_id"):
        request.state.impersonator_user_id = None
    if hasattr(request.state, "impersonator_session_id"):
        request.state.impersonator_session_id = None
    return response


@router.post(
    "/logout",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Invalidate the current session",
)
async def logout(
    request: Request,
    response: Response,
    session: SessionData = Depends(get_current_session),
) -> Response:
    await session_manager.revoke_session(session)
    await audit_service.record(
        action="auth.session.terminate",
        request=request,
        user_id=int(session.user_id),
        entity_type="session",
        entity_id=int(session.id),
        metadata={"reason": "logout", "outcome": "success"},
    )
    accept_header = request.headers.get("accept", "").lower()
    if "text/html" in accept_header or "application/xhtml+xml" in accept_header:
        logout_response = RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    else:
        response.status_code = status.HTTP_204_NO_CONTENT
        logout_response = response
    session_manager.clear_session_cookies(logout_response)
    return logout_response


@router.get(
    "/session",
    response_model=SessionResponse,
    summary="Return the current session",
)
async def get_session(
    session: SessionData = Depends(get_current_session),
    current_user: dict = Depends(get_current_user),
) -> SessionResponse:
    return _build_login_response(current_user, session)


async def _issue_password_reset_email(user: dict[str, Any]) -> None:
    token = secrets.token_hex(32)
    expires_at = datetime.utcnow() + timedelta(hours=1)
    await auth_repo.create_password_reset_token(
        user_id=user["id"], token=token, expires_at=expires_at
    )

    base_url = str(settings.portal_url).rstrip("/") if settings.portal_url else None
    reset_path = f"/reset-password?token={token}"
    reset_link = f"{base_url}{reset_path}" if base_url else reset_path
    display_name = escape(user.get("first_name") or user.get("email") or "there")
    text_body = (
        f"Hello {user.get('first_name') or 'there'},\n\n"
        f"We received a request to reset your {settings.app_name} password. "
        f"Use the link below to choose a new password:\n\n"
        f"{reset_link}\n\n"
        f"If the link does not work, use the following token when prompted: {token}\n\n"
        "If you did not request a reset you can ignore this email."
    )
    html_body = (
        f"<p>Hello {display_name},</p>"
        f"<p>We received a request to reset your {escape(settings.app_name)} password.</p>"
        f"<p><a href=\"{escape(reset_link)}\">Reset your password</a></p>"
        f"<p>If the link does not work, use this token when prompted: <code>{escape(token)}</code></p>"
        "<p>If you did not request a reset you can ignore this email.</p>"
    )
    try:
        sent, event_metadata = await email_service.send_email(
            subject=f"Reset your {settings.app_name} password",
            recipients=[user["email"]],
            text_body=text_body,
            html_body=html_body,
        )
        if not sent:
            logger.warning(
                "Password reset email skipped because SMTP is not configured",
                user_id=user["id"],
                event_id=(event_metadata or {}).get("id") if isinstance(event_metadata, dict) else None,
            )
    except email_service.EmailDispatchError as exc:  # pragma: no cover - log and continue
        logger.error(
            "Failed to dispatch password reset email",
            user_id=user["id"],
            error=str(exc),
        )


async def _process_password_reset_request(email: str) -> None:
    """Look up the account and send a reset link, off the request path."""
    try:
        user = await user_repo.get_user_by_email(email)
        if user and await sso_policy.password_login_allowed(user):
            await _issue_password_reset_email(user)
    except Exception as exc:  # pragma: no cover - background task, log and continue
        logger.error("Failed to process password reset request", error=str(exc))


PASSWORD_RESET_REQUESTED_DETAIL = "If the email is registered, reset instructions have been sent."


@router.post(
    "/password/forgot",
    response_model=PasswordResetStatus,
    summary="Request a password reset email",
)
async def password_forgot(
    payload: PasswordResetRequest,
    background_tasks: BackgroundTasks,
    _: None = Depends(require_database),
) -> Response:
    # The lookup, token and email all happen after the response is sent, so
    # neither the body nor the timing shows whether the email is registered.
    background_tasks.add_task(_process_password_reset_request, payload.email)
    return JSONResponse(
        content=PasswordResetStatus(detail=PASSWORD_RESET_REQUESTED_DETAIL).model_dump(mode="json"),
        background=background_tasks,
    )


@router.post(
    "/password/reset",
    response_model=PasswordResetStatus,
    summary="Reset a password using a valid token",
)
async def password_reset(
    payload: PasswordResetConfirm,
    request: Request,
    _: None = Depends(require_database),
) -> Response:
    record = await auth_repo.get_password_reset_token(payload.token)
    if not record or int(record.get("used", 0)) == 1:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid or expired token")

    expires_at = record.get("expires_at")
    if expires_at:
        expires_dt = ensure_datetime(expires_at)
        if datetime.utcnow() > expires_dt:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid or expired token")

    reset_user = await user_repo.get_user_by_id(int(record["user_id"]))
    if not reset_user:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid or expired token")
    if not await sso_policy.password_login_allowed(reset_user):
        return await _refuse_sso_required(
            request, reset_user, str(reset_user.get("email") or ""), authentication_method="password_reset"
        )

    await user_repo.set_user_password(record["user_id"], payload.password)
    await auth_repo.mark_password_reset_token_used(payload.token)
    # A reset is how users recover from a compromised account, so end every
    # existing session and retire any other outstanding reset links.
    await auth_repo.invalidate_password_reset_tokens_for_user(int(record["user_id"]))
    await auth_repo.deactivate_sessions_for_user(int(record["user_id"]))
    await _clear_login_failures(_account_lockout_identifier(str(reset_user.get("email") or "")))
    await audit_service.record(
        action="auth.password.reset",
        request=request,
        user_id=int(record["user_id"]),
        entity_type="user",
        entity_id=int(record["user_id"]),
        metadata={"outcome": "success"},
    )
    return PasswordResetStatus(detail="Password reset successful.")


@router.post(
    "/password/change",
    response_model=PasswordResetStatus,
    summary="Change the authenticated user's password",
)
async def change_password(
    payload: PasswordChangeRequest,
    request: Request,
    current_user: dict = Depends(get_current_user),
) -> PasswordResetStatus:
    await require_password_reauthentication(request, current_user, payload.current_password)

    if payload.current_password == payload.new_password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="New password must be different from the current password",
        )

    await user_repo.set_user_password(current_user["id"], payload.new_password)
    session = getattr(request.state, "session", None)
    await auth_repo.deactivate_sessions_for_user(
        int(current_user["id"]),
        except_session_id=getattr(session, "id", None),
    )
    await auth_repo.invalidate_password_reset_tokens_for_user(int(current_user["id"]))
    await audit_service.record(
        action="auth.password.change",
        request=request,
        user_id=int(current_user["id"]),
        entity_type="user",
        entity_id=int(current_user["id"]),
        metadata={"outcome": "success"},
    )
    return PasswordResetStatus(detail="Password updated successfully.")


@router.get(
    "/totp",
    response_model=TOTPListResponse,
    summary="List registered TOTP authenticators",
)
async def list_totp_devices(
    current_user: dict = Depends(get_current_user),
) -> TOTPListResponse:
    devices = await auth_repo.get_totp_authenticators(current_user["id"])
    return TOTPListResponse(
        items=[TOTPAuthenticator(id=device["id"], name=device["name"]) for device in devices]
    )


@router.post(
    "/totp/setup",
    response_model=TOTPSetupResponse,
    summary="Begin TOTP enrolment",
)
async def setup_totp(
    request: Request,
    session: SessionData = Depends(get_current_session),
    current_user: dict = Depends(get_current_user),
) -> TOTPSetupResponse:
    secret = pyotp.random_base32()
    totp = pyotp.TOTP(secret)
    provisioning_uri = totp.provisioning_uri(name=current_user["email"], issuer_name=settings.app_name)
    await session_manager.store_pending_totp_secret(session, secret)
    await audit_service.record(
        action="auth.mfa.enroll",
        request=request,
        user_id=int(current_user["id"]),
        entity_type="user",
        entity_id=int(current_user["id"]),
        metadata={"method": "totp", "stage": "begin"},
    )
    return TOTPSetupResponse(
        secret=secret,
        otpauth_url=provisioning_uri,
        qr_code_data_uri=_totp_qr_code_data_uri(provisioning_uri),
    )


@router.post(
    "/totp/verify",
    response_model=TOTPAuthenticator,
    summary="Verify and activate a TOTP authenticator",
)
async def verify_totp(
    payload: TOTPVerifyRequest,
    request: Request,
    session: SessionData = Depends(get_current_session),
    current_user: dict = Depends(get_current_user),
) -> TOTPAuthenticator:
    secret = session.pending_totp_secret
    if not secret:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="No pending TOTP secret")

    if await auth_repo.user_has_totp_authenticator(int(current_user["id"])):
        await require_password_reauthentication(request, current_user, payload.current_password or "")

    enrolment_step = _matching_totp_step(secret, payload.code, None)
    if enrolment_step is None:
        await audit_service.record(
            action="auth.mfa.verify",
            request=request,
            user_id=int(current_user["id"]),
            entity_type="user",
            entity_id=int(current_user["id"]),
            metadata={"method": "totp", "outcome": "failure"},
        )
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid TOTP code")

    name = payload.name or "Authenticator"
    # Record the enrolment code's step so it cannot also be used to sign in.
    authenticator = await auth_repo.create_totp_authenticator(
        user_id=current_user["id"], name=name, secret=secret, last_used_step=enrolment_step
    )
    await session_manager.clear_pending_totp_secret(session)
    await audit_service.record_create(
        action="auth.mfa.verify",
        request=request,
        user_id=int(current_user["id"]),
        entity_type="totp_authenticator",
        entity_id=int(authenticator["id"]),
        after={"name": authenticator["name"], "method": "totp"},
        metadata={"outcome": "success"},
    )
    return TOTPAuthenticator(id=authenticator["id"], name=authenticator["name"])


@router.delete(
    "/totp/{authenticator_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Remove a TOTP authenticator",
)
async def delete_totp(
    authenticator_id: int,
    payload: TOTPDeleteRequest,
    request: Request,
    current_user: dict = Depends(get_current_user),
) -> Response:
    await require_password_reauthentication(request, current_user, payload.current_password)
    if await auth_repo.count_totp_authenticators(current_user["id"]) <= 1:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="At least one authenticator is required for every account",
        )
    devices = await auth_repo.get_totp_authenticators(current_user["id"])
    existing = next((item for item in devices if int(item["id"]) == authenticator_id), None)
    if existing is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Authenticator not found")
    await auth_repo.delete_totp_authenticator(current_user["id"], authenticator_id)
    await audit_service.record_delete(
        action="auth.mfa.remove",
        request=request,
        user_id=int(current_user["id"]),
        entity_type="totp_authenticator",
        entity_id=authenticator_id,
        before={"name": existing.get("name"), "method": "totp"},
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/passkeys",
    response_model=PasskeyListResponse,
    summary="List registered passkeys",
)
async def list_passkeys(
    current_user: dict = Depends(get_current_user),
) -> PasskeyListResponse:
    items = await auth_repo.list_passkeys_for_user(int(current_user["id"]))
    return PasskeyListResponse(items=[_build_passkey_item(item) for item in items])


@router.post(
    "/passkeys/register/options",
    response_model=PasskeyChallengeResponse,
    summary="Begin passkey registration",
)
async def begin_passkey_registration(
    payload: PasskeyBeginRegistrationRequest,
    request: Request,
    session: SessionData = Depends(get_current_session),
    current_user: dict = Depends(get_current_user),
    _: None = Depends(require_database),
) -> PasskeyChallengeResponse:
    await require_password_reauthentication(request, current_user, payload.current_password)
    handle = await _ensure_passkey_user_handle(current_user)
    existing = await auth_repo.list_passkeys_for_user(int(current_user["id"]))
    try:
        options = passkeys_service.registration_options(
            user=current_user, user_handle=handle, existing_credentials=existing,
            origin=_passkey_request_origin(request),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Passkeys are not configured for this portal address") from exc
    await auth_repo.create_passkey_challenge(
        challenge_id=options["challenge_id"],
        ceremony="registration",
        challenge=options["challenge"],
        user_id=int(current_user["id"]),
        session_id=int(session.id),
        expires_at=options["expires_at"],
    )
    return PasskeyChallengeResponse(
        challenge_id=options["challenge_id"],
        public_key=options["public_key"],
        expires_at=options["expires_at"],
    )


@router.post(
    "/passkeys/register/verify",
    response_model=PasskeyItem,
    summary="Finish passkey registration",
)
async def finish_passkey_registration(
    payload: PasskeyFinishRegistrationRequest,
    request: Request,
    session: SessionData = Depends(get_current_session),
    current_user: dict = Depends(get_current_user),
    _: None = Depends(require_database),
) -> PasskeyItem:
    challenge = await auth_repo.get_passkey_challenge(payload.challenge_id)
    if not challenge:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Passkey registration has expired")
    consumed = await auth_repo.consume_passkey_challenge(
        challenge_id=payload.challenge_id,
        ceremony="registration",
        user_id=int(current_user["id"]),
        session_id=int(session.id),
    )
    if not consumed:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Passkey registration has expired")
    try:
        verified = passkeys_service.verify_registration(
            credential=payload.credential,
            expected_challenge=str(challenge["challenge"]),
            origin=_passkey_request_origin(request),
        )
        credential_id = _get_passkey_credential_id(payload.credential)
    except HTTPException:
        raise
    except Exception as exc:
        await audit_service.record(
            action="auth.passkey.register",
            user_id=int(current_user["id"]),
            metadata={"reason": "verification_failed", "outcome": "failure"},
            request=request,
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Passkey registration could not be verified",
        ) from exc
    existing = await auth_repo.get_passkey_by_credential_id(credential_id)
    if existing:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This passkey is already registered")
    try:
        created = await auth_repo.create_passkey(
            user_id=int(current_user["id"]),
            credential_id=credential_id,
            public_key=verified.credential_public_key,
            sign_count=int(verified.sign_count),
            transports=passkeys_service.parse_transports(payload.credential.get("response", {}).get("transports")),
            aaguid=str(verified.aaguid or ""),
            credential_device_type=getattr(verified.credential_device_type, "value", None),
            credential_backed_up=bool(verified.credential_backed_up),
            display_name=payload.name.strip(),
        )
    except Exception as exc:
        if "unique" in str(exc).lower() or "duplicate" in str(exc).lower():
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This passkey is already registered") from exc
        raise
    await audit_service.record_create(
        action="auth.passkey.register",
        request=request,
        user_id=int(current_user["id"]),
        entity_type="user_passkey",
        entity_id=int(created["id"]),
        after=_passkey_summary(created),
        metadata={"credential_id_hash": passkeys_service.credential_id_hash(credential_id), "outcome": "success"},
    )
    return _build_passkey_item(created)


@router.patch(
    "/passkeys/{passkey_id}",
    response_model=PasskeyItem,
    summary="Rename a passkey",
)
async def rename_passkey(
    passkey_id: int,
    payload: PasskeyRenameRequest,
    request: Request,
    current_user: dict = Depends(get_current_user),
) -> PasskeyItem:
    existing = await auth_repo.get_passkey_by_id(int(current_user["id"]), passkey_id)
    if not existing:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Passkey not found")
    updated = await auth_repo.update_passkey_name(int(current_user["id"]), passkey_id, payload.name.strip())
    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Passkey not found")
    await audit_service.record(
        action="auth.passkey.rename",
        request=request,
        user_id=int(current_user["id"]),
        entity_type="user_passkey",
        entity_id=passkey_id,
        before=_passkey_summary(existing),
        after=_passkey_summary(updated),
        metadata={"credential_id_hash": passkeys_service.credential_id_hash(str(updated["credential_id"]))},
    )
    return _build_passkey_item(updated)


@router.delete(
    "/passkeys/{passkey_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Remove a passkey",
)
async def delete_passkey(
    passkey_id: int,
    payload: PasskeyDeleteRequest,
    request: Request,
    current_user: dict = Depends(get_current_user),
) -> Response:
    existing = await auth_repo.get_passkey_by_id(int(current_user["id"]), passkey_id)
    if not existing:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Passkey not found")
    await require_password_reauthentication(request, current_user, payload.current_password)
    if await auth_repo.count_passkeys(int(current_user["id"])) <= 1:
        if admin_sign_in.passkey_policy_applies(current_user):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Super admins must have a passkey. Add another one before removing this one.",
            )
        has_fallback = bool(current_user.get("password_hash")) and bool(current_user.get("email"))
        if not has_fallback:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="You must keep another sign-in or recovery method before removing your final passkey",
            )
    await auth_repo.delete_passkey(int(current_user["id"]), passkey_id)
    await audit_service.record_delete(
        action="auth.passkey.remove",
        request=request,
        user_id=int(current_user["id"]),
        entity_type="user_passkey",
        entity_id=passkey_id,
        before=_passkey_summary(existing),
        metadata={"credential_id_hash": passkeys_service.credential_id_hash(str(existing["credential_id"]))},
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/passkeys/authenticate/options",
    response_model=PasskeyChallengeResponse,
    summary="Begin passkey authentication",
)
async def begin_passkey_authentication(
    request: Request,
    _: None = Depends(require_database),
) -> Response:
    browser_binding = _validated_passkey_login_cookie(request) or _new_passkey_login_binding()
    try:
        options = passkeys_service.authentication_options(origin=_passkey_request_origin(request))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Passkeys are not configured for this portal address") from exc
    await auth_repo.create_passkey_challenge(
        challenge_id=options["challenge_id"],
        ceremony="authentication",
        challenge=options["challenge"],
        browser_binding_hash=passkeys_service.browser_binding_hash(browser_binding),
        expires_at=options["expires_at"],
    )
    response = JSONResponse(
        content=PasskeyChallengeResponse(
            challenge_id=options["challenge_id"],
            public_key=options["public_key"],
            expires_at=options["expires_at"],
        ).model_dump(mode="json")
    )
    _set_passkey_login_cookie(response, request, browser_binding)
    return response


@router.post(
    "/passkeys/authenticate/verify",
    response_model=LoginResponse,
    summary="Finish passkey authentication",
)
async def finish_passkey_authentication(
    payload: PasskeyCredentialRequest,
    request: Request,
    _: None = Depends(require_database),
) -> Response:
    browser_binding = _validated_passkey_login_cookie(request)
    failure_detail = "Passkey sign-in failed. Use another sign-in option and try again."
    if not browser_binding:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=failure_detail)
    challenge = await auth_repo.get_passkey_challenge(payload.challenge_id)
    if not challenge:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=failure_detail)
    consumed = await auth_repo.consume_passkey_challenge(
        challenge_id=payload.challenge_id,
        ceremony="authentication",
        browser_binding_hash=passkeys_service.browser_binding_hash(browser_binding),
    )
    if not consumed:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=failure_detail)
    try:
        credential_id = _get_passkey_credential_id(payload.credential)
    except HTTPException:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=failure_detail) from None
    passkey = await auth_repo.get_passkey_by_credential_id(credential_id)
    if not passkey:
        await audit_service.record(
            action="auth.passkey.authenticate",
            user_id=None,
            metadata={"reason": "credential_not_found", "credential_id_hash": passkeys_service.credential_id_hash(credential_id), "outcome": "failure"},
            request=request,
        )
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=failure_detail)
    user = await user_repo.get_user_by_id(int(passkey["user_id"]))
    if not user or int(user.get("is_active", 1)) != 1:
        await audit_service.record(
            action="auth.passkey.authenticate",
            user_id=int(passkey["user_id"]),
            entity_type="user_passkey",
            entity_id=int(passkey["id"]),
            metadata={"reason": "account_ineligible", "credential_id_hash": passkeys_service.credential_id_hash(credential_id), "outcome": "failure"},
            request=request,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Passkey sign-in is not available for this account.",
        )
    try:
        verified = passkeys_service.verify_authentication(
            credential=payload.credential,
            expected_challenge=str(challenge["challenge"]),
            public_key=passkeys_service.base64url_to_bytes_safe(str(passkey.get("public_key") or "")),
            sign_count=int(passkey.get("sign_count") or 0),
            origin=_passkey_request_origin(request),
        )
    except Exception as exc:
        await audit_service.record(
            action="auth.passkey.authenticate",
            user_id=int(user["id"]),
            entity_type="user_passkey",
            entity_id=int(passkey["id"]),
            metadata={"reason": "verification_failed", "credential_id_hash": passkeys_service.credential_id_hash(credential_id), "outcome": "failure"},
            request=request,
        )
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=failure_detail) from exc
    await auth_repo.update_passkey_after_authentication(
        passkey_id=int(passkey["id"]),
        sign_count=int(verified.new_sign_count),
        credential_device_type=getattr(verified.credential_device_type, "value", None),
        credential_backed_up=bool(verified.credential_backed_up),
        last_used_at=datetime.utcnow(),
    )
    if not await sso_policy.password_login_allowed(user):
        return await _refuse_sso_required(
            request, user, str(user.get("email") or ""), authentication_method="passkey"
        )
    return await _complete_login_response(
        request=request,
        user=user,
        auth_method="passkey",
        passkey_record=passkey,
    )


def _set_sso_cookie(response: Response, request: Request, name: str, value: str, max_age: int) -> None:
    response.set_cookie(
        name,
        value,
        max_age=max_age,
        path="/",
        httponly=True,
        secure=_request_is_secure(request),
        samesite="lax",
    )


def _clear_sso_cookie(response: Response, request: Request, name: str) -> None:
    response.delete_cookie(
        name, path="/", httponly=True, secure=_request_is_secure(request), samesite="lax"
    )


def _sso_login_hint(email: str | None) -> str | None:
    candidate = str(email or "").strip()
    if not candidate or len(candidate) > 320 or "@" not in candidate:
        return None
    if any(char.isspace() or ord(char) < 0x20 or ord(char) == 0x7F for char in candidate):
        return None
    return candidate


def _sso_state(transaction_id: str) -> str:
    return oauth_state_serializer.dumps({"sso_transaction_id": transaction_id})


def _sso_failure(message: str) -> Response:
    return flash_redirect("/login", message, "error")


def _sso_pending_expired(value: Any) -> bool:
    try:
        expires_at = datetime.fromisoformat(str(value or ""))
    except ValueError:
        return True
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    return expires_at <= datetime.now(timezone.utc)


async def _finish_sso_login(
    request: Request,
    *,
    user: dict[str, Any],
    identity_id: Any,
    upn: Any,
    email: Any,
    next_path: str,
    mfa_satisfied_by: str,
    skip_totp_enrollment: bool,
    totp_devices: list[dict[str, Any]] | None = None,
) -> Response:
    response = await _complete_login_response(
        request=request,
        user=user,
        auth_method=sso_login.AUTHENTICATION_METHOD,
        totp_devices=totp_devices,
        skip_totp_enrollment=skip_totp_enrollment,
        redirect_to=next_path,
        extra_audit_metadata={"mfa_satisfied_by": mfa_satisfied_by},
    )
    if identity_id is not None:
        await sso_identity_repo.record_login(
            int(identity_id),
            upn=str(upn) if upn else None,
            email=str(email) if email else None,
            when=datetime.now(timezone.utc),
        )
    return response


async def _begin_sso_totp_step(
    request: Request,
    *,
    user: dict[str, Any],
    identity_id: Any,
    claims: dict[str, Any],
    next_path: str,
) -> Response:
    binding = secrets.token_urlsafe(32)
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=SSO_PENDING_TTL_SECONDS)
    pending_id = await m365_oauth_transactions.create(
        flow=_SSO_TOTP_FLOW,
        user_id=int(user["id"]),
        identity_id=identity_id,
        next_path=next_path,
        binding_hash=hashlib.sha256(binding.encode()).hexdigest(),
        upn=claims.get("preferred_username"),
        email=claims.get("email"),
        expires_at=expires_at.isoformat(),
    )
    token = oauth_state_serializer.dumps({"sso_pending_id": pending_id})
    response = RedirectResponse(
        url="/login/microsoft/verify?t=" + quote(token, safe=""),
        status_code=status.HTTP_303_SEE_OTHER,
    )
    _set_sso_cookie(response, request, SSO_PENDING_COOKIE, binding, SSO_PENDING_TTL_SECONDS)
    return response


async def _handle_sso_callback(
    request: Request, state_envelope: dict[str, Any], code: str | None, error: str | None
) -> Response:
    transaction_id = state_envelope.get("sso_transaction_id")
    transaction = None
    if isinstance(transaction_id, str) and transaction_id:
        # Consume first: the transaction is single-use whatever happens next.
        transaction = await m365_oauth_transactions.consume(transaction_id)
    if (
        not transaction
        or transaction.get("flow") != _SSO_LOGIN_FLOW
        or not sso_login.binding_matches(transaction, request.cookies.get(SSO_BINDING_COOKIE))
    ):
        _log_login_failure(request, "", "sso_state_rejected")
        return _sso_failure(SSO_EXPIRED_MESSAGE)

    if error:
        log_warning(
            "Microsoft sign-in returned an error",
            error=str(error)[:100],
            error_description=str(request.query_params.get("error_description") or "")[:500],
            ip=_client_ip(request),
        )
        return _sso_failure(SSO_MICROSOFT_FAILED_MESSAGE)
    if not code:
        _log_login_failure(request, "", "sso_missing_code")
        return _sso_failure(SSO_MICROSOFT_FAILED_MESSAGE)

    try:
        claims = await sso_login.redeem_code(transaction, code)
    except m365_service.M365Error as exc:
        log_warning(
            "Microsoft sign-in code redemption failed",
            error=str(exc),
            http_status=exc.http_status,
            ip=_client_ip(request),
        )
        return _sso_failure(SSO_MICROSOFT_FAILED_MESSAGE)

    try:
        outcome = await sso_login.resolve(claims, request=request)
    except m365_service.M365Error as exc:
        log_warning(
            "Microsoft sign-in directory check failed",
            **m365_service._safe_m365_error_fields(exc),
            ip=_client_ip(request),
        )
        return _sso_failure(SSO_MICROSOFT_FAILED_MESSAGE)
    except _SSO_INTEGRITY_ERRORS as exc:
        log_error("Microsoft sign-in account link conflicted", error=type(exc).__name__)
        return _sso_failure(sso_login.GENERIC_FAILURE)
    if outcome.failure or not outcome.user or not outcome.identity:
        _log_login_failure(request, "", "sso_" + str(outcome.failure or "unresolved"))
        return _sso_failure(outcome.message or sso_login.GENERIC_FAILURE)

    user = outcome.user
    identity_id = outcome.identity.get("id")
    next_path = _safe_redirect_target(str(transaction.get("next_path") or ""), fallback="/")
    if outcome.mfa_satisfied:
        return await _finish_sso_login(
            request,
            user=user,
            identity_id=identity_id,
            upn=claims.get("preferred_username"),
            email=claims.get("email"),
            next_path=next_path,
            mfa_satisfied_by="microsoft",
            skip_totp_enrollment=True,
        )
    totp_devices = await auth_repo.get_totp_authenticators(user["id"])
    if totp_devices:
        return await _begin_sso_totp_step(
            request, user=user, identity_id=identity_id, claims=claims, next_path=next_path
        )
    # No second factor anywhere: sign in and keep the forced enrolment.
    return await _finish_sso_login(
        request,
        user=user,
        identity_id=identity_id,
        upn=claims.get("preferred_username"),
        email=claims.get("email"),
        next_path=next_path,
        mfa_satisfied_by="none",
        skip_totp_enrollment=False,
        totp_devices=totp_devices,
    )


async def complete_sso_callback(
    request: Request, state_envelope: dict[str, Any], code: str | None, error: str | None
) -> Response:
    """Finish Microsoft sign-in for ``/m365/callback`` (called by ``app.main``)."""
    try:
        response = await _handle_sso_callback(request, state_envelope, code, error)
    except Exception as exc:  # clear the binding cookie in every outcome
        log_error("Microsoft sign-in callback failed", error_type=type(exc).__name__)
        response = _sso_failure(SSO_MICROSOFT_FAILED_MESSAGE)
    _clear_sso_cookie(response, request, SSO_BINDING_COOKIE)
    return response


async def _sso_identity_still_valid(user: dict[str, Any], identity_id: Any) -> bool:
    identity = await sso_identity_repo.get_for_user(int(user["id"]), sso_login.PROVIDER)
    if not identity or identity_id is None or str(identity.get("id")) != str(identity_id):
        return False
    tenant_id = str(identity.get("tenant_id") or "").strip().lower()
    if not tenant_id:
        return False
    tenant_companies = {int(c) for c in await sso_policy.companies_for_tenant(tenant_id)}
    return bool(await sso_policy.user_company_ids(user) & tenant_companies)


async def _handle_sso_totp(request: Request, token: str, code: str) -> Response:
    envelope: Any = None
    if token:
        try:
            envelope = oauth_state_serializer.loads(token)
        except BadSignature:
            envelope = None
    pending_id = envelope.get("sso_pending_id") if isinstance(envelope, dict) else None
    transaction = None
    if isinstance(pending_id, str) and pending_id:
        transaction = await m365_oauth_transactions.consume(pending_id)
    if (
        not transaction
        or transaction.get("flow") != _SSO_TOTP_FLOW
        or not sso_login.binding_matches(transaction, request.cookies.get(SSO_PENDING_COOKIE))
        or _sso_pending_expired(transaction.get("expires_at"))
    ):
        _log_login_failure(request, "", "sso_totp_state_rejected")
        return _sso_failure(SSO_EXPIRED_MESSAGE)

    user = await user_repo.get_user_by_id(int(transaction.get("user_id") or 0))
    if not user or int(user.get("is_active", 0)) != 1:
        return _sso_failure(sso_login.GENERIC_FAILURE)

    # Counted apart from password sign-in: only someone who has already signed
    # in to Microsoft gets here, so strangers cannot use up these attempts.
    account_identifier = f"sso-totp:{int(user['id'])}"
    if await _is_locked_out(account_identifier):
        _log_login_failure(request, user["email"], "account_locked")
        return _sso_failure(SSO_INVALID_TOTP_MESSAGE)

    totp_devices = await auth_repo.get_totp_authenticators(user["id"])
    if not totp_devices or not await _verify_and_claim_totp(totp_devices, code):
        await _record_login_failure(account_identifier)
        _log_login_failure(request, user["email"], "invalid_totp")
        await audit_service.record(
            action="auth.login.fail",
            request=request,
            user_id=int(user["id"]),
            entity_type="user",
            entity_id=int(user["id"]),
            metadata={
                "authentication_method": sso_login.AUTHENTICATION_METHOD,
                "outcome": "failure",
                "reason": "invalid_totp",
            },
        )
        return _sso_failure(SSO_INVALID_TOTP_MESSAGE)

    # The link or company access may have changed while the code was typed.
    if not await _sso_identity_still_valid(user, transaction.get("identity_id")):
        _log_login_failure(request, user["email"], "sso_identity_changed")
        return _sso_failure(sso_login.GENERIC_FAILURE)

    await _clear_login_failures(account_identifier)
    return await _finish_sso_login(
        request,
        user=user,
        identity_id=transaction.get("identity_id"),
        upn=transaction.get("upn"),
        email=transaction.get("email"),
        next_path=_safe_redirect_target(str(transaction.get("next_path") or ""), fallback="/"),
        mfa_satisfied_by="myportal_totp",
        skip_totp_enrollment=True,
        totp_devices=totp_devices,
    )


@router.post(
    "/microsoft/discover",
    response_model=SSODiscoverResponse,
    summary="Report whether Microsoft sign-in applies to an email address",
)
async def discover_microsoft_sign_in(
    payload: SSODiscoverRequest,
    request: Request,
    _: None = Depends(require_database),
) -> SSODiscoverResponse:
    allowed = await auth_repo.register_login_attempt(
        "sso-discover:" + _client_ip(request),
        window_seconds=LOGIN_RATE_LIMIT_WINDOW,
        max_attempts=SSO_RATE_LIMIT_ATTEMPTS,
    )
    if not allowed:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="Too many requests")
    return SSODiscoverResponse(sso=await sso_policy.discover(payload.email))


@router.get(
    "/microsoft/start",
    summary="Begin Microsoft 365 sign-in",
    status_code=status.HTTP_303_SEE_OTHER,
    response_class=RedirectResponse,
)
async def start_microsoft_sign_in(
    request: Request,
    email: str | None = Query(default=None, max_length=320),
    next_path: str | None = Query(default=None, alias="next", max_length=2048),
    _: None = Depends(require_database),
) -> Response:
    allowed = await auth_repo.register_login_attempt(
        "sso-start:" + _client_ip(request),
        window_seconds=LOGIN_RATE_LIMIT_WINDOW,
        max_attempts=SSO_RATE_LIMIT_ATTEMPTS,
    )
    if not allowed:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="Too many sign-in attempts")
    try:
        result = await sso_login.start(
            redirect_uri=m365_service.build_m365_redirect_uri(request),
            login_hint=_sso_login_hint(email),
            next_path=_safe_redirect_target(next_path or "", fallback="/"),
            state_from_transaction=_sso_state,
        )
    except m365_service.M365Error as exc:
        log_error("Microsoft sign-in could not start", error=str(exc))
        return _sso_failure(SSO_UNAVAILABLE_MESSAGE)
    response = RedirectResponse(url=result.authorize_url, status_code=status.HTTP_303_SEE_OTHER)
    _set_sso_cookie(
        response, request, SSO_BINDING_COOKIE, result.binding, m365_oauth_transactions.TTL_SECONDS
    )
    return response


@router.post(
    "/microsoft/totp",
    summary="Complete Microsoft sign-in with an authenticator code",
    status_code=status.HTTP_303_SEE_OTHER,
    response_class=RedirectResponse,
)
async def complete_microsoft_totp(
    request: Request,
    _: None = Depends(require_database),
) -> Response:
    try:
        form = await request.form()
        token = form.get("t")
        code = form.get("code")
        response = await _handle_sso_totp(
            request,
            token if isinstance(token, str) else "",
            code.strip() if isinstance(code, str) else "",
        )
    except Exception as exc:  # clear the pending cookie in every outcome
        log_error("Microsoft sign-in authenticator step failed", error_type=type(exc).__name__)
        response = _sso_failure(SSO_MICROSOFT_FAILED_MESSAGE)
    _clear_sso_cookie(response, request, SSO_PENDING_COOKIE)
    return response
