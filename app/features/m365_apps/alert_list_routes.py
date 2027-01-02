"""The app alert list, which covers every company: page and API, for super admins.

An active app on the list opens a ticket for each tenant it is in. Changing the
list applies to the apps already known at once, and later checks use it too.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, Field, ValidationError, model_validator

from app.repositories import m365_apps as repo
from app.security.flash import flash_redirect
from app.services import audit as audit_service
from app.services import m365_apps as service

from .routes import API_PATH, PAGE_PATH, _main, present_app, utc

router = APIRouter(tags=["Microsoft 365 app alert list"])

LIST_PATH = f"{PAGE_PATH}/alert-list"
LIST_API_PATH = f"{API_PATH}/alert-list"
MIN_CONTAINS = 3
ALREADY_LISTED = "That is already on the alert list."
NOT_FOUND = "Alert list entry not found"

MatchType = Literal["app_id", "name", "contains"]


class AlertListEntry(BaseModel):
    match_type: MatchType = Field(description="Whether the value is an app ID, a whole name, or part of a name.")
    match_value: str = Field(max_length=255, description="The app ID or name to look for.")
    reason: str | None = Field(default=None, max_length=500, description="Why it is listed. Shown in the tickets.")

    @model_validator(mode="after")
    def _usable(self) -> "AlertListEntry":
        self.match_value = " ".join(self.match_value.split())
        self.reason = (self.reason or "").strip() or None
        if self.match_type == repo.APP_ID:
            try:
                self.match_value = str(UUID(self.match_value))
            except ValueError:
                raise ValueError("Enter the whole app ID, such as 1b730954-1685-4b74-9bfd-dac224a7b894.") from None
        elif not self.match_value:
            raise ValueError("Enter the app's name.")
        elif self.match_type == repo.CONTAINS and len(self.match_value) < MIN_CONTAINS:
            raise ValueError(f"Enter at least {MIN_CONTAINS} characters, so it doesn't match most apps.")
        return self


def _problem(exc: ValidationError) -> str:
    error = exc.errors()[0]
    if error["type"] == "value_error":
        return str(error["ctx"]["error"])
    return "Check the app ID or name, and keep the reason under 500 characters."


async def _super_admin(request: Request, *, api: bool = False) -> dict[str, Any] | RedirectResponse:
    user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        if api:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Authentication required")
        return redirect
    return user


async def _entries() -> list[dict[str, Any]]:
    """The list, each entry with the apps it matches in every tenant."""
    found: dict[int, list[dict[str, Any]]] = {}
    for row in await repo.list_listed_apps():
        found.setdefault(int(row["entry_id"]), []).append({
            **present_app(row, listed=True), "company_id": int(row["company_id"]), "company": row["company_name"],
            "ticket_id": row["alert_ticket_id"], "active": service.is_active(row),
        })
    return [
        {
            "id": int(entry["id"]), "match_type": entry["match_type"],
            "match_label": service.MATCH_LABELS.get(entry["match_type"], "Matches"), "match_value": entry["match_value"],
            "reason": entry["reason"], "created_at": utc(entry["created_at"]), "apps": found.get(int(entry["id"]), []),
            "active_companies": len({app["company_id"] for app in found.get(int(entry["id"]), []) if app["active"]}),
        }
        for entry in await repo.list_entries()
    ]


async def _page(request: Request, user: dict[str, Any], *, draft: dict[str, Any] | None = None, error: str | None = None):
    response = await _main()._render_template(
        "m365/app_alert_list.html", request, user,
        extra={
            "title": "App alert list", "entries": await _entries(), "draft": draft, "error": error,
            "match_labels": service.MATCH_LABELS, "min_contains": MIN_CONTAINS,
        },
    )
    if error:
        response.status_code = status.HTTP_422_UNPROCESSABLE_CONTENT
    return response


async def _save(
    request: Request, user: dict[str, Any], payload: AlertListEntry, entry_id: int | None = None
) -> int:
    before = None
    if entry_id is not None and (before := await repo.get_entry(entry_id)) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, NOT_FOUND)
    same = await repo.find_entry(payload.match_type, payload.match_value)
    if same and int(same["id"]) != entry_id:
        raise HTTPException(status.HTTP_409_CONFLICT, ALREADY_LISTED)
    if entry_id is None:
        entry_id = await repo.add_entry(
            payload.match_type, payload.match_value, payload.reason, created_by=int(user["id"]),
            now=datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0),
        )
    else:
        await repo.update_entry(entry_id, payload.match_type, payload.match_value, payload.reason)
    await audit_service.record(
        action="m365_apps.alert_list.update" if before else "m365_apps.alert_list.add", request=request,
        user_id=int(user["id"]), entity_type="m365_app_alert_list", entity_id=entry_id, metadata=payload.model_dump(),
    )
    service.start_alert_list_check()
    return entry_id


async def _delete(request: Request, user: dict[str, Any], entry_id: int) -> dict[str, Any]:
    entry = await repo.get_entry(entry_id)
    if entry is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, NOT_FOUND)
    await repo.delete_entry(entry_id)
    await audit_service.record(
        action="m365_apps.alert_list.remove", request=request, user_id=int(user["id"]),
        entity_type="m365_app_alert_list", entity_id=entry_id,
        metadata={key: entry[key] for key in ("match_type", "match_value", "reason")},
    )
    return entry


# --------------------------------------------------------------------------- #
# Page
# --------------------------------------------------------------------------- #


@router.get(LIST_PATH, response_class=HTMLResponse, summary="Apps to alert about in every tenant")
async def alert_list_page(request: Request, add: str | None = None):
    """``add`` opens the form with that app ID filled in."""
    user = await _super_admin(request)
    if isinstance(user, RedirectResponse):
        return user
    draft = {"match_type": repo.APP_ID, "match_value": add[:64], "reason": ""} if add else None
    return await _page(request, user, draft=draft)


async def _save_form(request: Request, entry_id: int | None):
    user = await _super_admin(request)
    if isinstance(user, RedirectResponse):
        return user
    form = await request.form()
    draft = {field: str(form.get(field) or "") for field in ("match_type", "match_value", "reason")}
    try:
        await _save(request, user, AlertListEntry(**draft), entry_id)
    except ValidationError as exc:
        error = _problem(exc)
    except HTTPException as exc:
        if exc.status_code != status.HTTP_409_CONFLICT:
            raise
        error = str(exc.detail)
    else:
        return flash_redirect(
            LIST_PATH, "Saved. Tickets are being opened for each tenant where the app is active.", "success"
        )
    return await _page(request, user, draft={**draft, "id": entry_id}, error=error)


@router.post(LIST_PATH, summary="Add an app to the alert list")
async def add_entry(request: Request):
    return await _save_form(request, None)


@router.post(f"{LIST_PATH}/{{entry_id}}", summary="Change an alert list entry")
async def update_entry(request: Request, entry_id: int):
    return await _save_form(request, entry_id)


@router.post(f"{LIST_PATH}/{{entry_id}}/delete", summary="Remove an app from the alert list")
async def delete_entry(request: Request, entry_id: int):
    user = await _super_admin(request)
    if isinstance(user, RedirectResponse):
        return user
    entry = await _delete(request, user, entry_id)
    return flash_redirect(LIST_PATH, f"{entry['match_value']} is off the alert list.", "success")


# --------------------------------------------------------------------------- #
# API
# --------------------------------------------------------------------------- #


def _found(rows: list[dict[str, Any]]) -> dict[str, Any]:
    items = [
        {**present_app(row), "company_id": int(row["company_id"]), "company": row["company_name"],
         "active": service.is_active(row)}
        for row in rows
    ]
    return {"items": items, "companies": len({item["company_id"] for item in items})}


@router.get(f"{API_PATH}/search", summary="Find apps by name or ID in every company's tenant")
async def api_search(request: Request, q: str = Query(min_length=2, max_length=255)):
    """Matches part of the name, or the whole app ID or object ID. Returns up to 500 apps."""
    await _super_admin(request, api=True)
    return _found(await repo.search_all_companies(q.strip()))


@router.get(LIST_API_PATH, summary="List the app alert list, and where each app was found")
async def api_list(request: Request):
    await _super_admin(request, api=True)
    return {"items": await _entries()}


@router.get(f"{LIST_API_PATH}/preview", summary="See which apps an alert list entry would match")
async def api_preview(request: Request, match_type: MatchType, match_value: str = Query(max_length=255)):
    await _super_admin(request, api=True)
    try:
        entry = AlertListEntry(match_type=match_type, match_value=match_value)
    except ValidationError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, _problem(exc)) from None
    return _found(await repo.find_matches(entry.match_type, entry.match_value))


@router.post(LIST_API_PATH, status_code=status.HTTP_201_CREATED, summary="Add an app to the alert list")
async def api_add(request: Request, payload: AlertListEntry):
    user = await _super_admin(request, api=True)
    return {"id": await _save(request, user, payload), **payload.model_dump()}


@router.put(f"{LIST_API_PATH}/{{entry_id}}", summary="Change an alert list entry")
async def api_update(request: Request, entry_id: int, payload: AlertListEntry):
    user = await _super_admin(request, api=True)
    return {"id": await _save(request, user, payload, entry_id), **payload.model_dump()}


@router.delete(f"{LIST_API_PATH}/{{entry_id}}", status_code=status.HTTP_204_NO_CONTENT, summary="Remove an app from the alert list")
async def api_delete(request: Request, entry_id: int) -> None:
    user = await _super_admin(request, api=True)
    await _delete(request, user, entry_id)
