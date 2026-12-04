"""System-created tickets must open with the configured default status.

Passing a literal ``"open"`` to ``create_ticket`` bypassed the default set in
Edit statuses, because ``resolve_status_or_default`` keeps any status that
exists. Automated creators pass ``None`` so the default is applied.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from app.services import rmm_actions
from app.services import tickets as tickets_service

APP_DIR = Path(__file__).resolve().parents[1] / "app"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
async def test_rmm_raise_ticket_defers_to_default_status(monkeypatch):
    captured: dict[str, object] = {}

    async def fake_create_ticket(**kwargs):
        captured.update(kwargs)
        return {"id": 9, **kwargs}

    monkeypatch.setattr(tickets_service, "create_ticket", fake_create_ticket)

    await rmm_actions.raise_ticket(
        agent={"company_id": 1, "asset_id": None},
        subject="Disk space low",
        description="C: below 10%",
        reference="rmm-check:1",
    )

    assert captured["status"] is None


@pytest.mark.anyio
async def test_resolve_status_or_default_none_returns_configured_default(monkeypatch):
    async def fake_default_status():
        return {"tech_status": "new"}

    monkeypatch.setattr(tickets_service.ticket_status_repo, "get_default_status", fake_default_status)

    assert await tickets_service.resolve_status_or_default(None) == "new"


def _hardcoded_open_create_calls() -> list[str]:
    offenders: list[str] = []
    for path in APP_DIR.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
            if name != "create_ticket":
                continue
            for keyword in node.keywords:
                if (
                    keyword.arg == "status"
                    and isinstance(keyword.value, ast.Constant)
                    and keyword.value.value == "open"
                ):
                    offenders.append(f"{path.relative_to(APP_DIR.parent)}:{node.lineno}")
    return offenders


def test_no_ticket_creator_hardcodes_open_status():
    assert _hardcoded_open_create_calls() == []
