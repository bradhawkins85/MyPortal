from __future__ import annotations

from datetime import datetime
from typing import Any, Literal, Optional

from pydantic import AliasChoices, BaseModel, ConfigDict, EmailStr, Field, field_validator

from app.schemas.users import UserResponse


class RegistrationRequest(BaseModel):
    email: EmailStr
    # Unified password policy: minimum 12 characters (matches change/reset),
    # with a generous maximum of 128 to prevent DoS on the bcrypt pre-hash and
    # to give a sensible upper UX bound. The code hashes with SHA-256 before
    # bcrypt so the 72-byte bcrypt limit is not a correctness issue.
    password: str = Field(min_length=12, max_length=128)
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    mobile_phone: Optional[str] = None
    company_id: Optional[int] = None
    setup_code: str = Field(
        default="",
        max_length=64,
        description=(
            "Needed only for the first account. Run ``python manage.py setup-code`` "
            "on the server to see it."
        ),
    )
    #: The user must tick the policy-agreement checkbox before an account can
    #: be created.  Defaults to ``False`` so a missing field is treated as
    #: "not accepted" and the route returns a 400.
    accept_policies: bool = False


class SSODiscoverRequest(BaseModel):
    email: str = Field(default="", max_length=320, description="Address typed on the sign-in page.")


class SSODiscoverResponse(BaseModel):
    sso: Literal["off", "optional", "required"] = Field(
        description="Whether Microsoft sign-in is off, offered, or required for the address's organisation."
    )


class LoginRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    email: EmailStr
    password: str
    totp_code: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("totp_code", "totpCode", "totp"),
        serialization_alias="totp_code",
        description=(
            "6-digit authenticator code. Accepts `totp_code`, `totpCode`, or `totp` keys "
            "and ignores internal whitespace."
        ),
    )

    @field_validator("totp_code")
    @classmethod
    def _normalise_totp_code(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None

        normalised = "".join(value.split())
        if not normalised:
            return None
        if not normalised.isdigit():
            raise ValueError("TOTP code must contain only digits")
        return normalised


class SessionInfo(BaseModel):
    id: int
    user_id: int
    created_at: datetime
    expires_at: datetime
    last_seen_at: datetime
    ip_address: Optional[str] = None
    user_agent: Optional[str] = None
    csrf_token: str
    active_company_id: Optional[int] = None
    impersonator_user_id: Optional[int] = None
    impersonator_session_id: Optional[int] = None
    impersonation_started_at: Optional[datetime] = None


class LoginResponse(BaseModel):
    session: SessionInfo
    user: UserResponse
    requires_totp_enrollment: bool = False
    redirect: Optional[str] = None


class RegistrationPendingResponse(BaseModel):
    detail: str
    verification_required: bool = True


class RegistrationConflictResponse(BaseModel):
    detail: str
    account_setup_reset_available: bool | None = None


class SessionResponse(LoginResponse):
    pass


class ImpersonationRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    user_id: int = Field(
        validation_alias=AliasChoices("user_id", "userId"),
        serialization_alias="user_id",
        description="Identifier of the user to impersonate.",
        ge=1,
    )


class PasswordResetRequest(BaseModel):
    email: EmailStr


class PasswordResetConfirm(BaseModel):
    token: str
    password: str = Field(min_length=12, max_length=128)


class PasswordResetStatus(BaseModel):
    detail: str


class PasswordChangeRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(
        min_length=12,
        max_length=128,
        description="New password. Must differ from the current password and contain at least 12 characters.",
    )


class TOTPSetupResponse(BaseModel):
    secret: str
    otpauth_url: str
    qr_code_data_uri: str


class TOTPVerifyRequest(BaseModel):
    code: str
    name: Optional[str] = None
    # Required when the account already has an authenticator, so a stolen
    # session cannot silently add a second factor the attacker controls.
    current_password: Optional[str] = Field(default=None, max_length=128)


class TOTPDeleteRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=128)


class TOTPAuthenticator(BaseModel):
    id: int
    name: str


class TOTPListResponse(BaseModel):
    items: list[TOTPAuthenticator]


class PasskeyBeginRegistrationRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=128)


class PasskeyCredentialRequest(BaseModel):
    challenge_id: str = Field(min_length=1, max_length=64)
    credential: dict[str, Any]


class PasskeyFinishRegistrationRequest(PasskeyCredentialRequest):
    name: str = Field(min_length=1, max_length=100)


class PasskeyItem(BaseModel):
    id: int
    name: str
    created_at: datetime
    last_used_at: Optional[datetime] = None
    transports: list[str] = []
    credential_device_type: Optional[str] = None
    credential_backed_up: bool = False


class PasskeyListResponse(BaseModel):
    items: list[PasskeyItem]


class PasskeyChallengeResponse(BaseModel):
    challenge_id: str
    public_key: dict[str, Any]
    expires_at: datetime


class PasskeyRenameRequest(BaseModel):
    name: str = Field(min_length=1, max_length=100)


class PasskeyDeleteRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=128)
