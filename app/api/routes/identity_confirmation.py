"""Confirm who is at the keyboard before a risky action.

See :mod:`app.security.action_confirmation` for what needs it.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field

from app.api.dependencies.auth import get_current_session, get_current_user
from app.api.routes import auth as auth_routes
from app.repositories import auth as auth_repo
from app.repositories import users as user_repo
from app.schemas.auth import PasskeyChallengeResponse, PasskeyCredentialRequest
from app.security import action_confirmation
from app.security.session import SessionData, session_manager
from app.services import audit as audit_service
from app.services import passkeys as passkeys_service

router = APIRouter(prefix="/auth/confirm", tags=["Auth"])

CEREMONY = "confirmation"
_PASSKEY_FAILED = "That passkey couldn't be checked. Try again, or use a code."


class ConfirmationStatus(BaseModel):
    required: bool = Field(description="Whether risky actions need confirming on this portal.")
    confirmed: bool
    confirmed_until: datetime | None = None
    passkey_available: bool
    code_available: bool


class ConfirmationCode(BaseModel):
    code: str = Field(min_length=6, max_length=12)


async def _status(session: SessionData) -> ConfirmationStatus:
    person_id = action_confirmation.confirming_user_id(session)
    until = action_confirmation.confirmed_until(session)
    return ConfirmationStatus(
        required=action_confirmation.is_enabled(),
        confirmed=until is not None,
        confirmed_until=until,
        passkey_available=await auth_repo.count_passkeys(person_id) > 0,
        code_available=await auth_repo.user_has_totp_authenticator(person_id),
    )


async def _confirmed(request: Request, session: SessionData, *, method: str) -> None:
    await session_manager.mark_confirmed(session)
    person_id = action_confirmation.confirming_user_id(session)
    await audit_service.record(
        action="auth.identity.confirm",
        request=request,
        user_id=session.user_id,
        entity_type="user",
        entity_id=person_id,
        metadata={"method": method, "outcome": "success"},
    )


async def confirm_with_code(request: Request, session: SessionData, code: str) -> None:
    """Confirm with an authenticator code, or raise.

    Wrong codes share the count of wrong re-entered passwords, so a stolen
    session cannot be used to guess either without being signed out.
    """
    person_id = action_confirmation.confirming_user_id(session)
    identifier = f"reauth:session:{session.id}"
    within_limit = await auth_repo.register_login_attempt(
        identifier,
        window_seconds=auth_routes.REAUTHENTICATION_WINDOW,
        max_attempts=auth_routes.REAUTHENTICATION_ATTEMPTS,
    )
    devices = await auth_repo.get_totp_authenticators(person_id) if within_limit else []
    if devices and await auth_routes._verify_and_claim_totp(devices, code.replace(" ", "")):
        await auth_repo.clear_login_attempts(identifier)
        await _confirmed(request, session, method="totp")
        return
    await auth_routes.refuse_reauthentication(
        request,
        {"id": session.user_id},
        identifier,
        wrong="That code is wrong or has been used. Wait for a new one and try again.",
        too_many="Too many wrong codes. You have been signed out. Please sign in again.",
        reason="too_many_wrong_codes",
    )


@router.get("", response_model=ConfirmationStatus, summary="Check whether you have confirmed it's you")
async def confirmation_status(
    session: SessionData = Depends(get_current_session),
    _user: dict[str, Any] = Depends(get_current_user),
) -> ConfirmationStatus:
    return await _status(session)


@router.post("/code", response_model=ConfirmationStatus, summary="Confirm it's you with an authenticator code")
async def confirm_code(
    payload: ConfirmationCode,
    request: Request,
    session: SessionData = Depends(get_current_session),
    _user: dict[str, Any] = Depends(get_current_user),
) -> ConfirmationStatus:
    await confirm_with_code(request, session, payload.code)
    return await _status(session)


@router.post(
    "/passkey/options",
    response_model=PasskeyChallengeResponse,
    summary="Begin confirming it's you with a passkey",
)
async def begin_passkey_confirmation(
    request: Request,
    session: SessionData = Depends(get_current_session),
    _user: dict[str, Any] = Depends(get_current_user),
) -> PasskeyChallengeResponse:
    person_id = action_confirmation.confirming_user_id(session)
    passkeys = await auth_repo.list_passkeys_for_user(person_id)
    if not passkeys:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="You have no passkeys yet. Use a code.")
    try:
        options = passkeys_service.authentication_options(
            origin=auth_routes._passkey_request_origin(request), credentials=passkeys
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Passkeys are not configured for this portal address"
        ) from exc
    await auth_repo.create_passkey_challenge(
        challenge_id=options["challenge_id"],
        ceremony=CEREMONY,
        challenge=options["challenge"],
        user_id=person_id,
        session_id=int(session.id),
        expires_at=options["expires_at"],
    )
    return PasskeyChallengeResponse(
        challenge_id=options["challenge_id"],
        public_key=options["public_key"],
        expires_at=options["expires_at"],
    )


@router.post(
    "/passkey/verify", response_model=ConfirmationStatus, summary="Finish confirming it's you with a passkey"
)
async def finish_passkey_confirmation(
    payload: PasskeyCredentialRequest,
    request: Request,
    session: SessionData = Depends(get_current_session),
    _user: dict[str, Any] = Depends(get_current_user),
) -> ConfirmationStatus:
    person_id = action_confirmation.confirming_user_id(session)
    challenge = await auth_repo.get_passkey_challenge(payload.challenge_id)
    if not challenge or not await auth_repo.consume_passkey_challenge(
        challenge_id=payload.challenge_id, ceremony=CEREMONY, user_id=person_id, session_id=int(session.id)
    ):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="That request has expired. Try again.")
    passkey = await auth_repo.get_passkey_by_credential_id(auth_routes._get_passkey_credential_id(payload.credential))
    person = await user_repo.get_user_by_id(person_id)
    verified = None
    if person and passkey and int(passkey["user_id"]) == person_id:
        try:
            verified = passkeys_service.verify_authentication(
                credential=payload.credential,
                expected_challenge=str(challenge["challenge"]),
                public_key=passkeys_service.base64url_to_bytes_safe(str(passkey.get("public_key") or "")),
                sign_count=int(passkey.get("sign_count") or 0),
                origin=auth_routes._passkey_request_origin(request),
            )
        except Exception:  # noqa: BLE001 - any failure to verify is a refusal
            verified = None
    if verified is None:
        await audit_service.record(
            action="auth.identity.confirm",
            request=request,
            user_id=session.user_id,
            entity_type="user",
            entity_id=person_id,
            metadata={"method": "passkey", "outcome": "failure"},
        )
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=_PASSKEY_FAILED)
    await auth_repo.update_passkey_after_authentication(
        passkey_id=int(passkey["id"]),
        sign_count=int(verified.new_sign_count),
        credential_device_type=getattr(verified.credential_device_type, "value", None),
        credential_backed_up=bool(verified.credential_backed_up),
        last_used_at=datetime.utcnow(),
    )
    await _confirmed(request, session, method="passkey")
    return await _status(session)
