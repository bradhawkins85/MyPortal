from __future__ import annotations

import pytest

from app.services import message_templates as service
from app.services import value_templates


def _row(content: str) -> dict:
    return {
        "id": 1,
        "slug": "greeting",
        "name": "Greeting",
        "description": None,
        "content_type": "text/plain",
        "content": content,
        "created_at": None,
        "updated_at": None,
    }


@pytest.fixture
def database(monkeypatch):
    state = {"fingerprint": (1, 1, "2026-12-04T00:00:00", 10), "content": "Hello old", "list_calls": 0}

    async def fake_fingerprint():
        return state["fingerprint"]

    async def fake_list_templates(*, limit=100, offset=0, **_):
        state["list_calls"] += 1
        return [_row(state["content"])] if offset == 0 else []

    monkeypatch.setattr(service.template_repo, "get_templates_fingerprint", fake_fingerprint)
    monkeypatch.setattr(service.template_repo, "list_templates", fake_list_templates)
    monkeypatch.setattr(service, "get_redis_client", lambda: None)
    yield state
    service._set_cache([])
    monkeypatch.setattr(service, "_CACHE_FINGERPRINT", None)


@pytest.mark.asyncio
async def test_render_uses_template_edited_by_another_worker(database):
    await service.refresh_cache()
    assert await value_templates.render_string_async("{{ template.greeting }}", {}) == "Hello old"

    # Another worker saves an edit: the database changes, this worker's cache does not.
    database["content"] = "Hello new"
    database["fingerprint"] = (1, 1, "2026-12-04T00:00:05", 10)

    assert await value_templates.render_string_async("{{ template.greeting }}", {}) == "Hello new"
    assert await value_templates.render_string_async("{{ TEMPLATE_GREETING }}", {}) == "Hello new"


@pytest.mark.asyncio
async def test_unchanged_templates_are_not_reloaded(database):
    await service.refresh_cache()
    calls = database["list_calls"]

    await service.ensure_cache_current()
    await service.ensure_cache_current()

    assert database["list_calls"] == calls


@pytest.mark.asyncio
async def test_fingerprint_failure_keeps_existing_cache(database, monkeypatch):
    await service.refresh_cache()

    async def broken_fingerprint():
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(service.template_repo, "get_templates_fingerprint", broken_fingerprint)

    await service.ensure_cache_current()

    assert service.get_template_from_cache("greeting")["content"] == "Hello old"
