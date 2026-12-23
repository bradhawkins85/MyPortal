"""Patch management using the existing company-scoped RMM permissions.

* ``GET /rmm/patching`` the overview of Windows devices and missing updates,
  patch policies and blocked updates; ``?view=all`` shows the overview for
  every company the technician can see in RMM (every company for super admins);
  ``?vuln_vendor=…&vuln_product=…`` opens an unsaved application policy drafted
  for that vulnerable app (``&vuln_source=store`` or ``chocolatey`` picks the
  update source)
* ``POST /rmm/patching/scan`` ask chosen devices, or every device in view, for
  a fresh Windows Update scan (across companies, only those where the
  technician can run scripts)
* ``POST /rmm/patching/install`` install chosen missing updates on chosen
  devices, or on every eligible device in view
* ``GET /api/rmm/patching/overview``, ``POST /api/rmm/patching/scan`` and
  ``POST /api/rmm/patching/install`` the same as JSON
"""
from __future__ import annotations

import json
from typing import Annotated, Literal, NamedTuple
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from pydantic import BaseModel, Field

from loguru import logger

from app.repositories import rmm_automation as agents_repo, rmm_patching as repo
from app.services import (audit, rmm_patching as patching, rmm_automation, rmm_patch_overview, rmm_patch_scripts,
                          rmm_scripts, rmm_targeting, rmm_vulnerability_patching)
from app.repositories import rmm_targeting as targeting_repo
from .check_routes import TargetingPreviewRequest
from app.services.rmm_scripts import RunRequestError
from app.security.action_confirmation import require_confirmation
from app.security.flash import flash_redirect
from .routes import PERMISSION, _context, _assets_routes, confirm_if_many, get_current_rmm_agent

router = APIRouter(tags=["RMM patching"])
PATH = "/rmm/patching"
OVERVIEW_SECTION = "patch-overview"
UPDATES_SECTION = "missing-updates"
View = Literal["company", "all"]


class Scope(NamedTuple):
    """Which devices the overview shows and which of them the technician may act on.

    ``company_ids`` and ``writable`` are ``None`` for every company (super admins)."""
    view: str
    company_ids: list[int] | None
    writable: set[int] | None
    can_view_all: bool


async def rmm_companies(request, user):
    """``(readable, writable)`` company IDs where the technician may view and run
    RMM scripts; ``(None, None)`` for super admins, who reach every company."""
    if user.get("is_super_admin"):
        return None, None
    from app.services import company_access, role_switching
    main_module = _assets_routes()._main()
    readable, writable = set(), set()
    for membership in await company_access.list_accessible_companies(user):
        try:
            company_id = int(membership.get("company_id"))
        except (TypeError, ValueError):
            continue
        effective = role_switching.effective_membership(request, membership)
        if main_module._membership_menu_can(user, effective, PERMISSION):
            readable.add(company_id)
            if main_module._membership_menu_can(user, effective, PERMISSION, write=True):
                writable.add(company_id)
    return readable, writable


async def overview_scope(request, user, company_id, can_run, view) -> Scope:
    """The overview's scope: the selected company, or with ``view == "all"``
    every company the technician can see in RMM."""
    readable, writable = await rmm_companies(request, user)
    can_view_all = readable is None or len(readable | {company_id}) > 1
    if view == "all" and can_view_all:
        if readable is None:
            return Scope("all", None, None, True)
        return Scope("all", sorted(readable), writable, True)
    return Scope("company", [company_id], {company_id} if can_run else set(), can_view_all)


def _writable_ids(scope: Scope) -> list[int] | None:
    if scope.writable is None:
        return None
    return [company_id for company_id in (scope.company_ids or []) if company_id in scope.writable]


def overview_url(view, section=OVERVIEW_SECTION):
    return f"{PATH}?view=all#{section}" if view == "all" else f"{PATH}#{section}"


async def editable(policy_id, company_id, user):
    policy = await readable(policy_id, company_id)
    if policy.get("company_id") is None and not user.get("is_super_admin"):
        raise HTTPException(403, "Only super admins can change global policies")
    return policy


async def readable(policy_id, company_id):
    policy = await repo.get_policy(policy_id)
    if not policy or policy.get("company_id") not in {None, company_id}:
        raise HTTPException(404, "Policy not found")
    return policy


def duplicate_values(policy, is_super_admin):
    """Prefill the editor with a copy of ``policy``; nothing is saved until the admin saves it."""
    values = {key: value for key, value in form_values(policy).items() if key != "id"}
    values["name"] = f"Copy of {policy.get('name') or 'policy'}"[:255]
    # Start the copy off: at the same scope the newest matching policy wins, so an
    # unchanged copy that is on would silently replace the original.
    values["is_enabled"] = False
    values["duplicate_of"] = policy.get("name")
    if not is_super_admin:
        values["scope"] = "company"
    return values


def form_values(policy):
    return {**patching.DEFAULTS, **policy, **policy.get("settings", {}),
            "scope": "global" if policy.get("company_id") is None else "company",
            "target_mode": "rules" if policy.get("target_rules") is not None else "all"}


async def render(request, context, editing=None, errors=None, view="company"):
    user, company, company_id, can_edit = context
    scope = await overview_scope(request, user, company_id, can_edit, view)
    view = scope.view
    fleet = await rmm_patch_overview.overview(scope.company_ids, writable=scope.writable)
    can_act = scope.writable is None or bool(scope.writable)
    from app.features.companies.handlers import _get_company_management_scope
    super_admin, _, memberships = await _get_company_management_scope(request, user)
    can_manage_sources = super_admin or bool(memberships.get(company_id, {}).get("is_admin"))
    policies = await repo.list_policies(company_id)
    for policy in policies:
        policy["can_edit"] = can_edit and (policy["company_id"] is not None or bool(user.get("is_super_admin")))
        window = int((policy.get("settings") or {}).get("deployment_window_minutes") or 0)
        policy["scripts_summary"] = rmm_patch_scripts.summary(policy.get("scripts"))
        policy["deployment_window_label"] = patching.window_label(window) if window else ""
    from app.repositories import rmm_windows_updates as updates_repo
    from app.services import rmm_windows_updates

    blocks = [rmm_windows_updates.describe_block(rule, can_edit=can_edit, is_super_admin=bool(user.get("is_super_admin")))
              for rule in await updates_repo.list_company_blocks(company_id)]
    store_apps = []
    script_context = {}
    if editing:
        script_context = {
            "script_states": await rmm_patch_scripts.form_state(
                editing.get("scripts"), posted=editing if errors else None, copied=bool(editing.get("duplicate_of"))),
            "script_choices": await rmm_patch_scripts.choices(company_id),
            "script_variables": await rmm_scripts.available_variables(),
            "script_failure_modes": rmm_patch_scripts.FAILURE_MODES,
            "script_max_minutes": rmm_patch_scripts.MAX_TIMEOUT_MINUTES}
        from app.repositories import rmm_inventory as inventory_repo
        store_apps = await inventory_repo.list_store_apps(None if user.get("is_super_admin") else company_id)
    response = await _assets_routes()._main()._render_template("rmm/patching.html", request, user,
        extra={"title": "Patch management", "company": company, "policies": policies, "can_edit": can_edit,
               "can_manage_sources": can_manage_sources,
               "is_super_admin": bool(user.get("is_super_admin")), "editing": editing, "errors": errors or {},
               "blocks": blocks, "fleet": fleet, **script_context, "view": view, "can_view_all": scope.can_view_all,
               "can_act": can_act,
               "reboot_modes": rmm_windows_updates.REBOOT_MODES,
               "default_reboot_delay": rmm_windows_updates.DEFAULT_REBOOT_DELAY_MINUTES,
               "max_update_keys": rmm_patch_overview.MAX_UPDATE_KEYS,
               "feature_releases": patching.FEATURE_RELEASE_OPTIONS,
               "policy_kinds": patching.POLICY_KINDS, "store_apps": store_apps,
               "deployment_windows": patching.DEPLOYMENT_WINDOW_OPTIONS,
               "display_name_matches": patching.DISPLAY_NAME_MATCHES,
               "policy_templates": [{"key": key, "name": sample["name"], "description": sample["description"]}
                                    for key, sample in patching.POLICY_TEMPLATES.items()] if can_edit else [],
               "categories": sorted(patching.CATEGORIES)})
    if errors:
        response.status_code = 400
    return response


@router.get(PATH, response_class=HTMLResponse)
async def page(request: Request, policy: int | None = Query(None, ge=1), new: bool = False, template: str | None = None,
               duplicate: Annotated[int | None, Query(ge=1)] = None, view: View = "company",
               vuln_vendor: Annotated[str | None, Query(max_length=128)] = None,
               vuln_product: Annotated[str | None, Query(max_length=128)] = None,
               vuln_source: Literal["chocolatey", "store"] | None = None):
    context = await _context(request)
    if isinstance(context, RedirectResponse):
        return context
    user, _, company_id, can_edit = context
    editing = None
    if can_edit and policy:
        editing = form_values(await editable(policy, company_id, user))
    elif can_edit and duplicate:
        editing = duplicate_values(await readable(duplicate, company_id), bool(user.get("is_super_admin")))
    elif can_edit and vuln_vendor and vuln_product:
        editing = await rmm_vulnerability_patching.draft_policy(
            vuln_vendor, vuln_product, company_id=company_id, super_admin=bool(user.get("is_super_admin")),
            source=vuln_source)
        if editing is None:
            return flash_redirect("/rmm/vulnerabilities",
                                  "No Windows device has that app with an open vulnerability any more.", "info")
    elif can_edit and (new or template is not None):
        editing = {**patching.DEFAULTS, "timezone": rmm_automation.default_timezone()}
        if template is not None:
            sample = patching.POLICY_TEMPLATES.get(template)
            if sample is None:
                raise HTTPException(404, "Patch policy template not found")
            editing.update(sample["values"], name=sample["name"])
    return await render(request, context, editing, view=view)


async def validated(payload, company_id, is_super_admin, saved_scripts):
    """The policy from its form, reporting problems with its settings and its scripts together."""
    errors, values, scripts = {}, {}, None
    try:
        values = patching.validate(payload, company_id, is_super_admin)
    except RunRequestError as exc:
        errors.update(exc.errors)
    try:
        scripts = await rmm_patch_scripts.parse(
            payload, company_id=None if payload.get("scope") == "global" else company_id, existing=saved_scripts)
    except RunRequestError as exc:
        errors.update(exc.errors)
    if errors:
        raise RunRequestError(errors)
    return {**values, "scripts": scripts}


async def save(request, policy_id):
    context = await _context(request, write=True)
    if isinstance(context, RedirectResponse):
        return context
    user, _, company_id, _ = context
    existing = await editable(policy_id, company_id, user) if policy_id else {}
    form = await request.form()
    payload = {**dict(form), "categories": form.getlist("categories")}
    if patching.flag(payload.get("is_enabled")):
        await require_confirmation(request)
    try:
        values = await validated(payload, company_id, bool(user.get("is_super_admin")), existing.get("scripts"))
        saved_id = await repo.save(policy_id, {**values, "updated_by_user_id": user.get("id")})
    except RunRequestError as exc:
        posted = {**patching.DEFAULTS, **payload, "id": policy_id, "scripts": existing.get("scripts"),
                  "is_enabled": patching.flag(payload.get("is_enabled")),
                  **{key: patching.flag(payload.get(key))
                     for key in ("install_missing", "ignore_pending_reboots", "ignore_checksums")}}
        try:
            posted["target_rules"] = json.loads(payload.get("target_rules") or "null")
        except ValueError:
            posted["target_rules"] = None
        return await render(request, context, posted, exc.errors)
    await audit.record(action="rmm.patch.save", request=request, user_id=user.get("id"),
        entity_type="rmm_patch_policy", entity_id=saved_id,
        metadata={**values, "scripts": rmm_patch_scripts.summary(values["scripts"])})
    return flash_redirect(PATH, "Patch policy saved.", "success")


@router.post(PATH)
async def create(request: Request):
    return await save(request, None)


@router.post(PATH + "/{policy_id:int}")
async def update(policy_id: int, request: Request):
    return await save(request, policy_id)


@router.post(PATH + "/{policy_id:int}/delete")
async def delete(policy_id: int, request: Request):
    context = await _context(request, write=True)
    if isinstance(context, RedirectResponse):
        return context
    user, _, company_id, _ = context
    await editable(policy_id, company_id, user)
    await repo.delete(policy_id)
    await audit.record(action="rmm.patch.delete", request=request, user_id=user.get("id"),
                       entity_type="rmm_patch_policy", entity_id=policy_id)
    return flash_redirect(PATH, "Patch policy deleted.", "success")


@router.post(PATH + "/{policy_id:int}/run")
async def run(policy_id: int, request: Request):
    context = await _context(request, write=True)
    if isinstance(context, RedirectResponse):
        return context
    user, _, company_id, _ = context
    policy = await editable(policy_id, company_id, user)
    await require_confirmation(request)
    policies = await repo.list_policies(policy.get("company_id"))
    agents = await agents_repo.list_active_agents(company_id=policy.get("company_id"))
    applied_by_agent = await patching.effective_for_agents(policies, agents)
    # Run now still honours the deployment window; each run waits up to 15 minutes from its start.
    runs = await patching.queue_fleet(agents, applied_by_agent, {policy_id}, patching.utcnow(), None, user.get("id"))
    await audit.record(action="rmm.patch.run", request=request, user_id=user.get("id"),
                       entity_type="rmm_patch_policy", entity_id=policy_id, metadata={"run_ids": runs})
    window = int(policy["settings"].get("deployment_window_minutes") or 0)
    spread = f", spread over {patching.window_label(window)}" if window and len(runs) > 1 else ""
    return flash_redirect(PATH, f"Queued patching on {len(runs)} devices{spread}. View results in Scripts run history.",
                          "success")


def _summary(result, action):
    parts = []
    if result["queued"]:
        parts.append(f"{action} queued on {result['queued']} device{'s' if result['queued'] != 1 else ''}")
    if result.get("already"):
        parts.append(f"{result['already']} already had a scan waiting")
    if result.get("not_needed"):
        parts.append(f"{result['not_needed']} did not need the chosen updates")
    if result.get("skipped"):
        parts.append(f"{len(result['skipped'])} skipped because the updates are blocked or need someone at the device")
    if result.get("problems"):
        names = ", ".join(str(problem.get("hostname") or problem.get("agent_id")) for problem in result["problems"][:5])
        more = "…" if len(result["problems"]) > 5 else ""
        parts.append(f"{len(result['problems'])} could not be queued ({names}{more})")
    text = "; ".join(parts) or "Nothing was queued"
    return text[0].upper() + text[1:] + "."


def _audit_target(scope: Scope):
    if scope.view == "company":
        return {"entity_type": "company", "entity_id": scope.company_ids[0]}
    return {"entity_type": None, "entity_id": None}


async def _target_agents(scope: Scope, agent_ids, every):
    """The chosen devices in view that the technician may scan and patch."""
    allowed = _writable_ids(scope)
    if allowed is not None and not allowed:
        raise RunRequestError({"devices": "You can only view these devices; ask for permission to run scripts."})
    agents = await rmm_patch_overview.windows_agents(allowed)
    chosen = rmm_patch_overview.choose_agents(agents, agent_ids, every=every)
    if not chosen:
        raise RunRequestError({"devices": "None of the chosen devices is an active Windows device you can manage here."})
    return chosen


def _audit_metadata(scope: Scope, chosen, **values):
    return {"view": scope.view, "devices": len(chosen),
            "companies": sorted({int(agent["company_id"]) for agent in chosen}), **values}


async def _bulk_scan(request, scope: Scope, user, agent_ids, every):
    chosen = await _target_agents(scope, agent_ids, every)
    result = await rmm_patch_overview.queue_scans(chosen, user_id=user.get("id"))
    await audit.record(action="rmm.windows_updates.bulk_scan", request=request, user_id=user.get("id"),
                       **_audit_target(scope),
                       metadata=_audit_metadata(scope, chosen, every=every, run_ids=result["run_ids"]))
    return result


async def _bulk_install(request, scope: Scope, user, keys, agent_ids, every, reboot_mode, reboot_delay):
    keys = rmm_patch_overview.update_keys(keys)
    chosen = await _target_agents(scope, agent_ids, every)
    await confirm_if_many(request, len(chosen))
    result = await rmm_patch_overview.queue_installs(chosen, keys, reboot_mode=reboot_mode,
                                                     reboot_delay_minutes=reboot_delay, user_id=user.get("id"))
    await audit.record(action="rmm.windows_updates.bulk_install", request=request, user_id=user.get("id"),
                       **_audit_target(scope),
                       metadata=_audit_metadata(scope, chosen, updates=keys, every=every, reboot_mode=reboot_mode,
                                                run_ids=result["run_ids"]))
    return result


async def _action_scope(request, view, *, api=False):
    """The scope for a scan or install. Across companies, the technician needs
    script access in at least one company in view, checked per device."""
    context = await _context(request, write=view != "all", api=api)
    if isinstance(context, RedirectResponse):
        return context, None
    user, _, company_id, can_run = context
    scope = await overview_scope(request, user, company_id, can_run, view)
    if scope.view == "company" and not can_run:
        raise HTTPException(403, "Permission to run scripts is required")
    return scope, user


@router.post(PATH + "/scan", summary="Ask Windows devices for a fresh Windows Update scan")
async def bulk_scan(request: Request):
    form = await request.form()
    scope, user = await _action_scope(request, "all" if form.get("view") == "all" else "company")
    if isinstance(scope, RedirectResponse):
        return scope
    view = scope.view
    try:
        result = await _bulk_scan(request, scope, user, form.getlist("agent_ids"), patching.flag(form.get("every")))
    except RunRequestError as exc:
        return flash_redirect(overview_url(view), " ".join(exc.errors.values()), "error")
    message = _summary(result, "Scan")
    if result["queued"]:
        message += " Devices scan the next time they collect work, which can take a few minutes; refresh to see the results."
    return flash_redirect(overview_url(view), message, "success" if result["queued"] or result["already"] else "error")


@router.post(PATH + "/install", summary="Install chosen Windows updates on chosen devices")
async def bulk_install(request: Request):
    form = await request.form()
    scope, user = await _action_scope(request, "all" if form.get("view") == "all" else "company")
    if isinstance(scope, RedirectResponse):
        return scope
    view = scope.view
    try:
        result = await _bulk_install(
            request, scope, user, form.getlist("update_keys"), form.getlist("agent_ids"),
            patching.flag(form.get("every_eligible")), form.get("reboot_mode") or "never",
            form.get("reboot_delay_minutes"))
    except RunRequestError as exc:
        return flash_redirect(overview_url(view, UPDATES_SECTION), " ".join(exc.errors.values()), "error")
    message = _summary(result, "Installation")
    if result["queued"]:
        message += " Results appear in Scripts run history, and each device rescans when it finishes."
    return flash_redirect(overview_url(view, UPDATES_SECTION), message, "success" if result["queued"] else "error")


@router.get("/api/rmm/patching/overview", summary="Windows devices and their missing updates")
async def overview_api(request: Request, view: View = "company"):
    user, _, company_id, can_run = await _context(request, api=True)
    scope = await overview_scope(request, user, company_id, can_run, view)
    return {"view": scope.view, "can_view_all": scope.can_view_all,
            "can_run": scope.writable is None or bool(scope.writable),
            **await rmm_patch_overview.overview(scope.company_ids, writable=scope.writable)}


class BulkScanRequest(BaseModel):
    view: View = "company"
    all_devices: bool = False
    agent_ids: list[int] = Field(default_factory=list, max_length=rmm_patch_overview.MAX_DEVICES)


class BulkInstallRequest(BaseModel):
    view: View = "company"
    update_keys: list[str] = Field(min_length=1, max_length=rmm_patch_overview.MAX_UPDATE_KEYS)
    all_eligible: bool = False
    agent_ids: list[int] = Field(default_factory=list, max_length=rmm_patch_overview.MAX_DEVICES)
    reboot_mode: Literal["never", "no_users", "always"] = "never"
    reboot_delay_minutes: int = Field(default=15, ge=5, le=120)


def _api_error(exc):
    return JSONResponse({"detail": " ".join(exc.errors.values()), "errors": exc.errors}, status_code=400)


@router.post("/api/rmm/patching/scan", summary="Ask Windows devices for a fresh Windows Update scan")
async def bulk_scan_api(request: Request, payload: BulkScanRequest):
    scope, user = await _action_scope(request, payload.view, api=True)
    try:
        result = await _bulk_scan(request, scope, user, payload.agent_ids, payload.all_devices)
    except RunRequestError as exc:
        return _api_error(exc)
    return {"view": scope.view, **result}


@router.post("/api/rmm/patching/install", summary="Install chosen Windows updates on chosen devices")
async def bulk_install_api(request: Request, payload: BulkInstallRequest):
    scope, user = await _action_scope(request, payload.view, api=True)
    try:
        result = await _bulk_install(request, scope, user, payload.update_keys, payload.agent_ids,
                                     payload.all_eligible, payload.reboot_mode, payload.reboot_delay_minutes)
    except RunRequestError as exc:
        return _api_error(exc)
    return {"view": scope.view, **result}


@router.post("/api/rmm/patching/targeting/preview")
async def preview(request: Request, payload: TargetingPreviewRequest):
    user, _, company_id, _ = await _context(request, write=True, api=True)
    if payload.scope not in {"company", "global"}:
        raise HTTPException(422, "Choose this company or every company")
    if payload.scope == "global" and not user.get("is_super_admin"):
        raise HTTPException(403, "Only super admins can preview global policies")
    try:
        matches = rmm_targeting.compile_rules(payload.rules)
    except ValueError as exc:
        logger.debug("Patching targeting rules rejected", error=str(exc))
        return JSONResponse({"detail": "The targeting rules are invalid.",
                            "errors": {"target_rules": "The targeting rules are invalid."}}, status_code=400)
    agents = [a for a in await agents_repo.list_active_agents(
        company_id=None if payload.scope == "global" else company_id) if str(a.get("os") or "").lower() == "windows"]
    contexts = await targeting_repo.contexts_for_agents(agents)
    matched = [a for a in agents if matches(contexts.get(int(a["id"])))]
    return {"matched_count": len(matched), "eligible_count": len(contexts), "truncated": len(matched) > 100,
            "agents": [{"id": a["id"], "asset_id": a.get("asset_id"), "hostname": a.get("hostname"),
                        "company_name": contexts[int(a["id"])]["company"].get("name")} for a in matched[:100]]}


@router.get('/api/rmm/chocolatey/packages')
async def packages(request: Request, q: str = Query('', max_length=255)):
    await _context(request, api=True)
    from app.services import chocolatey_catalog as catalog
    try:
        return {'packages': await catalog.query(q), 'updated_at': await catalog.last_updated()}
    except catalog.CatalogUnavailable as exc:
        raise HTTPException(503, str(exc)) from None


@router.get('/api/rmm/assets/{asset_id:int}/software/upgrade')
async def software_upgrade_info(asset_id: int, request: Request, name: str = Query(..., min_length=1, max_length=255)):
    _, _, company_id, can_run = await _context(request, api=True, asset_id=asset_id)
    from .inventory_routes import _company_agent
    from app.services import rmm_software_updates, chocolatey_catalog
    agent = await _company_agent(company_id, asset_id)
    try:
        app = await rmm_software_updates.upgrade_for(agent, name)
    except chocolatey_catalog.CatalogUnavailable as exc:
        raise HTTPException(503, str(exc)) from None
    return {'application': app, 'can_run': can_run}


@router.post('/rmm/assets/{asset_id:int}/software/upgrade')
async def software_upgrade(asset_id: int, request: Request):
    context = await _context(request, write=True, asset_id=asset_id)
    if isinstance(context, RedirectResponse):
        return context
    user, _, company_id, _ = context
    from .inventory_routes import _company_agent
    from app.services import rmm_software_updates, chocolatey_catalog
    agent = await _company_agent(company_id, asset_id)
    form = await request.form()
    name = str(form.get('name') or '')
    if not 1 <= len(name) <= 255:
        raise HTTPException(422, 'Choose an installed application')
    try:
        run_id = await rmm_software_updates.queue(agent, name, user['id'])
    except RunRequestError as exc:
        return flash_redirect(f'/assets/{asset_id}#software', ' '.join(exc.errors.values()), 'error')
    except chocolatey_catalog.CatalogUnavailable as exc:
        return flash_redirect(f'/assets/{asset_id}#software', str(exc), 'error')
    await audit.record(action='rmm.software.upgrade', request=request, user_id=user['id'], entity_type='asset',
                       entity_id=asset_id, metadata={'name': name, 'run_id': run_id})
    return flash_redirect(f'/assets/{asset_id}#software', 'Upgrade queued. View results in Scripts run history.', 'success')


@router.post('/rmm/assets/{asset_id:int}/software/install')
async def software_install(asset_id: int, request: Request):
    """Manage one Chocolatey package on this device without a script."""
    context = await _context(request, write=True, asset_id=asset_id)
    if isinstance(context, RedirectResponse):
        return context
    user, _, company_id, _ = context
    from .inventory_routes import _company_agent
    from app.services import rmm_software_updates
    agent = await _company_agent(company_id, asset_id)
    form = await request.form()
    mode = str(form.get('mode') or 'install')
    force = patching.flag(form.get('force'))
    ignore_pending_reboots = patching.flag(form.get('ignore_pending_reboots', 'true'))
    ignore_checksums = patching.flag(form.get('ignore_checksums'))
    version = str(form.get('version') or '').strip() or None
    try:
        ids = rmm_software_updates.package_ids([form.get('package_id')])
        run_id = await rmm_software_updates.queue_apps(agent, ids, mode, user['id'],
            force=force, ignore_pending_reboots=ignore_pending_reboots, ignore_checksums=ignore_checksums,
            version=version)
    except RunRequestError as exc:
        return flash_redirect(f'/assets/{asset_id}#software', ' '.join(exc.errors.values()), 'error')
    await audit.record(action=f'rmm.software.{mode}', request=request, user_id=user['id'], entity_type='asset',
                       entity_id=asset_id, metadata={'package_ids': ids, 'run_id': run_id, 'mode': mode,
                                                    'force': force, 'ignore_pending_reboots': ignore_pending_reboots,
                                                    'ignore_checksums': ignore_checksums, 'version': version})
    if run_id is None:
        return flash_redirect(f'/assets/{asset_id}#software', 'No matching installed applications to upgrade.', 'info')
    return flash_redirect(f'/assets/{asset_id}#software',
                          f'{mode.title()} queued for {ids[0]}{f" {version}" if version else ""}. '
                          'View results in Scripts run history.', 'success')


class AppPushRequest(BaseModel):
    package_ids: list[str] = Field(min_length=1, max_length=20)
    mode: Literal['install', 'upgrade', 'uninstall'] = 'install'
    force: bool = False
    ignore_pending_reboots: bool = True
    ignore_checksums: bool = False
    version: str | None = Field(default=None, max_length=64,
                                description='Optional Chocolatey version for one package, such as 13.1.4413.46.')
    all_devices: bool = False
    agent_ids: list[int] = Field(default_factory=list, max_length=1000)


@router.post('/api/rmm/chocolatey/push')
async def push_apps(request: Request, payload: AppPushRequest):
    """Manage Chocolatey packages on chosen Windows devices of this company."""
    user, _, company_id, _ = await _context(request, write=True, api=True)
    from app.services import rmm_software_updates
    try:
        ids = rmm_software_updates.package_ids(payload.package_ids)
        version = rmm_software_updates.package_version(payload.version, ids, payload.mode)
    except RunRequestError as exc:
        return JSONResponse({'detail': ' '.join(exc.errors.values()), 'errors': exc.errors}, status_code=400)
    agents = [a for a in await agents_repo.list_active_agents(company_id=company_id)
              if str(a.get('os') or '').lower() == 'windows']
    if not payload.all_devices:
        chosen = set(payload.agent_ids)
        agents = [a for a in agents if int(a['id']) in chosen]
    if not agents:
        return JSONResponse({'detail': 'Choose at least one Windows device.',
                             'errors': {'agent_ids': 'Choose at least one Windows device.'}}, status_code=400)
    await confirm_if_many(request, len(agents))
    run_ids, not_needed, problems = [], 0, []
    for agent in agents:
        try:
            run_id = await rmm_software_updates.queue_apps(agent, ids, payload.mode, user['id'],
                force=payload.force, ignore_pending_reboots=payload.ignore_pending_reboots,
                ignore_checksums=payload.ignore_checksums, version=version)
        except RunRequestError as exc:
            problems.append({'agent_id': agent['id'], 'hostname': agent.get('hostname') or agent.get('agent_uid'),
                             'detail': ' '.join(exc.errors.values())})
            continue
        if run_id:
            run_ids.append(run_id)
        else:
            not_needed += 1
    await audit.record(action='rmm.software.push', request=request, user_id=user['id'], entity_type='company',
                       entity_id=company_id, metadata={'package_ids': ids, 'mode': payload.mode, 'run_ids': run_ids,
                                                      'force': payload.force, 'ignore_pending_reboots': payload.ignore_pending_reboots,
                                                      'ignore_checksums': payload.ignore_checksums,
                                                      'version': version})
    return {'queued': len(run_ids), 'run_ids': run_ids, 'not_needed': not_needed, 'problems': problems}


@router.get('/api/rmm/agent/chocolatey/sources')
async def agent_sources(agent: dict = Depends(get_current_rmm_agent)):
    from app.services import chocolatey_sources
    if str(agent.get('os') or '').lower() != 'windows':
        raise HTTPException(400, 'Chocolatey requires Windows')
    try:
        config = await chocolatey_sources.for_company(int(agent['company_id']), secrets=True)
    except ValueError:
        raise HTTPException(503, 'Chocolatey source configuration is invalid') from None
    # Reuse the same reconciliation implementation used before application jobs.
    script = chocolatey_sources.script() + '''
$ErrorActionPreference = 'Stop'
$mutex = New-Object Threading.Mutex($false, 'Global\\MyPortalPatchManagement')
if (-not $mutex.WaitOne(0)) { throw 'A patch operation is running; retry source reconciliation later.' }
try { $sources = $env:MYPORTAL_CHOCO_SOURCES | ConvertFrom-Json; Sync-ChocolateySources @($sources) }
finally { $mutex.ReleaseMutex(); $mutex.Dispose() }
'''
    return JSONResponse({'script': script, 'sources': config}, headers={'Cache-Control': 'no-store'})
