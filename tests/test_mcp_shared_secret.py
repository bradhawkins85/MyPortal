"""What a caller holding only an MCP shared secret can and cannot decide."""

from __future__ import annotations

import hashlib
import json
from unittest.mock import AsyncMock

import pytest

from app.services.mcp import access, chatgpt, ollama

SECRET = "shared-secret"
SERVERS = [
    pytest.param(chatgpt, "createTicketReply", "listTools", "callTool", id="chatgpt"),
    pytest.param(ollama, "create_ticket_reply", "tools/list", "tools/call", id="ollama"),
]


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def settings(monkeypatch):
    values = {
        "shared_secret_hash": hashlib.sha256(SECRET.encode()).hexdigest(),
        "allowed_actions": ["createTicketReply", "create_ticket_reply"],
        "allow_ticket_replies": True,
        "system_user_id": 3,
    }
    module = {"enabled": True, "settings": values}
    for server in (chatgpt, ollama):
        monkeypatch.setattr(server.modules_service, "get_module", AsyncMock(return_value=module))
    return values


@pytest.fixture
def written(monkeypatch):
    create = AsyncMock(return_value=({"id": 1}, {"id": 2}))
    monkeypatch.setattr(access, "create_reply", create)
    return create


def _reply(tool, call):
    arguments = {"ticket_id": 1, "body": "hi", "author_id": 99}
    return {"jsonrpc": "2.0", "id": 1, "method": call, "params": {"name": tool, "arguments": arguments}}


@pytest.mark.anyio
@pytest.mark.parametrize(("server", "tool", "list_tools", "call"), SERVERS)
async def test_replies_are_always_written_as_the_configured_user(
    settings, written, server, tool, list_tools, call
):
    await server.handle_rpc_request(_reply(tool, call), f"Bearer {SECRET}")
    assert written.await_args.kwargs["author_id"] == 3


@pytest.mark.anyio
@pytest.mark.parametrize(("server", "tool", "list_tools", "call"), SERVERS)
async def test_naming_an_author_does_not_replace_the_configured_user(
    settings, written, server, tool, list_tools, call
):
    settings["system_user_id"] = None
    with pytest.raises(Exception, match="system user"):
        await server.handle_rpc_request(_reply(tool, call), f"Bearer {SECRET}")
    written.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize(("server", "tool", "list_tools", "call"), SERVERS)
async def test_the_reply_tool_does_not_offer_an_author(
    settings, server, tool, list_tools, call
):
    body = {"jsonrpc": "2.0", "id": 1, "method": list_tools}
    response = await server.handle_rpc_request(body, f"Bearer {SECRET}")
    assert tool in json.dumps(response)
    assert "author_id" not in json.dumps(response)


@pytest.mark.anyio
@pytest.mark.parametrize("field", ["accessToken", "token", "apiKey"])
@pytest.mark.parametrize("header", [None, "", "Basic abc"])
async def test_chatgpt_reads_the_secret_from_the_header_only(settings, field, header):
    body = {"jsonrpc": "2.0", "id": 1, "method": "listTools", field: SECRET}
    with pytest.raises(chatgpt.ChatGPTMCPError) as exc:
        await chatgpt.handle_rpc_request(body, header)
    assert exc.value.status_code == 401
