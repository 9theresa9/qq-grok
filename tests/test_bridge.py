import asyncio
import hashlib
import json
import re
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, create_autospec, patch

import httpx
from nonebot.adapters.qq import GroupMessageCreateEvent
from support import directory, group, private, settings

from qq_grok.backend import BackendAdapter, Payload
from qq_grok.bridge import Bridge
from qq_grok.groups import MAX_CONTEXT, MAX_PENDING


class BridgeTest(unittest.IsolatedAsyncioTestCase):
    # Existing cases exercise the legacy mode; new cases cover the default below.
    def setUp(self):
        self.path = directory(self)
        self.bridge = Bridge(settings(self.path, QQ_GROK_GROUP_REQUIRE_AT="false"))
        self.bot = SimpleNamespace(
            bot_info=SimpleNamespace(id="test-app"),
            post_c2c_messages=AsyncMock(),
            post_group_messages=AsyncMock(),
        )
        self.forward = self.enterContext(patch("qq_grok.webhook.WebhookBackend.forward"))
        self.count = 0

    async def send(self, event):
        await self.bridge.handle(self.bot, event)

    async def command(self, text):
        self.count += 1
        await self.send(private(text, str(self.count)))
        return self.bot.post_c2c_messages.await_args.kwargs["content"]

    async def apply(self, user="member", gid="room", at=False):
        self.count += 1
        at = at or self.bridge.settings.group_require_at
        await self.send(group("/申请", str(self.count), user, gid, at=at))
        call = self.bot.post_group_messages.await_args.kwargs
        self.assertEqual(call["group_openid"], gid)
        code = re.search(r"申请编号 ([0-9a-f]{8})，", call["content"])[1]
        self.assertIn(f"/授权 {code}", call["content"])
        return code

    async def approve(self, user="member", personal=False):
        code = await self.apply(user)
        self.assertIn("已授权", await self.command("/授权 " + code))
        if personal:
            self.assertIn("已关联", await self.command("/群本人 " + code))
        return code

    async def test_custom_backend_receives_payload_without_http(self):
        received = []

        class RecordingBackend:
            async def forward(self, payload: Payload) -> None:
                received.append(payload)

        bridge = Bridge(settings(self.path), backend=RecordingBackend())
        with patch("qq_grok.webhook.httpx.AsyncClient") as client:
            await bridge.handle(self.bot, private("你好", "custom"))

        client.assert_not_called()
        self.forward.assert_not_awaited()
        self.bot.post_c2c_messages.assert_not_awaited()
        (payload,) = received
        self.assertEqual(payload["text"], "你好")
        self.assertEqual(payload["msg_id"], "custom")
        self.assertEqual(payload["sender_role"], "owner")
        self.assertTrue(payload["actionable"])

    async def test_custom_backend_only_receives_authorized_requests(self):
        backend = create_autospec(BackendAdapter, instance=True)
        self.bridge = Bridge(settings(self.path), backend=backend)
        await self.send(private("private question", user="stranger"))
        await self.approve("friend")
        await self.send(group("/任务列表", "denied", "outsider", at=True))
        await self.send(group("模型问答", "question", "friend", at=True))
        self.assertIn("仅限本人", self.bot.post_group_messages.await_args.kwargs["content"])
        await self.send(group("/任务列表外", "prefix", "friend", at=True))
        backend.forward.assert_not_awaited()

        await self.send(group("/协作 查进度", "allowed", "friend", at=True))
        backend.forward.assert_awaited_once()
        payload = backend.forward.await_args.args[0]
        self.assertEqual(payload["text"], "/协作 查进度")
        self.assertEqual(payload["sender_role"], "authorized")
        self.assertEqual(payload["user_openid"], "friend")
        self.assertEqual(payload["group_openid"], "room")
        self.assertTrue(payload["actionable"])
        self.assertEqual(payload["group_context"][0]["sender_role"], "unauthorized")
        self.assertNotIn("private question", str(payload))
        self.forward.assert_not_awaited()

    async def test_custom_backend_failure_is_private_and_not_retried(self):
        cfg = settings(self.path)
        backend = create_autospec(BackendAdapter, instance=True)
        backend.forward.side_effect = RuntimeError(f"internal detail {cfg.webhook_secret}")
        self.bridge = Bridge(cfg, backend=backend)
        with self.assertLogs("qq_grok.bridge", level="WARNING") as logs:
            await self.send(private("ask"))
            await self.send(private("ask"))
        backend.forward.assert_awaited_once()
        self.forward.assert_not_awaited()
        self.bot.post_c2c_messages.assert_awaited_once()
        reply = self.bot.post_c2c_messages.await_args.kwargs["content"]
        self.assertIn("转发未确认", reply)
        for sensitive in ("internal detail", cfg.webhook_secret, cfg.app_secret):
            self.assertNotIn(sensitive, reply)
            self.assertNotIn(sensitive, str(logs.output))

    async def test_hung_backend_is_cancelled_and_not_retried(self):
        pending = asyncio.get_running_loop().create_future()

        async def hang(payload):
            await pending

        backend = create_autospec(BackendAdapter, instance=True)
        backend.forward.side_effect = hang
        self.bridge = Bridge(settings(self.path), backend=backend)
        timeout = asyncio.timeout
        # Expire only the backend deadline, leaving the QQ reply deadline intact.
        with (
            patch(
                "qq_grok.bridge.asyncio.timeout",
                side_effect=lambda delay: timeout(0 if delay == 20 else delay),
            ) as deadline,
            self.assertLogs("qq_grok.bridge", level="WARNING"),
        ):
            await asyncio.wait_for(self.send(private("ask")), 2)
            await self.send(private("ask"))
        deadline.assert_any_call(20)
        self.assertTrue(pending.cancelled())
        backend.forward.assert_awaited_once()
        self.bot.post_c2c_messages.assert_awaited_once()
        self.assertIn("转发未确认", self.bot.post_c2c_messages.await_args.kwargs["content"])

    async def test_private_allowlist_and_redelivery(self):
        await self.send(private("hello", user="stranger"))
        await self.send(private("/群权限", user="stranger"))
        self.bot.post_c2c_messages.assert_not_awaited()
        self.assertIn("/状态", await self.command("/帮助"))
        self.assertIn("已连接", await self.command("/状态"))
        await self.send(private("hello"))
        await self.send(private("hello"))
        self.forward.assert_awaited_once()
        payload = self.forward.await_args.args[0]
        self.assertEqual(
            payload,
            {
                "event_id": payload["event_id"],
                "timestamp": payload["timestamp"],
                "user_openid": "private-owner",
                "group_openid": None,
                "chat_type": "c2c",
                "msg_id": "m",
                "text": "hello",
                "bot_name": "Theresa",
                "message_kind": "c2c",
                "member_label": "主人",
                "group_context": [],
                "sender_role": "owner",
                "actionable": True,
                "permission_notes": payload["permission_notes"],
            },
        )
        route, seq = self.bridge.store.reserve(payload["event_id"], 1)
        self.assertEqual((route.target, route.msg_id, seq), ("private-owner", "m", 1))

    async def test_pair_only_in_c2c_and_never_forward_ticket(self):
        self.bridge = Bridge(settings(self.path, GROK_OWNER_OPENIDS="PAIR", QQ_GROK_GROUP_REQUIRE_AT="false"))
        ticket = self.bridge.store.issue_ticket()
        await self.send(group("/配对 " + ticket))
        await self.send(private("/配对 wrong"))
        await self.send(private("hello", "before"))
        self.bot.post_c2c_messages.assert_not_awaited()
        self.assertIn("配对成功", await self.command("/配对 " + ticket))
        await self.send(private("/配对 " + ticket, "replay", "stranger"))
        await self.send(private("/配对 " + ticket, "replay"))
        self.forward.assert_not_awaited()
        self.bot.post_c2c_messages.assert_awaited_once()
        await self.approve(personal=True)
        await self.send(group("/配对 " + ticket, "paired", at=True))
        await self.send(group("/绑定 " + ticket, "bind", at=True))
        self.forward.assert_not_awaited()
        await self.send(group("hello", "after"))
        self.assertNotIn(ticket, self.bridge.store.path.read_text())
        self.forward.assert_awaited_once()
        self.assertNotIn(ticket, str(self.forward.await_args))

    async def test_alternate_group_requires_full_revocation(self):
        a = await self.approve("a", personal=True)
        b = await self.approve("b")
        other = await self.apply("c", "other", at=True)
        self.assertIn("另一个群", await self.command("/授权 " + other))
        self.assertIn("先撤销", await self.command("/群本人 " + b))
        await self.command("/撤销 " + a)
        self.assertIn("已关联", await self.command("/群本人 " + b))
        self.assertIn("另一个群", await self.command("/授权 " + other))
        await self.command("/撤销 " + b)
        self.assertIn("已授权", await self.command("/授权 " + other))
        self.assertIn("已关联", await self.command("/群本人 " + other))
        await self.send(group("old", "old", "a"))
        await self.send(group("new", "new", "c", "other"))
        self.forward.assert_awaited_once()
        self.assertEqual(
            [m["text"] for m in self.forward.await_args.args[0]["group_context"]], ["new"]
        )

    async def test_context_all_roles_isolation_and_aliases(self):
        await self.send(group("pre-bind", "p", "a"))
        await self.send(group("foreign", "p", "a", "other"))
        code = await self.approve("a", personal=True)
        await self.approve("b")
        self.assertIn("限", await self.command(f"/群备注 {code} " + "a" * 17))
        self.assertIn("小鱼", await self.command(f"/群备注 {code} 小鱼"))
        self.assertIn("小鱼", await self.command("/群权限"))
        await self.send(group("/任务列表", "x", "outsider", at=True))
        await self.send(group("just chatting", "y", "b"))
        await self.send(group("模型问答", "z", "b", at=True))
        await self.send(group("/授权 " + code, "forbidden", "a"))
        await self.send(group("/群权限", "forbidden2", "a", at=True))
        await self.send(group("foreign", "g", "a", "other"))
        self.forward.assert_not_awaited()
        self.bridge = Bridge(settings(self.path, QQ_GROK_GROUP_REQUIRE_AT="false"))
        await self.send(group("现在呢", "ask", "a"))
        payload = self.forward.await_args.args[0]
        digest = hashlib.sha256(json.dumps(["test-app", "room", "a"]).encode()).hexdigest()
        self.assertEqual(payload["member_label"], f"成员-{digest[:8]}（小鱼）")
        self.assertEqual(payload["message_kind"], "full")
        self.assertEqual(payload["sender_role"], "owner")
        self.assertEqual(payload["group_openid"], "room")
        self.assertTrue(payload["actionable"])
        self.assertIn("collaboration", payload["permission_notes"])
        self.assertEqual(
            [(m["text"], m["sender_role"]) for m in payload["group_context"]],
            [
                ("pre-bind", "unauthorized"),
                ("/任务列表", "unauthorized"),
                ("just chatting", "authorized"),
                ("模型问答", "authorized"),
                ("现在呢", "owner"),
            ],
        )
        await self.send(group("/任务列表", "tasks", "b", at=True))
        payload = self.forward.await_args.args[0]
        self.assertEqual((payload["message_kind"], payload["sender_role"]), ("at", "authorized"))
        self.assertNotIn("小鱼", await self.command(f"/群备注 {code} 清除"))
        await self.command("/撤销 " + code)
        await self.send(group("again", "after", "a"))
        self.assertEqual(self.forward.await_count, 2)

    async def test_controls_only_from_private_owner(self):
        code = await self.apply()
        await self.send(private("/授权 " + code, user="outsider"))
        await self.send(group("/授权 " + code, "try", at=True))
        await self.send(group("/任务列表", "cmd", at=True))
        self.bot.post_c2c_messages.assert_not_awaited()
        self.bot.post_group_messages.assert_awaited_once()
        self.forward.assert_not_awaited()
        self.assertIn("已授权", await self.command("/授权 " + code.upper()))
        await self.send(group("/任务列表", "ok"))
        self.forward.assert_awaited_once()
        self.assertIn("已过期", await self.command("/授权 " + code))

    async def test_non_owner_cannot_change_existing_group_permissions(self):
        code = await self.approve()
        self.bot.post_c2c_messages.reset_mock()
        for command in ("/群权限", f"/群本人 {code}", f"/群备注 {code} other", f"/撤销 {code}"):
            await self.send(private(command, command.split()[0], "outsider"))
        self.bot.post_c2c_messages.assert_not_awaited()
        self.forward.assert_not_awaited()
        await self.send(group("/任务列表", "tasks", at=True))
        self.forward.assert_awaited_once()
        payload = self.forward.await_args.args[0]
        self.assertEqual(payload["sender_role"], "authorized")
        self.assertNotIn("other", payload["member_label"])

    async def test_duplicate_full_at_and_context_only(self):
        await asyncio.gather(self.send(group("/申请")), self.send(group("/申请", at=True)))
        self.bot.post_group_messages.assert_awaited_once()
        await self.approve(personal=True)
        for at in (False, True):
            await self.send(group("context", "c", "unlisted", at=at))
        await asyncio.gather(self.send(group("ask", "q", at=True)), self.send(group("ask", "q")))
        self.bridge = Bridge(settings(self.path, QQ_GROK_GROUP_REQUIRE_AT="false"))
        await self.send(group("ask", "q"))
        self.forward.assert_awaited_once()
        payload = self.forward.await_args.args[0]
        self.assertEqual([m["text"] for m in payload["group_context"]], ["context", "ask"])
        route, seq = self.bridge.store.reserve(payload["event_id"], 1)
        self.assertEqual((route.target, route.msg_id, seq), ("room", "q", 1))

    async def test_expiry_cap_and_reuse(self):
        with patch("qq_grok.store.time.time", return_value=1000) as clock:
            code = await self.apply()
            clock.return_value += 599
            self.assertEqual(await self.apply(), code)
            clock.return_value += 1
            self.assertIn("过期", await self.command("/授权 " + code))
            for i in range(MAX_PENDING):
                await self.apply(str(i))
            await self.send(group("/申请", "overflow", "overflow"))
            self.assertIn("已满", self.bot.post_group_messages.await_args.kwargs["content"])

    async def test_context_limits(self):
        await self.approve(personal=True)
        for i in range(MAX_CONTEXT + 1):
            await self.send(group("x" * 600, f"ctx{i}", "other"))
        await self.send(group("now", "current"))
        context = self.forward.await_args.args[0]["group_context"]
        self.assertEqual(len(context), MAX_CONTEXT)
        self.assertEqual(len(context[0]["text"]), 500)
        with patch("qq_grok.store.time.time", return_value=context[-1]["timestamp"] + 86400):
            await self.send(group("tomorrow", "later"))
        self.assertEqual(len(self.forward.await_args.args[0]["group_context"]), 1)

    async def test_disabled_wrong_app_and_bots(self):
        await self.send(group("/申请", bot=True))
        self.bot.bot_info.id = "different"
        await self.send(group("/申请"))
        self.bot.bot_info.id = "test-app"
        self.bridge = Bridge(settings(self.path, QQ_GROK_GROUPS="false"))
        await self.send(group("/申请", at=True))
        self.assertFalse(self.bridge.store.path.exists())
        self.assertIn("关闭", await self.command("/群权限"))
        self.bot.post_group_messages.assert_not_awaited()
        self.forward.assert_not_awaited()

    async def test_owner_change_and_other_mentions(self):
        await self.approve(personal=True)
        await self.send(group("<@!other> other conversation", "other"))
        self.bridge = Bridge(settings(self.path, GROK_OWNER_OPENIDS="new-owner", QQ_GROK_GROUP_REQUIRE_AT="false"))
        await self.send(group("question", "q"))
        await self.send(group("/任务列表", "tasks", at=True))
        self.forward.assert_not_awaited()

    async def test_webhook_failure_no_secret_or_duplicate(self):
        self.forward.side_effect = httpx.ConnectError("private error text")
        with self.assertLogs("qq_grok.bridge") as logs:
            await self.send(private("ask"))
            await self.send(private("ask"))
        self.forward.assert_awaited_once()
        self.bot.post_c2c_messages.assert_awaited_once()
        self.assertNotIn("private", str(logs.output))
        self.assertNotIn("private", self.bot.post_c2c_messages.await_args.kwargs["content"])

    @staticmethod
    def mentioned(text, mid, user="member", *, scope="single", is_you=True, also_other=False):
        data = group(text, mid, user).model_dump(
            include={"id", "content", "timestamp", "author", "group_id", "group_openid"}
        )
        mention = dict(scope=scope, is_you=is_you, username="bot")
        if scope == "single":
            mention.update(id="bot-id", member_openid="bot-id", bot=True)
        mentions = [mention]
        if also_other:
            mentions.append(
                {
                    "scope": "single",
                    "is_you": False,
                    "username": "other",
                    "id": "other",
                    "member_openid": "other",
                    "bot": False,
                }
            )
        return GroupMessageCreateEvent(**data, mentions=mentions)

    async def test_mentions_of_others_block_even_addressed_messages(self):
        self.bridge = Bridge(settings(self.path))
        await self.approve(personal=True)
        self.bot.post_group_messages.reset_mock()
        await self.send(group("<@!other> /申请", "apply", "outsider", at=True))
        await self.send(group("<@!other> question", "at", at=True))
        await self.send(self.mentioned("question", "mixed", also_other=True))
        self.forward.assert_not_awaited()
        self.bot.post_group_messages.assert_not_awaited()
        self.assertEqual(json.loads(self.bridge.store.path.read_text())["groups"]["pending"], {})

    async def test_require_at_buffers_plain_messages_and_forwards_mentions(self):
        self.assertTrue(settings(self.path).group_require_at)
        self.bridge = Bridge(settings(self.path))
        await self.send(group("/申请", "plain-apply"))
        await self.send(self.mentioned("/申请", "other-apply", is_you=False))
        await self.send(self.mentioned("/申请", "all-apply", scope="all"))
        self.bot.post_group_messages.assert_not_awaited()
        state = json.loads(self.bridge.store.path.read_text())
        self.assertEqual(state["groups"]["pending"], {})

        await self.approve(personal=True)
        await self.approve("friend")
        self.bot.post_group_messages.reset_mock()
        await self.send(group("owner context", "owner-context"))
        await self.send(group("/状态", "owner-command"))
        await self.send(group("/任务列表", "friend-command", "friend"))
        await self.send(group("outsider context", "outsider", "outsider"))
        await self.send(self.mentioned("talking to someone else", "other", is_you=False))
        await self.send(self.mentioned("everyone", "all", scope="all"))
        self.forward.assert_not_awaited()
        self.bot.post_group_messages.assert_not_awaited()

        await self.send(group("question", "question", at=True))
        self.forward.assert_awaited_once()
        payload = self.forward.await_args.args[0]
        self.assertEqual(payload["message_kind"], "at")
        self.assertEqual(payload["sender_role"], "owner")
        self.assertEqual(
            [m["text"] for m in payload["group_context"]],
            [
                "/申请",
                "/申请",
                "owner context",
                "/状态",
                "/任务列表",
                "outsider context",
                "talking to someone else",
                "everyone",
                "question",
            ],
        )
        await self.send(self.mentioned("full-mode mention", "full-mention"))
        self.assertEqual(self.forward.await_count, 2)
        self.assertEqual(self.forward.await_args.args[0]["message_kind"], "full")
        await self.send(group("/状态", "status", at=True))
        self.bot.post_group_messages.assert_awaited_once()

    async def test_require_at_false_allows_only_linked_owner_plain_messages(self):
        await self.approve(personal=True)
        await self.approve("friend")
        self.bridge = Bridge(settings(self.path, QQ_GROK_GROUP_REQUIRE_AT="false"))
        self.assertFalse(self.bridge.settings.group_require_at)
        await self.send(group("context", "context", "outsider"))
        await self.send(group("friend chat", "friend", "friend"))
        self.forward.assert_not_awaited()
        await self.send(group("owner question", "owner"))
        self.forward.assert_awaited_once()
        payload = self.forward.await_args.args[0]
        self.assertEqual(payload["sender_role"], "owner")
        self.assertEqual(
            [m["text"] for m in payload["group_context"]],
            ["context", "friend chat", "owner question"],
        )
