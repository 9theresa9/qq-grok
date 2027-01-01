"""解析 QQ 事件并检查权限，决定本地回复或将请求交给后端。"""

import asyncio
import logging
import time
from dataclasses import dataclass

from nonebot.adapters.qq import (
    Bot,
    C2CMessageCreateEvent,
    GroupAtMessageCreateEvent,
    GroupMessageCreateEvent,
)

from .backend import BackendAdapter, MessageKind, Payload
from .config import Settings
from .groups import MANAGEMENT, PERMISSIONS
from .reply import Sender
from .store import Route, Store
from .webhook import WebhookBackend

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Incoming:
    route: Route
    user: str
    text: str
    kind: MessageKind
    addressed: bool = False
    mentions_others: bool = False


def incoming(event: C2CMessageCreateEvent | GroupMessageCreateEvent) -> Incoming | None:
    user = event.get_user_id()
    if not event.id or not user:
        return None
    text = event.get_plaintext().strip()
    if isinstance(event, C2CMessageCreateEvent):
        return Incoming(Route("c2c", user, event.id), user, text, "c2c")
    if not event.group_openid or event.author.bot:
        return None
    at = isinstance(event, GroupAtMessageCreateEvent)
    addressed = (
        at or event.is_tome() or any(m.scope == "single" and m.is_you for m in event.mentions or [])
    )
    # An @bot event can also address someone else. QQ may encode either
    # mention in metadata or leave it in the message segments.
    mentions_others = any(
        m.scope != "single" or not m.is_you for m in event.mentions or []
    ) or any(
        "mention_" in segment.type and not segment.data.get("is_bot")
        for segment in event.get_message()
    )
    return Incoming(
        Route("group", event.group_openid, event.id),
        user,
        text,
        "at" if at else "full",
        addressed,
        mentions_others,
    )


class Bridge:
    def __init__(self, settings: Settings, backend: BackendAdapter | None = None):
        self.settings = settings
        self.backend: BackendAdapter = WebhookBackend(settings) if backend is None else backend
        self.store = Store(settings.data_dir, settings.app_id, settings.owners)
        self.store.migrate_group_openids()
        self.sender = Sender(self.store)
        self._inbound = asyncio.Lock()

    def decide(self, message: Incoming) -> tuple[str, str | Payload] | None:
        route, user, text = message.route, message.user, message.text
        cfg = self.settings
        if route.chat_type == "group":
            if not cfg.groups:
                return None
            result = self.store.group_message(
                route,
                user,
                text,
                addressed=message.addressed,
                mentions_others=message.mentions_others,
                # Full-message mode delivers explicit mentions inside GROUP_MESSAGE_CREATE.
                context_only=cfg.group_require_at and not message.addressed,
            )
            if result is None:
                return None
            event_id, decision = result
            if decision.reply:
                return event_id, decision.reply
            role, label, context = decision.role, decision.label, decision.context
            notes = PERMISSIONS
        else:
            if not text:
                return None
            if text.startswith(("/配对", "/绑定")):
                parts = text.split()
                if (
                    cfg.owners is not None
                    or len(parts) != 2
                    or parts[0] != "/配对"
                    or not self.store.consume_ticket(user, parts[1])
                ):
                    return None
                event_id = self.store.record(route, user)
                return (event_id, "配对成功。发送 /帮助 查看说明。") if event_id else None
            if not self.store.is_owner(user, cfg.owners):
                return None
            if cfg.groups and text.startswith(MANAGEMENT):
                return self.store.manage_group(route, text)
            event_id = self.store.record(route, user)
            if not event_id:
                return None
            if text.startswith(MANAGEMENT) or text == "/申请":
                return event_id, "请在群内 @机器人 发送 /申请。" if cfg.groups else "群功能已关闭。"
            if text == "/帮助":
                return event_id, "直接发送文字提问。/状态 查看连接状态。" + (
                    "/群权限 管理群成员。" if cfg.groups else ""
                )
            if text == "/状态":
                return event_id, "QQ 已连接，主人已验证，群功能" + (
                    "已开启。" if cfg.groups else "已关闭。"
                )
            role, label, context = "owner", "主人", []
            notes = "Private owner request. Keep private conversation separate from group replies."
        return event_id, Payload(
            event_id=event_id,
            chat_type=route.chat_type,
            user_openid=user,
            group_openid=route.target if route.chat_type == "group" else None,
            msg_id=route.msg_id,
            text=text,
            timestamp=int(time.time()),
            bot_name=cfg.bot_name,
            sender_role=role,
            member_label=label,
            message_kind=message.kind,
            group_context=context,
            actionable=True,
            permission_notes=notes,
        )

    async def handle(
        self, bot: Bot, event: C2CMessageCreateEvent | GroupMessageCreateEvent
    ) -> None:
        if bot.bot_info.id != self.settings.app_id:
            return
        if isinstance(event, GroupMessageCreateEvent) and not self.settings.groups:
            return
        message = incoming(event)
        if not message:
            return
        # Preserve arrival order through deduplication and authorization, never
        # hold the lock over network I/O (the routine may call /reply immediately).
        async with self._inbound:
            result = await asyncio.to_thread(self.decide, message)
        if not result:
            return
        event_id, action = result
        if isinstance(action, str):
            await self.sender.send(bot, event_id, action)
            return
        try:
            async with asyncio.timeout(20):
                await self.backend.forward(action)
        except Exception:
            logger.warning("Backend delivery failed")
            await self.sender.send(bot, event_id, "转发未确认，请稍后检查处理结果。")
