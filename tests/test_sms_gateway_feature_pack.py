"""Smoke tests for the ``sms_gateway`` feature pack."""

from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi import FastAPI

from app.core.config import Settings
from app.core.features import init_registry
from app.features.sms_gateway import PACK


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_sms_gateway_pack_manifest_mounts_webhook_router():
    from app.features.sms_gateway.webhook import router

    assert PACK.slug == "sms_gateway"
    from app.features.sms_gateway.health import router as health_router

    from app.features.sms_gateway.ticket_replies import router as replies_router

    assert PACK.version == "1.4.0"
    from app.features.sms_gateway.inbox import router as inbox_router

    assert PACK.routers == (router, health_router, replies_router, inbox_router)
    assert any(route.path == "/admin/sms" for route in inbox_router.routes)
    paths = {route.path for route in replies_router.routes}
    assert "/api/tickets/{ticket_id}/sms-status" in paths
    assert "/admin/tickets/{ticket_id:int}/replies/{reply_id:int}/sms/retry" in paths
    assert any(route.path == "/api/integration-modules/sms-gate/health" for route in health_router.routes)
    assert any(route.path == "/api/integration-modules/sms-gate/webhook" for route in router.routes)


def test_sms_gateway_pack_is_enabled_by_default():
    default_feature_packs = str(Settings.model_fields["feature_packs"].default).split(",")
    assert "sms_gateway" in default_feature_packs

    env_example = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")
    assert "FEATURE_PACKS=" not in env_example


def test_sms_gateway_pack_loads_and_reloads_cleanly():
    async def _run() -> None:
        test_app = FastAPI()
        registry = init_registry(test_app)

        await registry.load("sms_gateway")
        loaded = registry.get("sms_gateway")
        assert loaded is not None
        assert loaded.pack.slug == "sms_gateway"
        assert loaded.mounted_routes

        await registry.reload("sms_gateway")
        reloaded = registry.get("sms_gateway")
        assert reloaded is not None
        assert reloaded.pack.slug == "sms_gateway"
        assert reloaded.mounted_routes

        await registry.unload_all()

    asyncio.run(_run())


def test_sms_gateway_pack_runs_webhook_registration_job():
    from app.services.sms_gate.registration import run_registration_loop

    assert PACK.background_jobs == (run_registration_loop,)
