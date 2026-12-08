"""Super-admin SMS Gate connection health endpoint."""

from __future__ import annotations

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from app.api.dependencies.auth import require_super_admin
from app.services.sms_gate.health import SMSGateHealth, check_health

router = APIRouter(prefix="/api/integration-modules/sms-gate", tags=["SMS Gate"])


class SMSGateDeviceResponse(BaseModel):
    id: str
    name: str
    last_seen: str | None = Field(default=None, description="Last contact with SMS Gate (ISO-8601, UTC).")
    stale: bool


class SMSGateHealthResponse(BaseModel):
    healthy: bool
    configured: bool
    server_reachable: bool
    credentials_valid: bool
    devices: list[SMSGateDeviceResponse]
    missing_webhooks: list[str]
    phone_server_address: str = Field(description="Server address to enter in the SMS Gate phone app.")
    problems: list[str]

    @classmethod
    def from_health(cls, health: SMSGateHealth) -> "SMSGateHealthResponse":
        return cls(
            healthy=health.healthy,
            configured=health.configured,
            server_reachable=health.server_reachable,
            credentials_valid=health.credentials_valid,
            devices=[
                SMSGateDeviceResponse(
                    id=device.id,
                    name=device.name,
                    last_seen=device.last_seen.isoformat() if device.last_seen else None,
                    stale=device.stale,
                )
                for device in health.devices
            ],
            missing_webhooks=list(health.missing_webhooks),
            phone_server_address=health.phone_server_address,
            problems=list(health.problems),
        )


@router.get(
    "/health",
    summary="Check the SMS Gate connection",
    response_model=SMSGateHealthResponse,
    dependencies=[Depends(require_super_admin)],
)
async def get_sms_gate_health() -> SMSGateHealthResponse:
    """Report whether the SMS Gate server, phone and webhooks are working. Super admin only."""

    return SMSGateHealthResponse.from_health(await check_health())
