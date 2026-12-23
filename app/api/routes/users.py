from __future__ import annotations

from contextlib import suppress
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse, RedirectResponse

from app.api.dependencies.auth import get_current_user, require_super_admin
from app.api.dependencies.database import require_database
from app.core.legal import LEGAL_POLICIES_UPDATED
from app.repositories import company_memberships as membership_repo
from app.repositories import roles as role_repo
from app.repositories import sidebar_preferences as sidebar_preferences_repo
from app.repositories import user_preferences as user_preferences_repo
from app.repositories import users as user_repo
from app.schemas.users import UserCreate, UserResponse, UserUpdate
from app.security.profile_access import require_profile_technician_tools
from app.services import ai_opt_out
from app.services import audit as audit_service
from app.services import security_alerts

router = APIRouter(prefix="/api/users", tags=["Users"])


# Fields that we never want to leak into audit_logs even via "after" snapshots.
_USER_SENSITIVE_FIELDS: tuple[str, ...] = (
    "password",
    "password_hash",
    "totp_secret",
)


def _audit_user_view(user: dict | None) -> dict | None:
    """Return a copy of a user record with sensitive fields stripped."""

    if not user:
        return None
    return {key: value for key, value in user.items() if key not in _USER_SENSITIVE_FIELDS}


@router.get("/me/sidebar-preferences", response_model=dict[str, Any])
async def get_my_sidebar_preferences(
    _: None = Depends(require_database),
    current_user: dict = Depends(get_current_user),
):
    return await sidebar_preferences_repo.get_user_sidebar_preferences(int(current_user["id"]))


@router.put("/me/sidebar-preferences", response_model=dict[str, Any])
async def update_my_sidebar_preferences(
    payload: dict,
    _: None = Depends(require_database),
    current_user: dict = Depends(get_current_user),
):
    return await sidebar_preferences_repo.upsert_user_sidebar_preferences(
        int(current_user["id"]),
        payload,
    )


@router.delete("/me/sidebar-preferences", response_model=dict[str, Any])
async def reset_my_sidebar_preferences(
    _: None = Depends(require_database),
    current_user: dict = Depends(get_current_user),
):
    return await sidebar_preferences_repo.reset_user_sidebar_preferences(int(current_user["id"]))


@router.get("/me/preferences")
async def get_my_preference(
    key: str = Query(..., min_length=1, max_length=190),
    _: None = Depends(require_database),
    current_user: dict = Depends(get_current_user),
):
    """Return the current user's value for a single UI preference key.

    ``exists`` is false when nothing is stored yet; ``is_modified`` is true
    once the user has changed the preference away from the page default.
    """
    try:
        user_preferences_repo.validate_key(key)
    except user_preferences_repo.InvalidPreferenceKey:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid preference key")
    record = await user_preferences_repo.get_preference_record(int(current_user["id"]), key)
    if record is None:
        return {"key": key, "value": None, "is_modified": False, "exists": False}
    return {"key": key, "value": record["value"], "is_modified": record["is_modified"], "exists": True}


@router.put("/me/preferences")
async def update_my_preference(
    payload: dict[str, Any] = Body(...),
    _: None = Depends(require_database),
    current_user: dict = Depends(get_current_user),
):
    """Upsert a single UI preference for the current user.

    Body: ``{"key": "<area>:<id>:<aspect>", "value": <jsonable>,
    "modified": <bool, default true>, "seed": <bool, default false>}``

    ``modified`` records whether the value is the user's own change (true) or
    the page default (false). With ``seed`` true the value is only stored when
    the user has nothing saved yet, so an existing layout is never replaced;
    the response always describes what is stored.
    """
    if not isinstance(payload, dict):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid payload")
    key = payload.get("key")
    value = payload.get("value")
    modified = payload.get("modified", True)
    seed = payload.get("seed", False)
    if not isinstance(modified, bool) or not isinstance(seed, bool):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid payload")
    try:
        user_preferences_repo.validate_key(key)
    except user_preferences_repo.InvalidPreferenceKey:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid preference key")
    user_id = int(current_user["id"])
    try:
        if seed:
            record = await user_preferences_repo.seed_preference(
                user_id, key, value, is_modified=modified
            )
            return {"key": key, "value": record["value"], "is_modified": record["is_modified"]}
        stored = await user_preferences_repo.set_preference(user_id, key, value, is_modified=modified)
    except user_preferences_repo.InvalidPreferenceValue as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    return {"key": key, "value": stored, "is_modified": modified}


@router.delete("/me/preferences", status_code=status.HTTP_204_NO_CONTENT)
async def delete_my_preference(
    key: str = Query(..., min_length=1, max_length=190),
    _: None = Depends(require_database),
    current_user: dict = Depends(get_current_user),
):
    try:
        user_preferences_repo.validate_key(key)
    except user_preferences_repo.InvalidPreferenceKey:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid preference key")
    await user_preferences_repo.delete_preference(int(current_user["id"]), key)
    return None


@router.post("/me/policies/accept")
async def accept_policies(
    request: Request,
    _: None = Depends(require_database),
    current_user: dict = Depends(get_current_user),
):
    """Record that the current user has accepted the latest legal policy version.

    Works as both a plain form POST (redirects back to the referring page so
    the banner disappears on the next render) and a JSON API call (returns a
    JSON response) for JS-enhanced in-place dismissal.
    """
    user = await user_repo.get_user_by_id(int(current_user["id"]))
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    before_version = user.get("policies_accepted_version")
    await user_repo.update_user(
        int(current_user["id"]),
        policies_accepted_version=LEGAL_POLICIES_UPDATED,
        policies_accepted_at=datetime.utcnow(),
    )
    await audit_service.record(
        action="user.policies.accept",
        request=request,
        user_id=int(current_user["id"]),
        entity_type="user",
        entity_id=int(current_user["id"]),
        before={"policies_accepted_version": before_version},
        after={"policies_accepted_version": LEGAL_POLICIES_UPDATED},
        metadata={"policies_version": LEGAL_POLICIES_UPDATED},
    )

    # Plain form POST (no JS): redirect back to the referring page so the
    # banner disappears when the page re-renders with the updated user row.
    sec_fetch_mode = request.headers.get("sec-fetch-mode", "").lower()
    accept_header = request.headers.get("accept", "").lower()
    is_browser_nav = sec_fetch_mode == "navigate" or (
        not sec_fetch_mode and "text/html" in accept_header
    )
    if is_browser_nav:
        referer = request.headers.get("referer")
        redirect_url = "/"
        if referer:
            try:
                parts = urlsplit(referer)
                if not parts.netloc or parts.netloc == request.url.netloc:
                    redirect_url = parts.path or "/"
                    if parts.query:
                        redirect_url += "?" + parts.query
            except ValueError:
                # Malformed Referer: keep the default redirect target.
                pass
        return RedirectResponse(url=redirect_url, status_code=status.HTTP_303_SEE_OTHER)

    return JSONResponse(content={"ok": True, "policies_accepted_version": LEGAL_POLICIES_UPDATED})


@router.get("", response_model=list[UserResponse])
async def list_users(
    _: None = Depends(require_database),
    __: dict = Depends(require_super_admin),
):
    rows = await user_repo.list_users()
    return rows


@router.post("", response_model=UserResponse, status_code=status.HTTP_201_CREATED)
async def create_user(
    payload: UserCreate,
    request: Request,
    _: None = Depends(require_database),
    current_user: dict = Depends(require_super_admin),
):
    existing = await user_repo.get_user_by_email(payload.email)
    if existing:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Email already registered")
    created = await user_repo.create_user(
        email=payload.email,
        password=payload.password,
        first_name=payload.first_name,
        last_name=payload.last_name,
        mobile_phone=payload.mobile_phone,
        company_id=payload.company_id,
    )
    if payload.company_id:
        with suppress(Exception):
            existing = await membership_repo.get_membership_by_company_user(
                payload.company_id, created["id"]
            )
            if not existing:
                default_role = await role_repo.get_role_by_name("Member")
                if default_role:
                    await membership_repo.create_membership(
                        company_id=payload.company_id,
                        user_id=created["id"],
                        role_id=default_role["id"],
                        status="active",
                    )
    await audit_service.record(
        action="user.create",
        request=request,
        user_id=int(current_user["id"]),
        entity_type="user",
        entity_id=int(created["id"]) if created.get("id") is not None else None,
        before=None,
        after=_audit_user_view(created),
        metadata={"company_id": payload.company_id} if payload.company_id else None,
    )
    return created


@router.get("/{user_id}", response_model=UserResponse)
async def get_user(
    user_id: int,
    _: None = Depends(require_database),
    current_user: dict = Depends(get_current_user),
):
    if current_user["id"] != user_id and not current_user.get("is_super_admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")
    user = await user_repo.get_user_by_id(user_id)
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    return user


@router.patch("/{user_id}", response_model=UserResponse)
async def update_user(
    user_id: int,
    payload: UserUpdate,
    request: Request,
    _: None = Depends(require_database),
    current_user: dict = Depends(get_current_user),
):
    if current_user["id"] != user_id and not current_user.get("is_super_admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")
    user = await user_repo.get_user_by_id(user_id)
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    data = payload.model_dump(exclude_unset=True)
    if {"mobile_phone", "booking_link_url", "email_signature", "matrix_user_id"}.intersection(data):
        await require_profile_technician_tools(request, current_user)
    if not current_user.get("is_super_admin"):
        # A user's default company decides which tenant their session opens
        # in, so only super admins may change it.
        data.pop("is_super_admin", None)
        data.pop("company_id", None)
    requested_opt_out = data.pop("ai_opt_out", None)
    updated = await user_repo.update_user(user_id, **data)
    metadata: dict[str, object] | None = None
    if "is_super_admin" in data and bool(user.get("is_super_admin")) != bool(data["is_super_admin"]):
        metadata = {"role_changed": True}
        if data["is_super_admin"]:
            security_alerts.super_admin_added(actor_id=int(current_user["id"]), user_id=user_id)
    if data or requested_opt_out is None:
        await audit_service.record(
            action="user.update",
            request=request,
            user_id=int(current_user["id"]),
            entity_type="user",
            entity_id=user_id,
            before=_audit_user_view(user),
            after=_audit_user_view(updated),
            metadata=metadata,
        )
    if requested_opt_out is not None:
        opted = await ai_opt_out.set_user_ai_opt_out(updated, bool(requested_opt_out))
        if opted is not None:
            changed_by_self = int(current_user["id"]) == user_id
            await audit_service.record(
                action="user.ai_opt_out" if requested_opt_out else "user.ai_opt_in",
                request=request,
                user_id=int(current_user["id"]),
                entity_type="user",
                entity_id=user_id,
                before=ai_opt_out.audit_snapshot(updated),
                after=ai_opt_out.audit_snapshot(opted),
                metadata={
                    "changed_by_self": changed_by_self,
                    "source": "profile" if changed_by_self else "admin_api",
                },
            )
            updated = opted
    return updated


@router.delete("/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_user(
    user_id: int,
    request: Request,
    _: None = Depends(require_database),
    current_user: dict = Depends(require_super_admin),
):
    user = await user_repo.get_user_by_id(user_id)
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    await user_repo.delete_user(user_id)
    await audit_service.record(
        action="user.delete",
        request=request,
        user_id=int(current_user["id"]),
        entity_type="user",
        entity_id=user_id,
        before=_audit_user_view(user),
        after=None,
    )
    return None
