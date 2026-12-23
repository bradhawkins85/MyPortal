from __future__ import annotations

from collections.abc import Sequence
from ipaddress import ip_address, ip_network

from fastapi import Depends, HTTPException, Request, status

from app.api.dependencies.database import require_database
from app.core.config import get_settings
from app.core.logging import log_warning
from app.repositories import api_keys as api_key_repo
from app.security.client_ip import get_client_ip

# Keys already warned about in this process (empty permissions list).  Keeps
# the warning log readable while still surfacing every unscoped key once.
_warned_unscoped_keys: set[int] = set()


def _warn_unscoped_api_key(record: dict) -> None:
    try:
        key_id = int(record["id"])
    except (KeyError, TypeError, ValueError):
        return
    if key_id in _warned_unscoped_keys:
        return
    _warned_unscoped_keys.add(key_id)
    log_warning(
        "API key with no endpoint permissions is being used",
        api_key_id=key_id,
        hint=(
            "empty permissions list grants access to every API-key endpoint; "
            "assign explicit permissions or enable "
            "API_KEYS_DEFAULT_DENY_WHEN_UNSCOPED"
        ),
    )


class CompanyAccessDenied(HTTPException):
    """A company was asked for that the caller may not reach."""

    def __init__(self, company_id: int, detail: str) -> None:
        super().__init__(status_code=status.HTTP_403_FORBIDDEN, detail=detail)
        self.company_id = company_id


def require_api_key_company_access(record: dict, company_id: int) -> None:
    if company_id not in api_key_company_ids(record):
        raise CompanyAccessDenied(company_id, "API key not permitted for this company")


def api_key_company_ids(record: dict | None) -> set[int]:
    """Return the companies a key is limited to (empty = no company limit)."""
    return {int(value) for value in (record or {}).get("allowed_company_ids") or []}


def enforce_api_key_company_limit(record: dict | None, company_id: int) -> None:
    """Refuse a company-limited key on another company's data.

    Every API-key route that touches company data must call this. Keys created
    without a company limit keep access to every company; use
    :func:`require_api_key_company_access` where a limit is mandatory.
    """
    if record and api_key_company_ids(record):
        require_api_key_company_access(record, company_id)


async def _resolve_api_key_record(request: Request, record: dict) -> dict:
    # Forwarded headers are only honoured from TRUSTED_PROXIES; reading them
    # directly would let a caller spoof an allowed address.
    source_ip = get_client_ip(request, default="") or ""
    permissions: Sequence[dict[str, Sequence[str]]] = record.get("permissions") or []
    if permissions:
        route = request.scope.get("route")
        route_path = getattr(route, "path", request.url.path)
        method = request.method.upper()
        allowed = False
        for entry in permissions:
            path = entry.get("path")
            methods = {str(value).upper() for value in entry.get("methods", [])}
            if not path or not methods:
                continue
            if route_path == path and (method in methods or (method == "HEAD" and "GET" in methods)):
                allowed = True
                break
        if not allowed:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="API key not permitted for this endpoint",
            )
    else:
        # No explicit permission list: historically this meant unrestricted
        # access to every API-key endpoint.  Operators can flip this to
        # default-deny once existing keys carry explicit permissions.
        if get_settings().api_keys_default_deny_when_unscoped:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="API key has no endpoint permissions configured",
            )
        _warn_unscoped_api_key(record)
    restrictions: Sequence[dict[str, str]] = record.get("ip_restrictions") or []
    if restrictions:
        try:
            client_ip = ip_address(source_ip)
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="API key not permitted from this IP address",
            )
        allowed_ip = False
        for entry in restrictions:
            cidr = str(entry.get("cidr") or "").strip()
            if not cidr:
                continue
            try:
                network = ip_network(cidr, strict=False)
            except ValueError:
                continue
            if client_ip in network:
                allowed_ip = True
                break
        if not allowed_ip:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="API key not permitted from this IP address",
            )
    await api_key_repo.record_api_key_usage(record["id"], source_ip or "unknown")
    request.state.api_key_id = record["id"]
    # Names the key in audit entries; the prefix alone cannot be used to sign in.
    request.state.api_key_label = record.get("key_prefix")
    return record


async def _lookup_api_key(request: Request, api_key_value: str | None) -> dict | None:
    if not api_key_value:
        return None
    record = await api_key_repo.get_api_key_record(api_key_value)
    if not record:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid API key")
    return await _resolve_api_key_record(request, record)


async def require_api_key(
    request: Request,
    _: None = Depends(require_database),
) -> dict:
    api_key_value = request.headers.get("x-api-key")
    if not api_key_value:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="API key required")
    record = await _lookup_api_key(request, api_key_value)
    if record is None:  # pragma: no cover - defensive guard
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid API key")
    return record


async def require_scoped_api_key(record: dict = Depends(require_api_key)) -> dict:
    """Like :func:`require_api_key`, but refuse keys with no endpoint permissions.

    Use it on endpoints that hand out secrets or accept files other devices
    will run (the Windows build agent). An unscoped key is a key someone
    created for something else, and must never reach these endpoints, whatever
    ``API_KEYS_DEFAULT_DENY_WHEN_UNSCOPED`` says.
    """
    if not record.get("permissions"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "This endpoint needs an API key that is limited to it. "
                "Add the endpoint to the key's permissions on the API keys page."
            ),
        )
    return record


async def get_optional_api_key(
    request: Request,
    _: None = Depends(require_database),
) -> dict | None:
    api_key_value = request.headers.get("x-api-key")
    if not api_key_value:
        return None
    return await _lookup_api_key(request, api_key_value)
