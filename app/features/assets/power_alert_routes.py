"""The asset page's *Power-on alert* section and its API.

* ``POST /assets/{asset_id}/power-on-alert`` save the section's form
* ``GET``/``PUT``/``DELETE /api/assets/{asset_id}/power-on-alert`` the settings
* ``GET /api/assets/{asset_id}/power-on-alert/people`` who can be chosen

All need asset write access and an admin or technician role, in the asset's
own company. See :mod:`app.services.asset_power_alerts` for how alerts work.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from itertools import zip_longest
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response, status
from pydantic import BaseModel, Field

from app.core.logging import log_warning
from app.features.assets import routes as asset_routes
from app.repositories import asset_power_alerts as repo
from app.repositories import assets as asset_repo
from app.repositories import companies as companies_repo
from app.services import asset_power_alerts as alerts
from app.services import audit as audit_service

router = APIRouter(tags=["Assets"])


class PowerAlertContact(BaseModel):
    name: str | None = Field(default=None, max_length=255)
    email: str | None = Field(default=None, max_length=255)
    mobile: str | None = Field(default=None, max_length=64)


class PowerAlertInput(BaseModel):
    mode: str = Field(default="off", description="off, once (next time only) or always (every time)")
    min_offline_minutes: int = Field(
        default=alerts.DEFAULT_OFFLINE_MINUTES,
        description="How long the device must have been offline: 5, 15, 60, 240, 1440 or 10080",
    )
    channels: list[str] = Field(default_factory=list, max_length=10, description="in_app, email, sms, ntfy")
    user_ids: list[int] = Field(default_factory=list, max_length=100, description="Portal staff")
    staff_ids: list[int] = Field(default_factory=list, max_length=100, description="Contacts at the asset's company")
    contacts: list[PowerAlertContact] = Field(default_factory=list, max_length=100, description="Other people")


class ChannelResult(BaseModel):
    sent: int = 0
    failed: int = 0
    missing: int = Field(default=0, description="Recipients with no address for this channel")


class LastAlert(BaseModel):
    at: str
    channels: dict[str, ChannelResult]


class PowerAlert(PowerAlertInput):
    last_alert: LastAlert | None = None


class PersonOption(BaseModel):
    id: int
    name: str
    email: str
    has_mobile: bool


class PeopleOptions(BaseModel):
    users: list[PersonOption]
    contacts: list[PersonOption]


async def _manage(request: Request, asset_id: int) -> tuple[Mapping[str, Any], Mapping[str, Any], Response | None]:
    """The signed-in user and the asset, or the redirect to sign in."""
    user, _company, company_id, redirect = await asset_routes._asset_manage_context(request, asset_id)
    if redirect:
        return {}, {}, redirect
    asset = await asset_repo.get_asset_by_id(asset_id)
    if not asset or int(asset.get("company_id") or 0) != company_id:
        raise HTTPException(status_code=404, detail="Asset not found")
    return user, asset, None


async def _api_manage(request: Request, asset_id: int) -> tuple[Mapping[str, Any], Mapping[str, Any]]:
    user, asset, redirect = await _manage(request, asset_id)
    if redirect:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
    return user, asset


def _utc_iso(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def _last_alert(alert: Mapping[str, Any] | None) -> LastAlert | None:
    if not alert or not alert.get("last_triggered_at"):
        return None
    channels = (alert.get("last_result") or {}).get("channels") or {}
    return LastAlert(at=_utc_iso(alert["last_triggered_at"]), channels=channels)


def _audit_view(settings: Mapping[str, Any] | None, recipients: list[dict[str, Any]]) -> dict[str, Any] | None:
    """What the audit log keeps: how many people, never who or their details."""
    if not settings:
        return None
    staff = sum(1 for person in recipients if person.get("user_id"))
    return {
        "mode": settings["mode"],
        "min_offline_minutes": settings["min_offline_minutes"],
        "channels": list(settings["channels"]),
        "portal_staff": staff,
        "outside_contacts": len(recipients) - staff,
    }


async def _save(
    request: Request, user: Mapping[str, Any], asset: Mapping[str, Any], payload: Mapping[str, Any]
) -> None:
    asset_id, company_id = int(asset["id"]), int(asset["company_id"])
    settings = await alerts.parse(payload, company_id=company_id)
    before = _audit_view(await repo.get(asset_id), await repo.list_recipients(asset_id))
    await repo.save(asset_id, **settings, updated_by_user_id=int(user["id"]))
    await audit_service.record(
        action="asset.power_on_alert.update", request=request, user_id=int(user["id"]),
        entity_type="asset", entity_id=asset_id, before=before,
        after=_audit_view(settings, settings["recipients"]), metadata={"company_id": company_id},
    )


async def _current(asset_id: int) -> PowerAlert:
    alert = await repo.get(asset_id)
    if not alert:
        return PowerAlert()
    people = await repo.list_recipients(asset_id)
    return PowerAlert(
        mode=alert["mode"],
        min_offline_minutes=alert["min_offline_minutes"],
        channels=alert["channels"],
        user_ids=[row["user_id"] for row in people if row["user_id"]],
        staff_ids=[row["staff_id"] for row in people if row["staff_id"]],
        contacts=[
            PowerAlertContact(name=row["name"], email=row["email"], mobile=row["mobile"])
            for row in people if not row["user_id"] and not row["staff_id"]
        ],
        last_alert=_last_alert(alert),
    )


@router.post("/assets/{asset_id}/power-on-alert", summary="Save an asset's power-on alert from its page")
async def save_power_alert_form(request: Request, asset_id: int):
    user, asset, redirect = await _manage(request, asset_id)
    if redirect:
        return redirect
    form = await request.form()

    def texts(name: str) -> list[str]:
        return [str(value) for value in form.getlist(name)]

    contacts = [
        {"name": name, "email": email, "mobile": mobile}
        for name, email, mobile in zip_longest(
            texts("contact_name"), texts("contact_email"), texts("contact_mobile"), fillvalue=""
        )
    ]
    payload = {
        "mode": form.get("mode"), "min_offline_minutes": form.get("min_offline_minutes"),
        "channels": texts("channels"), "user_ids": texts("user_ids"), "staff_ids": texts("staff_ids"),
        "contacts": contacts,
    }
    message, level = "Power-on alert saved.", "success"
    try:
        await _save(request, user, asset, payload)
    except alerts.AlertError as exc:
        message, level = exc.message, "error"
    return asset_routes._main().flash_redirect(f"/assets/{int(asset['id'])}#power-on-alert", message, level)


@router.get("/api/assets/{asset_id}/power-on-alert", response_model=PowerAlert,
            summary="Get an asset's power-on alert")
async def get_power_alert(request: Request, asset_id: int):
    await _api_manage(request, asset_id)
    return await _current(asset_id)


@router.get("/api/assets/{asset_id}/power-on-alert/people", response_model=PeopleOptions,
            summary="List who an asset's power-on alert can go to")
async def list_power_alert_people(request: Request, asset_id: int):
    _user, asset = await _api_manage(request, asset_id)
    company_id = int(asset["company_id"])

    def options(rows: list[dict[str, Any]]) -> list[PersonOption]:
        return [
            PersonOption(id=row["id"], name=row["name"], email=row["email"], has_mobile=bool(row["mobile"]))
            for row in rows
        ]

    return PeopleOptions(
        users=options(await alerts.eligible_users(company_id)),
        contacts=options(await alerts.eligible_contacts(company_id)),
    )


@router.put("/api/assets/{asset_id}/power-on-alert", response_model=PowerAlert,
            summary="Create or replace an asset's power-on alert")
async def put_power_alert(request: Request, asset_id: int, payload: PowerAlertInput):
    user, asset = await _api_manage(request, asset_id)
    try:
        await _save(request, user, asset, payload.model_dump())
    except alerts.AlertError as exc:
        raise HTTPException(
            status_code=422, detail={"field": exc.field, "message": exc.message}
        ) from exc
    return await _current(asset_id)


@router.delete("/api/assets/{asset_id}/power-on-alert", status_code=status.HTTP_204_NO_CONTENT,
               summary="Remove an asset's power-on alert")
async def delete_power_alert(request: Request, asset_id: int):
    user, asset = await _api_manage(request, asset_id)
    before = _audit_view(await repo.get(asset_id), await repo.list_recipients(asset_id))
    if before:
        await repo.delete(asset_id)
        await audit_service.record(
            action="asset.power_on_alert.delete", request=request, user_id=int(user["id"]),
            entity_type="asset", entity_id=asset_id, before=before,
            metadata={"company_id": int(asset["company_id"])},
        )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


_MISSING = {"email": "without an email address", "sms": "without a mobile number"}


def _outcome(channel: str, counts: ChannelResult) -> str:
    parts = [f"{counts.sent} sent"] if counts.sent or not (counts.failed or counts.missing) else []
    if counts.failed:
        parts.append(f"{counts.failed} failed")
    if counts.missing:
        parts.append(f"{counts.missing} {_MISSING.get(channel, 'could not be reached')}")
    return ", ".join(parts)


async def section_context(
    request: Request, asset: Mapping[str, Any], user: Mapping[str, Any], *, has_agent: bool
) -> dict[str, Any] | None:
    """Values for ``assets/_power_on_alert.html``, or ``None`` to leave it out."""
    try:
        return await _section(request, asset, user, has_agent=has_agent)
    except Exception as exc:  # noqa: BLE001 - the alert must never break the asset page
        log_warning("Could not load the power-on alert", asset_id=asset.get("id"), error=str(exc))
        return None


async def _section(
    request: Request, asset: Mapping[str, Any], user: Mapping[str, Any], *, has_agent: bool
) -> dict[str, Any]:
    asset_id, company_id = int(asset["id"]), int(asset["company_id"])
    alert = await repo.get(asset_id)
    recipients = await repo.list_recipients(asset_id) if alert else [{"user_id": int(user["id"])}]
    people = await alerts.describe_recipients(recipients, company_id)
    chosen = set(alert["channels"]) if alert else {"in_app"}
    # Listing everyone who could be added is left until someone wants to add a
    # person: the page's script asks the API, or this link without JavaScript.
    add_users: list[dict[str, Any]] | None = None
    add_contacts: list[dict[str, Any]] | None = None
    if request.query_params.get("power_alert_people"):
        user_ids = {person["id"] for person in people["users"]}
        contact_ids = {person["id"] for person in people["contacts"]}
        add_users = [row for row in await alerts.eligible_users(company_id) if row["id"] not in user_ids]
        add_contacts = [row for row in await alerts.eligible_contacts(company_id) if row["id"] not in contact_ids]
    company = await companies_repo.get_company_by_id(company_id) or {}
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    last = _last_alert(alert)
    mode = alert["mode"] if alert else "off"
    return {
        "mode": mode,
        "mode_label": alerts.MODES[mode],
        "modes": alerts.MODES,
        "minutes": alert["min_offline_minutes"] if alert else alerts.DEFAULT_OFFLINE_MINUTES,
        "offline_choices": alerts.OFFLINE_CHOICES,
        "channels": [
            {"key": key, "checked": key in chosen, **value} for key, value in (await alerts.channel_status()).items()
        ],
        **people,
        "add_users": add_users,
        "add_contacts": add_contacts,
        "max_contacts": alerts.MAX_CONTACTS,
        "has_agent": has_agent,
        "example": alerts.build_messages(
            str(asset.get("name") or f"Asset {asset_id}"), str(company.get("name") or ""),
            seen=now, offline_since=now - timedelta(days=3), signed_in="Jane", zone=alerts.portal_zone(),
        ),
        "last": {
            "at": last.at,
            "channels": [
                {"label": alerts.CHANNEL_LABELS.get(key, key), "text": _outcome(key, counts),
                 "ok": counts.sent > 0 and not counts.failed}
                for key, counts in last.channels.items()
            ],
        } if last else None,
    }
