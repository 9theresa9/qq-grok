"""按实际发送的 UTF-8 字节为 Grok Bot Webhook 请求签名。"""

import hmac
import json
import time

import httpx

from .backend import Payload
from .config import Settings


def signed_headers(settings: Settings, body: bytes) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    secret = settings.webhook_secret
    if settings.auth_mode == "bearer":
        headers["Authorization"] = f"Bearer {secret}"
    else:
        prefix = "sha256="
        if settings.auth_mode == "stripe":
            timestamp = int(time.time())
            body = str(timestamp).encode() + b"." + body
            prefix = f"t={timestamp},v1="
        digest = hmac.digest(secret.encode(), body, "sha256").hex()
        headers[settings.signature_header] = prefix + digest
    return headers


class WebhookBackend:
    """通过签名 HTTP POST 向 Grok Bot 投递请求。"""

    def __init__(self, settings: Settings):
        self.settings = settings

    async def forward(self, payload: Payload) -> None:
        settings = self.settings
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
        async with (
            httpx.AsyncClient(timeout=15, trust_env=False) as client,
            client.stream(
                "POST", settings.webhook_url, content=body, headers=signed_headers(settings, body)
            ) as response,
        ):
            response.raise_for_status()
