import asyncio

from app.repositories import calls


class ModuleRepoStub:
    def __init__(self, module):
        self.module = module
        self.updated = None
        self.upserted = None

    async def get_module(self, slug):
        assert slug == "calls"
        return self.module

    async def update_module(self, slug, *, settings):
        assert slug == "calls"
        self.updated = settings
        if self.module is not None:
            self.module = {**self.module, "settings": settings}
        return self.module

    async def upsert_module(self, **kwargs):
        self.upserted = kwargs
        self.module = {"settings": kwargs["settings"]}
        return self.module


def test_get_or_create_webhook_token_replaces_placeholder(monkeypatch):
    async def run():
        stub = ModuleRepoStub(
            {
                "settings": {
                    "webhook_token": "obscure_static_id_for_security",
                    "webhook_path": "/phonewebhook/{obscure_static_id_for_security}/",
                    "supported_variables": ["remote"],
                }
            }
        )
        monkeypatch.setattr(calls, "module_repo", stub)
        monkeypatch.setattr(calls, "_ensure_connection", _noop)
        monkeypatch.setattr(calls, "_generate_webhook_token", lambda: "generated-token")

        token = await calls.get_or_create_webhook_token()

        assert token == "generated-token"
        assert stub.updated["webhook_token"] == "generated-token"
        assert stub.updated["webhook_path"] == "/phonewebhook/generated-token/"
        assert stub.updated["supported_variables"] == ["remote"]

    asyncio.run(run())


def test_get_or_create_webhook_token_keeps_existing_token(monkeypatch):
    async def run():
        stub = ModuleRepoStub(
            {
                "settings": {
                    "webhook_token": "existing-token",
                    "webhook_path": "/phonewebhook/existing-token/",
                }
            }
        )
        monkeypatch.setattr(calls, "module_repo", stub)
        monkeypatch.setattr(calls, "_ensure_connection", _noop)

        token = await calls.get_or_create_webhook_token()

        assert token == "existing-token"
        assert stub.updated is None

    asyncio.run(run())


async def _noop():
    return None


def _run(coro):
    return asyncio.run(coro)


def test_webhook_token_is_valid_accepts_only_the_stored_token(monkeypatch):
    stub = ModuleRepoStub({"settings": {"webhook_token": "stored-token"}})
    monkeypatch.setattr(calls, "module_repo", stub)
    monkeypatch.setattr(calls, "_ensure_connection", _noop)

    assert _run(calls.webhook_token_is_valid("stored-token")) is True
    assert _run(calls.webhook_token_is_valid("1")) is False
    assert _run(calls.webhook_token_is_valid("stored-token-x")) is False
    assert _run(calls.webhook_token_is_valid("")) is False
    assert stub.updated is None and stub.upserted is None


def test_webhook_token_is_valid_rejects_when_no_usable_token_is_stored(monkeypatch):
    for module in (
        None,
        {"settings": {}},
        {"settings": {"webhook_token": ""}},
        {"settings": {"webhook_token": "obscure_static_id_for_security"}},
        {"settings": {"webhook_token": "{token}"}},
    ):
        stub = ModuleRepoStub(module)
        monkeypatch.setattr(calls, "module_repo", stub)
        monkeypatch.setattr(calls, "_ensure_connection", _noop)
        stored = ((module or {}).get("settings") or {}).get("webhook_token")
        assert _run(calls.webhook_token_is_valid(stored or "")) is False
        assert _run(calls.webhook_token_is_valid("anything")) is False


def test_phone_webhook_route_rejects_unknown_token_without_recording(monkeypatch):
    from app.features.calls import routes

    recorded = []

    async def fake_is_valid(token):
        return token == "stored-token"

    async def fake_create(**kwargs):
        recorded.append(kwargs)
        return {"id": 7}

    monkeypatch.setattr(routes.calls_repo, "webhook_token_is_valid", fake_is_valid)
    monkeypatch.setattr(routes.calls_repo, "create_call_event", fake_create)

    class _Request:
        query_params = type("Q", (), {"multi_items": lambda self: [("event", "Incoming Call")]})()
        client = None
        headers = {}

    import pytest
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as excinfo:
        _run(routes.receive_phone_webhook("1", _Request()))
    assert excinfo.value.status_code == 404
    assert recorded == []

    response = _run(routes.receive_phone_webhook("stored-token", _Request()))
    assert response.status_code == 200
    assert len(recorded) == 1
