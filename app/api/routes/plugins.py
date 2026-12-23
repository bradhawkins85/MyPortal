"""Admin API for plugin lifecycle management."""

from __future__ import annotations

import hashlib

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile, status
from loguru import logger

from app.api.dependencies.auth import require_super_admin
from app.api.routes.auth import require_password_reauthentication
from app.core.config import get_settings
from app.core.features import get_registry
from app.core.plugin_loader import get_plugin_loader
from app.core.plugin_signing import is_signed_by, parse_trusted_keys
from app.repositories import plugin_registry as plugin_registry_repo
from app.services import audit as audit_service

MAX_PLUGIN_ZIP_BYTES = 20 * 1024 * 1024

router = APIRouter(prefix="/api/plugins", tags=["Plugins"])


async def _audit(verb: str, request: Request, current_user: dict, metadata: dict) -> None:
    await audit_service.record(
        action=f"plugin.{verb}",
        request=request,
        user_id=int(current_user["id"]),
        entity_type="plugin",
        metadata=metadata,
    )


@router.get("/")
async def list_plugins(current_user: dict = Depends(require_super_admin)) -> dict[str, list[dict]]:
    loader = get_plugin_loader()
    rows = await loader.list_admin_rows(get_registry())
    return {"plugins": rows}


@router.post("/{slug}/enable")
async def enable_plugin(
    slug: str, request: Request, current_user: dict = Depends(require_super_admin)
) -> dict[str, str]:
    if not slug.startswith("plugin."):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid plugin slug.")
    await plugin_registry_repo.set_enabled(slug, True)
    registry = get_registry()
    try:
        await registry.load(slug)
    except ModuleNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"Unknown plugin '{slug}'"
        ) from exc
    await _audit("enable", request, current_user, {"plugin": slug})
    return {"slug": slug, "status": "enabled"}


@router.post("/{slug}/disable")
async def disable_plugin(
    slug: str, request: Request, current_user: dict = Depends(require_super_admin)
) -> dict[str, str]:
    if not slug.startswith("plugin."):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid plugin slug.")
    await plugin_registry_repo.set_enabled(slug, False)
    await get_registry().unload(slug)
    await _audit("disable", request, current_user, {"plugin": slug})
    return {"slug": slug, "status": "disabled"}


async def _read_plugin_zip(upload: UploadFile) -> bytes:
    """Read an uploaded ZIP file, stopping once it is over the size limit."""
    content = bytearray()
    while chunk := await upload.read(1024 * 1024):
        content.extend(chunk)
        if len(content) > MAX_PLUGIN_ZIP_BYTES:
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail=f"Plugin ZIP files can be up to {MAX_PLUGIN_ZIP_BYTES // (1024 * 1024)} MB.",
            )
    return bytes(content)


def _trusted_keys() -> list[Ed25519PublicKey]:
    try:
        return parse_trusted_keys(get_settings().plugin_trusted_keys)
    except ValueError as exc:
        # Refuse the install: treating a typo as "no keys" would switch the
        # signature check off.
        logger.error("Plugin install blocked: {error}", error=str(exc))
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="PLUGIN_TRUSTED_KEYS is not set up correctly, so plugins cannot be installed.",
        ) from exc


@router.post(
    "/install",
    summary="Install a plugin",
    description=(
        "Installs a plugin from a ZIP file or a directory inside the plugin folder. "
        "Needs the signed-in administrator's current password. When "
        "``PLUGIN_TRUSTED_KEYS`` is set, only ZIP files with a valid "
        "``plugin_signature`` are accepted."
    ),
)
async def install_plugin(
    request: Request,
    plugin_path: str | None = Form(default=None),
    plugin_zip: UploadFile | None = File(default=None),
    plugin_signature: str = Form(default="", max_length=200),
    current_password: str = Form(default="", max_length=1024),
    current_user: dict = Depends(require_super_admin),
) -> dict[str, object]:
    if bool(plugin_path) == bool(plugin_zip):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Provide exactly one of plugin_path or plugin_zip.",
        )
    # A plugin runs with the portal's own privileges, so a borrowed or stolen
    # session alone must not be able to add one.
    await require_password_reauthentication(request, current_user, current_password)

    trusted_keys = _trusted_keys()
    if trusted_keys and plugin_path:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This portal only installs signed plugin ZIP files.",
        )
    content = await _read_plugin_zip(plugin_zip) if plugin_zip else b""
    if trusted_keys and not is_signed_by(trusted_keys, content, plugin_signature):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The signature is missing or was not made by a trusted key.",
        )
    details: dict[str, object] = (
        {"origin": "directory", "path": plugin_path}
        if plugin_path
        else {
            "origin": "zip",
            "sha256": hashlib.sha256(content).hexdigest(),
            "signed": bool(trusted_keys),
        }
    )

    loader = get_plugin_loader()
    try:
        if plugin_path:
            installed = await loader.install_from_directory(plugin_path)
        else:
            installed = await loader.install_from_zip(content)
        loaded = await loader.load_all(get_registry())
    except Exception as exc:
        await _audit(
            "install", request, current_user, {**details, "outcome": "failure"}
        )
        if isinstance(exc, ValueError):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        logger.error("Plugin install failed: {error}", error=str(exc))
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Plugin installation failed.",
        ) from exc

    await _audit(
        "install",
        request,
        current_user,
        {"plugins": sorted(set(installed)), **details, "outcome": "success"},
    )
    return {"installed": sorted(set(installed)), "loaded": sorted(set(loaded))}
