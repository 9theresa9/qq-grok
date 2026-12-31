"""Local HTTP API for QQ passive replies and proactive text messages."""

from __future__ import annotations

import asyncio
import hmac
from collections.abc import Callable
from typing import TYPE_CHECKING, Self

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from .backend import ChatType
from .store import Route, Store, TargetUnavailable

if TYPE_CHECKING:
    from nonebot.adapters.qq import Bot

MAX_BODY = 128 * 1024
CHUNK_BYTES = 1500
PROACTIVE_CONFLICT = "Proactive messages cannot be combined with event_id or msg_id"


class Reply(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    event_id: str | None = Field(None, min_length=1, max_length=256, pattern=r"^\S+$")
    chat_type: ChatType | None = None
    target: str | None = Field(None, max_length=256, pattern=r"^[a-zA-Z0-9_-]+$")
    msg_id: str | None = Field(None, min_length=1, max_length=512, pattern=r"^\S+$")
    proactive: bool = False
    text: str = Field(min_length=1, max_length=16000)

    @model_validator(mode="after")
    def check_route(self) -> Self:
        if self.proactive:
            if self.event_id is not None or self.msg_id is not None:
                raise ValueError(PROACTIVE_CONFLICT)
            if not self.text.strip() or not self.chat_type:
                raise ValueError("Expected text and chat_type for a proactive message")
            return self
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


class QQDisconnected(Exception):
    pass


def error(status: int, code: str, sent: int = 0) -> JSONResponse:
    return JSONResponse({"ok": False, "error": code, "sent": sent}, status_code=status)


class SendFailed(Exception):
    def __init__(
        self,
        sent: int,
        code: str = "qq_send_failed",
        status: int = 502,
        qq_code: int | None = None,
    ):
        self.sent = sent
        self.code = code
        self.status = status
        self.qq_code = qq_code
        super().__init__(code)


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

    async def send_proactive(
        self,
        get_bot: Callable[[], Bot | None],
        chat_type: ChatType,
        target: str | None,
        text: str,
    ) -> dict:
        parts = chunks(text)
        async with self._lock:
            destination = target or await asyncio.to_thread(self.store.default_target, chat_type)
            current = get_bot()
            if current is None:
                raise QQDisconnected()
            for index, part in enumerate(parts):
                try:
                    async with asyncio.timeout(15):
                        if chat_type == "group":
                            await current.post_group_messages(
                                group_openid=destination, msg_type=0, content=part
                            )
                        else:
                            await current.post_c2c_messages(
                                openid=destination, msg_type=0, content=part
                            )
                except Exception as exc:
                    # Never expose QQ exception text, which may contain requests or credentials.
                    from nonebot.adapters.qq.exception import ActionFailed, RateLimitException

                    code, status = "qq_send_failed", 502
                    qq_code = None
                    if isinstance(exc, ActionFailed):
                        body = exc.body if isinstance(exc.body, dict) else {}
                        value = body.get("code", body.get("err_code"))
                        if type(value) is int:
                            qq_code = value
                    if isinstance(exc, RateLimitException) or (
                        isinstance(exc, ActionFailed) and exc.status_code == 429
                    ):
                        code, status = "qq_rate_limited", 429
                    elif isinstance(exc, TimeoutError):
                        code, status = "qq_send_timeout", 504
                    raise SendFailed(index, code, status, qq_code) from None
        return {
            "ok": True,
            "proactive": True,
            "sent": len(parts),
            "chat_type": chat_type,
            "target": destination,
        }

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
        except ValidationError as exc:
            if any(PROACTIVE_CONFLICT in item["msg"] for item in exc.errors()):
                return JSONResponse(
                    {
                        "ok": False,
                        "error": "proactive_conflict",
                        "message": PROACTIVE_CONFLICT,
                        "sent": 0,
                    },
                    status_code=422,
                )
            return error(422, "invalid_reply")
        if message.proactive:
            assert message.chat_type
            try:
                return await sender.send_proactive(
                    get_bot, message.chat_type, message.target, message.text
                )
            except TargetUnavailable as exc:
                return JSONResponse(
                    {"ok": False, "error": exc.code, "message": exc.message, "sent": 0},
                    status_code=exc.status,
                )
            except QQDisconnected:
                return error(503, "qq_disconnected")
            except (OSError, ValueError):
                return error(500, "storage_failure")
            except SendFailed as exc:
                result = {"ok": False, "error": exc.code, "sent": exc.sent, "proactive": True}
                if exc.qq_code is not None:
                    result["qq_code"] = exc.qq_code
                return JSONResponse(result, status_code=exc.status)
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
