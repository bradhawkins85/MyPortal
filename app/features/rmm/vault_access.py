"""Who may see an RMM secret kept in the credential vault (recovery keys, admin passwords)."""

from __future__ import annotations

from fastapi import HTTPException, Request, Response, status

from app.api.routes import vault as vault_routes
from app.security.rate_limiter import SimpleRateLimiter


async def can_view(user: dict, company_id: int) -> bool:
    """Whether to offer secrets on a page: the same rule as showing one."""

    try:
        await vault_routes._authorize(user, company_id, write=True)
    except HTTPException:
        return False
    return True


async def require_view(request: Request, user: dict, company_id: int, limiter: SimpleRateLimiter) -> None:
    """Allow showing one secret: vault edit access, not impersonating, and not too many in a row."""

    await vault_routes._authorize(user, company_id, write=True)
    vault_routes._deny_impersonation(request)
    allowed, retry_after = await limiter.check(str(user["id"]))
    if not allowed:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "You've viewed a lot of these. Try again in a few minutes.",
                            headers={"Retry-After": str(int(retry_after or 60))})


def no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
