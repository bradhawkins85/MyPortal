"""Regression tests for actionable Exchange Online command failures."""

from unittest.mock import patch

import httpx
import pytest

from app.services.m365 import M365Error, _exo_invoke_command


@pytest.mark.anyio("asyncio")
async def test_exo_invoke_command_surfaces_json_error_message():
    class Response:
        status_code = 403
        text = '{"error":{"message":"The role assigned to application is not supported."}}'

        def json(self):
            return {
                "error": {
                    "message": "The role assigned to application is not supported."
                }
            }

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, *args, **kwargs):
            return Response()

    with patch("app.services.m365.httpx.AsyncClient", Client):
        with pytest.raises(M365Error) as exc_info:
            await _exo_invoke_command(
                "token",
                "tenant-id",
                "Set-AntiPhishPolicy",
                {"EnableSimilarDomainsSafetyTips": True},
            )

    assert exc_info.value.http_status == 403
    message = str(exc_info.value)
    assert message.startswith(
        "Exchange Online Set-AntiPhishPolicy failed (403): "
        "The role assigned to application is not supported."
    )
    assert "Exchange Administrator role" in message


@pytest.mark.anyio("asyncio")
async def test_exo_invoke_command_sanitizes_and_bounds_plain_text_error():
    class Response:
        status_code = 400
        text = "invalid parameter\nfor request\t" + ("x" * 600)

        def json(self):
            raise ValueError("not JSON")

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, *args, **kwargs):
            return Response()

    with patch("app.services.m365.httpx.AsyncClient", Client):
        with pytest.raises(M365Error) as exc_info:
            await _exo_invoke_command("token", "tenant-id", "Set-AntiPhishPolicy")

    detail = str(exc_info.value).split(": ", 1)[1]
    assert "\n" not in detail
    assert "\t" not in detail
    assert len(detail) == 500


@pytest.mark.anyio("asyncio")
async def test_exo_invoke_command_appends_cmdlet_detail_to_generic_message():
    body = {
        "error": {
            "code": "BadRequest",
            "message": "Invalid Operation",
            "details": [
                {
                    "code": "Context",
                    "target": "",
                    "message": (
                        "Ex6F9304|Microsoft.Exchange.Configuration.Tasks.TaskException|"
                        "The length of the property is too long."
                    ),
                }
            ],
            "innererror": {"message": "The length of the property is too long."},
        }
    }

    class Response:
        status_code = 400
        text = "{}"

        def json(self):
            return body

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, *args, **kwargs):
            return Response()

    with patch("app.services.m365.httpx.AsyncClient", Client):
        with pytest.raises(M365Error) as exc_info:
            await _exo_invoke_command("token", "tenant-id", "Set-MailboxMessageConfiguration")

    assert str(exc_info.value) == (
        "Exchange Online Set-MailboxMessageConfiguration failed (400): "
        "Invalid Operation - The length of the property is too long."
    )


def _client_returning(response):
    class Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, *args, **kwargs):
            return response

    return Client


@pytest.mark.anyio("asyncio")
async def test_exo_invoke_command_explains_empty_401():
    response = httpx.Response(
        401,
        headers={
            "WWW-Authenticate": (
                'Bearer client_id="00000002-0000-0ff1-ce00-000000000000", '
                'error="invalid_token", '
                'error_description="The token is missing the required role."'
            )
        },
        request=httpx.Request("POST", "https://outlook.office365.com/"),
    )

    with patch("app.services.m365.httpx.AsyncClient", _client_returning(response)):
        with pytest.raises(M365Error) as exc_info:
            await _exo_invoke_command("token", "tenant-id", "Set-Mailbox")

    message = str(exc_info.value)
    assert exc_info.value.http_status == 401
    assert message.startswith(
        "Exchange Online Set-Mailbox failed (401): The token is missing the required role."
    )
    assert "Exchange.ManageAsApp" in message
    assert "Exchange Administrator" in message


@pytest.mark.anyio("asyncio")
async def test_exo_invoke_command_explains_401_without_any_detail():
    response = httpx.Response(
        401, request=httpx.Request("POST", "https://outlook.office365.com/")
    )

    with patch("app.services.m365.httpx.AsyncClient", _client_returning(response)):
        with pytest.raises(M365Error) as exc_info:
            await _exo_invoke_command("token", "tenant-id", "Set-Mailbox")

    message = str(exc_info.value)
    assert message.startswith(
        "Exchange Online Set-Mailbox failed (401). Exchange Online did not accept"
    )
    assert "Exchange.ManageAsApp" in message
