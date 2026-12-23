"""RMM software deployment beyond Chocolatey (:mod:`app.services.rmm_software`).

Technician side (company scoped, ``menu.rmm_scripts``; changing the catalog and
deploying need write access, and entries for every company need a super admin):

* ``GET /rmm/software`` the catalog and recent deployments; ``?package={id}``
  opens an entry in the editor, ``?deploy={id}`` opens the deploy dialog
* ``POST /rmm/software`` and ``/rmm/software/{id}`` save an entry; ``/delete``
  removes it; ``/deploy`` installs, upgrades or uninstalls it on chosen devices
* ``GET``/``POST /api/rmm/software-packages``, ``GET``/``PUT``/``DELETE
  /api/rmm/software-packages/{id}``, ``POST /api/rmm/software-packages/{id}/deploy``
  and ``GET /api/rmm/software-deployments``
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, Field

from app.repositories import rmm as rmm_repo
from app.repositories import rmm_software as repo
from app.security.flash import flash_redirect
from app.services import audit as audit_service
from app.services import rmm_scripts
from app.services import rmm_software

from .routes import _assets_routes, _context, _serialise, confirm_if_many

router = APIRouter(tags=["RMM software deployment"])

PAGE_PATH = "/rmm/software"
API_PATH = "/api/rmm/software-packages"


async def _load(request: Request, *, write: bool = False, api: bool = False):
    context = await _context(request, api=api)
    if isinstance(context, RedirectResponse):
        return context
    user, company, company_id, can_edit = context
    if write and not can_edit:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Permission to deploy software is required")
    return user, company, company_id, can_edit


async def _package_for(package_id: int, user: dict[str, Any], company_id: int, *, edit: bool) -> dict[str, Any]:
    package = await repo.get_package(package_id)
    if not rmm_software.reachable(package, company_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Software not found")
    if edit and not rmm_software.can_edit(package, company_id=company_id,
                                          is_super_admin=bool(user.get("is_super_admin"))):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="Only super admins can change software shared with every company")
    return package


def _device(agent: dict[str, Any]) -> dict[str, Any]:
    platform = rmm_scripts.normalise_platform(agent.get("os"))
    return {"agent_id": int(agent["id"]), "asset_id": agent.get("asset_id"),
            "name": agent.get("asset_name") or agent.get("hostname") or f"Agent {agent['id']}",
            "platform": platform, "platform_label": rmm_scripts.SCRIPT_PLATFORMS.get(platform, "Unknown")}


async def _deployments(company_id: int) -> list[dict[str, Any]]:
    deployments = await repo.list_deployments(company_id)
    targets = await repo.list_targets(item["id"] for item in deployments)
    return [rmm_software.summarise(item, targets.get(int(item["id"]), [])) for item in deployments]


async def _render(request: Request, *, user: dict[str, Any], company: Any, company_id: int, can_edit: bool,
                  editing: dict[str, Any] | None = None, deploying: dict[str, Any] | None = None,
                  errors: dict[str, str] | None = None, status_code: int = 200):
    is_super_admin = bool(user.get("is_super_admin"))
    packages = []
    for package in await repo.list_packages(company_id):
        packages.append({**package, "platforms": rmm_software.platforms(package),
                         "can_edit": can_edit and rmm_software.can_edit(package, company_id=company_id,
                                                                         is_super_admin=is_super_admin)})
    devices = [_device(agent) for agent in await rmm_repo.list_company_agents(company_id)]
    response = await _assets_routes()._main()._render_template(
        "rmm/software.html",
        request,
        user,
        extra={
            "title": "Software deployment",
            "company": company,
            "packages": packages,
            "deployments": await _deployments(company_id),
            "devices": devices,
            "editing": editing,
            "deploying": deploying,
            "errors": errors or {},
            "can_edit": can_edit,
            "is_super_admin": is_super_admin,
            "actions": rmm_software.ACTIONS,
            "managers": rmm_software.MANAGERS,
        },
    )
    response.status_code = status_code
    return response


def _editor_state(package: dict[str, Any] | None, form: Any = None) -> dict[str, Any]:
    if form is not None:
        return {"id": package["id"] if package else None, "name": form.get("name") or "",
                "description": form.get("description") or "", "scope": form.get("scope") or "company",
                "winget_id": form.get("winget_id") or "", "apt_package": form.get("apt_package") or "",
                "dnf_package": form.get("dnf_package") or "", "brew_package": form.get("brew_package") or "",
                "brew_cask": str(form.get("brew_cask") or "") in ("1", "on", "true")}
    if package is None:
        return {"id": None, "scope": "company"}
    return {**package, "scope": "all" if package.get("company_id") is None else "company"}


@router.get(PAGE_PATH, response_class=HTMLResponse, summary="RMM software deployment")
async def software_page(request: Request, package: int | None = Query(default=None, ge=1),
                        deploy: int | None = Query(default=None, ge=1), new: bool = Query(default=False)):
    context = await _load(request)
    if isinstance(context, RedirectResponse):
        return context
    user, company, company_id, can_edit = context
    editing = deploying = None
    if can_edit and package is not None:
        editing = _editor_state(await _package_for(package, user, company_id, edit=True))
    elif can_edit and new:
        editing = _editor_state(None)
    elif can_edit and deploy is not None:
        deploying = await _package_for(deploy, user, company_id, edit=False)
    return await _render(request, user=user, company=company, company_id=company_id, can_edit=can_edit,
                         editing=editing, deploying=deploying)


async def _save(request: Request, package_id: int | None):
    context = await _load(request, write=True)
    if isinstance(context, RedirectResponse):
        return context
    user, company, company_id, can_edit = context
    previous = await _package_for(package_id, user, company_id, edit=True) if package_id is not None else None
    form = await request.form()
    try:
        values = rmm_software.parse_package(form, company_id=company_id,
                                            is_super_admin=bool(user.get("is_super_admin")))
    except rmm_software.PackageError as exc:
        return await _render(request, user=user, company=company, company_id=company_id, can_edit=can_edit,
                             editing=_editor_state(previous, form), errors=exc.errors, status_code=400)
    if previous is not None:
        await repo.update_package(package_id, values)
        saved_id = package_id
    else:
        saved_id = await repo.create_package(values, user_id=user.get("id"))
    await audit_service.record(action="rmm.software.save", request=request, user_id=user.get("id"),
                               entity_type="rmm_software_package", entity_id=saved_id, metadata=values)
    return flash_redirect(PAGE_PATH, f"Saved {values['name']}.", "success")


@router.post(PAGE_PATH, response_class=HTMLResponse, summary="Add software to the catalog")
async def create_package(request: Request):
    return await _save(request, None)


@router.post(PAGE_PATH + "/{package_id:int}", response_class=HTMLResponse, summary="Update a software entry")
async def update_package(package_id: int, request: Request):
    return await _save(request, package_id)


@router.post(PAGE_PATH + "/{package_id:int}/delete", response_class=HTMLResponse, summary="Delete a software entry")
async def delete_package(package_id: int, request: Request):
    context = await _load(request, write=True)
    if isinstance(context, RedirectResponse):
        return context
    user, _company, company_id, _can_edit = context
    package = await _package_for(package_id, user, company_id, edit=True)
    await repo.delete_package(package_id)
    await audit_service.record(action="rmm.software.delete", request=request, user_id=user.get("id"),
                               entity_type="rmm_software_package", entity_id=package_id,
                               metadata={"name": package["name"]})
    return flash_redirect(PAGE_PATH, f"Deleted {package['name']}. Earlier deployments stay in the history.", "success")


async def _deploy(request: Request, package_id: int, *, action: str, asset_ids: list[int]) -> dict[str, Any]:
    context = await _load(request, write=True, api=True)
    user, _company, company_id, _can_edit = context
    package = await _package_for(package_id, user, company_id, edit=False)
    wanted = {int(value) for value in asset_ids}
    agents = [agent for agent in await rmm_repo.list_company_agents(company_id)
              if agent.get("asset_id") is not None and int(agent["asset_id"]) in wanted]
    await confirm_if_many(request, len(agents))
    result = await rmm_software.deploy(package, agents, action=action, company_id=company_id,
                                       user_id=user.get("id"))
    await audit_service.record(action="rmm.software.deploy", request=request, user_id=user.get("id"),
                               entity_type="rmm_software_deployment", entity_id=result["deployment_id"],
                               metadata={"package": package["name"], "action": action,
                                         "asset_ids": sorted(wanted), **result})
    return {**result, "package": package}


@router.post(PAGE_PATH + "/{package_id:int}/deploy", response_class=HTMLResponse, summary="Deploy software to devices")
async def deploy_package(package_id: int, request: Request):
    form = await request.form()
    asset_ids = [int(value) for value in form.getlist("asset_ids") if str(value).isdigit()]
    try:
        result = await _deploy(request, package_id, action=str(form.get("action") or "install"), asset_ids=asset_ids)
    except rmm_software.PackageError as exc:
        return flash_redirect(f"{PAGE_PATH}?deploy={package_id}#sw-deploy", " ".join(exc.errors.values()), "error")
    message = f"{rmm_software.ACTIONS.get(str(form.get('action')), 'Install')} {result['package']['name']}: "
    message += f"queued on {result['queued']} device{'s' if result['queued'] != 1 else ''}"
    if result["skipped"]:
        message += f", skipped {result['skipped']} (see the deployment for why)"
    return flash_redirect(PAGE_PATH + "#sw-history", message + ".", "success")


# --------------------------------------------------------------------------- #
# API
# --------------------------------------------------------------------------- #


class SoftwarePackageRequest(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=2000)
    scope: str = Field(default="company", pattern="^(company|all)$")
    winget_id: str | None = Field(default=None, max_length=128)
    apt_package: str | None = Field(default=None, max_length=128)
    dnf_package: str | None = Field(default=None, max_length=128)
    brew_package: str | None = Field(default=None, max_length=128)
    brew_cask: bool = False


class SoftwareDeployRequest(BaseModel):
    action: str = Field(default="install", pattern="^(install|upgrade|uninstall)$")
    asset_ids: list[int] = Field(min_length=1, max_length=rmm_software.MAX_DEVICES)


def _api_package(package: dict[str, Any]) -> dict[str, Any]:
    return {**(_serialise(package) or {}), "platforms": rmm_software.platforms(package)}


@router.get(API_PATH, summary="List the software catalog")
async def list_packages_api(request: Request):
    _user, _company, company_id, _can_edit = await _load(request, api=True)
    return [_api_package(package) for package in await repo.list_packages(company_id)]


async def _save_api(request: Request, payload: SoftwarePackageRequest, package_id: int | None) -> dict[str, Any]:
    user, _company, company_id, _can_edit = await _load(request, write=True, api=True)
    if package_id is not None:
        await _package_for(package_id, user, company_id, edit=True)
    try:
        values = rmm_software.parse_package({**payload.model_dump(), "brew_cask": "1" if payload.brew_cask else ""},
                                            company_id=company_id, is_super_admin=bool(user.get("is_super_admin")))
    except rmm_software.PackageError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=exc.errors) from exc
    if package_id is None:
        package_id = await repo.create_package(values, user_id=user.get("id"))
    else:
        await repo.update_package(package_id, values)
    await audit_service.record(action="rmm.software.save", request=request, user_id=user.get("id"),
                               entity_type="rmm_software_package", entity_id=package_id, metadata=values)
    return _api_package(await repo.get_package(package_id))


@router.post(API_PATH, status_code=status.HTTP_201_CREATED, summary="Add software to the catalog")
async def create_package_api(payload: SoftwarePackageRequest, request: Request):
    return await _save_api(request, payload, None)


@router.get(API_PATH + "/{package_id}", summary="Get a software entry")
async def get_package_api(package_id: int, request: Request):
    user, _company, company_id, _can_edit = await _load(request, api=True)
    return _api_package(await _package_for(package_id, user, company_id, edit=False))


@router.put(API_PATH + "/{package_id}", summary="Update a software entry")
async def update_package_api(package_id: int, payload: SoftwarePackageRequest, request: Request):
    return await _save_api(request, payload, package_id)


@router.delete(API_PATH + "/{package_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Delete a software entry")
async def delete_package_api(package_id: int, request: Request):
    user, _company, company_id, _can_edit = await _load(request, write=True, api=True)
    package = await _package_for(package_id, user, company_id, edit=True)
    await repo.delete_package(package_id)
    await audit_service.record(action="rmm.software.delete", request=request, user_id=user.get("id"),
                               entity_type="rmm_software_package", entity_id=package_id,
                               metadata={"name": package["name"]})


@router.post(API_PATH + "/{package_id}/deploy", summary="Install, upgrade or uninstall software on devices")
async def deploy_package_api(package_id: int, payload: SoftwareDeployRequest, request: Request):
    try:
        result = await _deploy(request, package_id, action=payload.action, asset_ids=payload.asset_ids)
    except rmm_software.PackageError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=exc.errors) from exc
    return {"deployment_id": result["deployment_id"], "queued": result["queued"], "skipped": result["skipped"]}


@router.get("/api/rmm/software-deployments", summary="Recent software deployments and each device's result")
async def list_deployments_api(request: Request):
    _user, _company, company_id, _can_edit = await _load(request, api=True)
    return [_serialise({key: value for key, value in item.items() if key != "devices"})
            | {"devices": [_serialise(device) for device in item["devices"]]}
            for item in await _deployments(company_id)]
