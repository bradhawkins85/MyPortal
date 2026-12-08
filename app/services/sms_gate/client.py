"""Async client for the SMS Gate third-party API (end-to-end encrypted)."""

from __future__ import annotations

import base64
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx

from . import e2e
from .config import SMSGateConfig

_ENCRYPTED_PREFIX = b"$aes-256-cbc/"


@dataclass
class OutboundAttachment:
    filename: str
    content_type: str
    data: bytes


class SMSGateError(RuntimeError):
    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class SMSGateClient:
    def __init__(
        self,
        config: SMSGateConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 15.0,
    ) -> None:
        self._config = config
        self._transport = transport
        self._timeout = timeout
        self._api = f"{config.base_url}/api/3rdparty/v1"

    async def _request(self, method: str, path: str, *, json: Any = None) -> httpx.Response:
        try:
            async with httpx.AsyncClient(
                transport=self._transport,
                timeout=self._timeout,
                auth=(self._config.username, self._config.password),
            ) as http:
                response = await http.request(method, f"{self._api}{path}", json=json)
        except httpx.HTTPError as exc:
            raise SMSGateError(f"SMS Gate request failed: {type(exc).__name__}") from exc
        if not response.is_success:
            raise SMSGateError(
                f"SMS Gate returned HTTP {response.status_code} for {method} {path.split('?')[0]}",
                response.status_code,
            )
        return response

    def _enc(self, value: str) -> str:
        return e2e.encrypt(value, self._config.passphrase)

    async def send(
        self,
        phone_numbers: Sequence[str],
        text: str,
        attachments: Sequence[OutboundAttachment] = (),
    ) -> str:
        body: dict[str, Any] = {
            "phoneNumbers": [self._enc(number) for number in phone_numbers],
            "isEncrypted": True,
        }
        if attachments:
            body["mmsMessage"] = {
                "text": self._enc(text),
                "attachments": [
                    {
                        "contentType": item.content_type,
                        "name": self._enc(item.filename),
                        "data": self._enc(base64.b64encode(item.data).decode("ascii")),
                    }
                    for item in attachments
                ],
            }
        else:
            body["textMessage"] = {"text": self._enc(text)}
        response = await self._request("POST", "/messages", json=body)
        try:
            return str(response.json()["id"])
        except (ValueError, KeyError, TypeError) as exc:
            raise SMSGateError("SMS Gate response did not include a message id") from exc

    async def get_inbox_attachment(self, message_id: str, part_id: int) -> bytes:
        response = await self._request("GET", f"/inbox/{quote(message_id, safe='')}/attachments/{part_id}")
        content = response.content
        if content.startswith(_ENCRYPTED_PREFIX):
            try:
                decoded = e2e.decrypt(content.decode("ascii"), self._config.passphrase)
                return base64.b64decode(decoded)
            except ValueError as exc:
                raise SMSGateError("Unable to decrypt SMS Gate attachment") from exc
        return content

    async def upsert_webhook(self, webhook_id: str, url: str, event: str) -> None:
        await self._request("POST", "/webhooks", json={"id": webhook_id, "url": url, "event": event})

    async def set_webhook_signing_key(self, key: str) -> None:
        await self._request("PATCH", "/settings", json={"webhooks": {"signing_key": key}})

    async def list_devices(self) -> list[dict[str, Any]]:
        response = await self._request("GET", "/devices")
        data = response.json()
        return data if isinstance(data, list) else []

    async def list_webhooks(self) -> list[dict[str, Any]]:
        response = await self._request("GET", "/webhooks")
        data = response.json()
        return data if isinstance(data, list) else []

    async def server_ready(self) -> bool:
        """Unauthenticated liveness probe; never raises."""

        try:
            async with httpx.AsyncClient(transport=self._transport, timeout=self._timeout) as http:
                response = await http.get(f"{self._config.base_url}/health/ready")
        except httpx.HTTPError:
            return False
        return response.is_success
