"""Local HTTP API and QQ passive text replies."""

from __future__ import annotations

import asyncio
import hmac
from collections.abc import Callable
from typing import TYPE_CHECKING, Self

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from .backend import ChatType
from .store import Route, Store

if TYPE_CHECKING:
    from nonebot.adapters.qq import Bot

MAX_BODY = 128 * 1024
CHUNK_BYTES = 1500


class Reply(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    event_id: str | None = Field(None, min_length=1, max_length=256, pattern=r"^\S+$")
    chat_type: ChatType | None = None
    target: str | None = Field(None, max_length=256, pattern=r"^[a-zA-Z0-9_-]+$")
    msg_id: str | None = Field(None, min_length=1, max_length=512, pattern=r"^\S+$")
    text: str = Field(min_length=1, max_length=16000)

    @model_validator(mode="after")
    def check_route(self) -> Self:
        explicit = (self.chat_type, self.target, self.msg_id)
        if not self.text.strip() or (any(explicit) if self.event_id else not all(explicit)):
            raise ValueError("Expected text and exactly one complete route")
        return self

    @property
    def destination(self) -> str | Route:
        if self.event_id:
            return self.event_id
        assert self.chat_type and self.target and self.msg_id
        return Route(self.chat_type, self.target, self.msg_id)


def chunks(text: str, limit: int = CHUNK_BYTES) -> list[str]:
    """Split on Unicode code point boundaries without dropping whitespace."""
    if limit < 4:
        raise ValueError("Need enough room for one UTF-8 character")
    parts = []
    start = size = 0
    for index, char in enumerate(text):
        width = len(char.encode())
        if size + width > limit:
            parts.append(text[start:index])
            start = index
            size = 0
        size += width
    if start < len(text):
        parts.append(text[start:])
    return parts


async def send_text(bot: Bot, route: Route, seq: int, text: str) -> None:
    if route.chat_type == "group":
        await bot.post_group_messages(
            group_openid=route.target,
            msg_id=route.msg_id,
            msg_seq=seq,
            msg_type=0,
            content=text,
        )
    else:
        await bot.post_c2c_messages(
            openid=route.target,
            msg_id=route.msg_id,
            msg_seq=seq,
            msg_type=0,
            content=text,
        )


def error(status: int, code: str, sent: int = 0) -> JSONResponse:
    return JSONResponse({"ok": False, "error": code, "sent": sent}, status_code=status)


class SendFailed(Exception):
    def __init__(self, sent: int):
        self.sent = sent
        super().__init__("QQ send failed")


class Sender:
    """Serialize built-in replies and callbacks through one sequence allocator."""

    def __init__(self, store: Store):
        self.store = store
        self._lock = asyncio.Lock()

    async def send(self, bot: Bot, destination: str | Route, text: str) -> dict:
        parts = chunks(text)
        async with self._lock:
            route, first = await asyncio.to_thread(self.store.reserve, destination, len(parts))
            for index, part in enumerate(parts):
                try:
                    async with asyncio.timeout(15):
                        await send_text(bot, route, first + index, part)
                except Exception:
                    # QQ exceptions may include the request, IDs and credentials.
                    raise SendFailed(index) from None
        return {"ok": True, "sent": len(parts), "msg_seq": first + len(parts) - 1}


def install_routes(
    app: FastAPI,
    store: Store,
    get_bot: Callable[[], Bot | None],
    token: str,
    *,
    sender: Sender | None = None,
) -> None:
    sender = sender or Sender(store)

    @app.get("/health")
    async def health():
        return {"ok": True, "connected": get_bot() is not None}

    @app.post("/reply")
    async def reply(request: Request):
        # This is a local machine API. Do not accept browser-originated writes.
        if "origin" in request.headers:
            return error(403, "browser_request")
        if token and not hmac.compare_digest(
            request.headers.get("authorization", "").encode(), f"Bearer {token}".encode()
        ):
            return error(401, "unauthorized")
        if (
            request.headers.get("content-type", "").split(";")[0].strip().lower()
            != "application/json"
        ):
            return error(415, "expected_json")
        body = bytearray()
        async for block in request.stream():
            if len(body) + len(block) > MAX_BODY:
                return error(413, "too_large")
            body.extend(block)
        try:
            message = Reply.model_validate_json(body)
        except ValidationError:
            return error(422, "invalid_reply")
        bot = get_bot()
        if bot is None:
            return error(503, "qq_disconnected")
        try:
            return await sender.send(bot, message.destination, message.text)
        except KeyError:
            return error(404, "unknown_event")
        except (OSError, ValueError):
            return error(500, "storage_failure")
        except SendFailed as exc:
            return error(502, "qq_send_failed", exc.sent)
