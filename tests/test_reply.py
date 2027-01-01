import asyncio
import contextlib
import io
import json
import os
import re
import socket
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, call, patch

import httpx
import uvicorn
from fastapi import FastAPI
from support import directory, group, private, settings

from qq_grok import reply_qq
from qq_grok.bridge import Bridge
from qq_grok.reply import MAX_BODY, chunks, install_routes
from qq_grok.store import Route, Store, TargetUnavailable


class ChunkTests(unittest.TestCase):
    def test_unicode_bytes_preserved(self):
        text = "  hello\n😀天气 " * 200
        for limit in (4, 15, 1500):
            parts = chunks(text, limit)
            self.assertEqual("".join(parts), text)
            self.assertTrue(all(0 < len(p.encode()) <= limit for p in parts))
        self.assertEqual(chunks("字" * 501), ["字" * 500, "字"])
        with self.assertRaises(ValueError):
            chunks("x", 3)


class Replies(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.path = directory(self)
        self.store = Store(self.path, "test")
        self.bot = AsyncMock()
        self.app = FastAPI()
        install_routes(self.app, self.store, lambda: self.bot, "local-test")
        self.client = await self.enterAsyncContext(
            httpx.AsyncClient(
                base_url="http://127.0.0.1",
                transport=httpx.ASGITransport(app=self.app),
                headers={"Authorization": "Bearer local-test"},
            )
        )

    async def post(self, **kwargs):
        return await self.client.post("/reply", json=kwargs)

    async def test_group_lookup_chunks_and_explicit_sequence(self):
        key = self.store.record(Route("group", "room", "m"), "member")
        response = await self.post(event_id=key, text="群" * 501)
        self.assertEqual(response.json(), {"ok": True, "sent": 2, "msg_seq": 2})
        response = await self.post(chat_type="group", target="room", msg_id="m", text="more")
        self.assertEqual(response.json()["msg_seq"], 3)
        calls = self.bot.post_group_messages.await_args_list
        self.assertEqual(
            [c.kwargs for c in calls],
            [
                {
                    "group_openid": "room",
                    "msg_id": "m",
                    "msg_type": 0,
                    "msg_seq": i,
                    "content": part,
                }
                for i, part in enumerate(["群" * 500, "群", "more"], 1)
            ],
        )
        self.bot.post_c2c_messages.assert_not_called()

    async def test_partial_failure_reserves_sequences(self):
        key = self.store.record(Route("c2c", "person", "orig"), "person")
        self.bot.post_c2c_messages.side_effect = [None, RuntimeError("private"), None]
        response = await self.post(event_id=key, text="x" * 3001)
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json(), {"ok": False, "error": "qq_send_failed", "sent": 1})
        self.assertTrue((await self.post(event_id=key, text="try")).is_success)
        self.bot.post_c2c_messages.assert_awaited_with(
            openid="person",
            msg_type=0,
            content="try",
            msg_id="orig",
            msg_seq=4,
        )

    async def test_invalid_requests(self):
        for payload in (
            {},
            {"chat_type": "group", "target": "user"},
            {"event_id": "unknown", "msg_id": "m"},
            {"event_id": "x", "extra": 1},
            {"event_id": "x", "text": " "},
            {"chat_type": "c2c", "target": "../user", "msg_id": "m"},
        ):
            response = await self.post(**{"text": "ask", **payload})
            self.assertEqual(response.status_code, 422)
        self.assertEqual((await self.post(event_id="missing", text="x")).status_code, 404)
        self.assertEqual((await self.client.post("/reply", content="x")).status_code, 415)
        response = await self.client.post(
            "/reply", headers={"Authorization": "Bearer invalid"}, json={}
        )
        self.assertEqual(response.status_code, 401)
        response = await self.client.post("/reply", headers={"Origin": "null"}, json={})
        self.assertEqual(response.status_code, 403)
        response = await self.client.post(
            "/reply", content=b"x" * (MAX_BODY + 1), headers={"Content-Type": "application/json"}
        )
        self.assertEqual(response.status_code, 413)
        self.bot = None
        self.assertEqual(
            (await self.client.get("/health")).json(), {"ok": True, "connected": False}
        )
        self.assertEqual((await self.post(event_id="missing", text="x")).status_code, 503)

    async def test_cli_real_loopback(self):
        sock = socket.socket()
        self.addCleanup(sock.close)
        sock.bind(("127.0.0.1", 0))
        config = uvicorn.Config(
            self.app, log_config=None, access_log=False, ws="none", lifespan="off"
        )
        server = uvicorn.Server(config)
        task = asyncio.create_task(server.serve(sockets=[sock]))

        async def shutdown():
            server.should_exit = True
            await task

        self.addAsyncCleanup(shutdown)
        async with asyncio.timeout(5):
            while not server.started:
                await asyncio.sleep(0.01)

        envfile = self.path / "reply.conf"
        envfile.write_text(
            f"QQ_GROK_REPLY_PORT={sock.getsockname()[1]}\nQQ_GROK_REPLY_TOKEN=local-test\n"
        )

        async def run(*args, stdin=""):
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-B",
                "reply_qq.py",
                *args,
                cwd=Path(__file__).resolve().parents[1],
                env={"QQ_GROK_ENV": str(envfile), "PATH": os.environ["PATH"]},
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
            )
            output, _ = await process.communicate(stdin.encode())
            return process.returncode, json.loads(output)

        key = self.store.record(Route("c2c", "person", "origin"), "person")
        code, payload = await run("--event-id", key, "--text-stdin", stdin="多行\n回复")
        self.assertEqual((code, payload["ok"]), (0, True))
        self.assertEqual(self.bot.post_c2c_messages.await_args.kwargs["content"], "多行\n回复")
        code, payload = await run(
            "--chat-type",
            "c2c",
            "--target",
            "person",
            "--msg-id",
            "origin",
            "--text-stdin",
            stdin="again",
        )
        self.assertEqual((code, payload["msg_seq"]), (0, 2))
        code, payload = await run(
            "--chat-type", "group", "--target", "room", "--msg-id", "m", "--text", "hello"
        )
        self.assertEqual((code, payload["ok"]), (0, True))
        self.assertEqual(self.bot.post_group_messages.await_args.kwargs["group_openid"], "room")
        code, payload = await run("--event-id", "missing", "--text", "x")
        self.assertEqual((code, payload["error"]), (1, "unknown_event"))
        code, payload = await run("--text", "x")
        self.assertEqual((code, payload["ok"]), (2, False))


class ProactiveReplies(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = Replies.asyncSetUp
    post = Replies.post

    def pair_owner(self, owner="owner"):
        ticket = self.store.issue_ticket()
        self.assertTrue(self.store.consume_ticket(owner, ticket))

    def bind_group(self, gid="room"):
        application = self.store.group_message(
            Route("group", gid, "apply"), "member", "/申请", addressed=True, mentions_others=False
        )
        self.assertIsNotNone(application)
        code = re.search(r"申请编号 ([0-9a-f]{8})，", application[1].reply)[1]
        result = self.store.manage_group(Route("c2c", "owner", "approve"), "/授权 " + code)
        self.assertIn("已授权", result[1])
        return code

    async def cli(self, *args, stdin=""):
        loop = asyncio.get_running_loop()

        def forward(request):
            future = asyncio.run_coroutine_threadsafe(
                self.client.post(
                    request.url.path,
                    content=request.content,
                    headers=dict(request.headers),
                ),
                loop,
            )
            response = future.result(10)
            return httpx.Response(response.status_code, content=response.content)

        client = httpx.Client
        output = io.StringIO()
        with (
            patch("qq_grok.reply_qq.environment", side_effect=lambda: {}),
            patch(
                "qq_grok.reply_qq.httpx.Client",
                side_effect=lambda **kw: client(transport=httpx.MockTransport(forward), **kw),
            ),
            patch("sys.stdin", io.StringIO(stdin)),
            contextlib.redirect_stdout(output),
        ):
            code = await asyncio.to_thread(reply_qq.main, [*args, "--token", "local-test"])
        return code, json.loads(output.getvalue())

    async def test_c2c_explicit_and_default_owner(self):
        code, result = await self.cli(
            "--proactive", "--chat-type", "c2c", "--target", "explicit", "--text", "hello"
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            result,
            {"ok": True, "proactive": True, "sent": 1, "chat_type": "c2c", "target": "explicit"},
        )
        self.bot.post_c2c_messages.assert_awaited_once_with(
            openid="explicit", msg_type=0, content="hello"
        )
        self.pair_owner()
        before = self.store.path.read_bytes()
        code, result = await self.cli(
            "--proactive", "--chat-type", "c2c", "--text-stdin", stdin="多行\n消息"
        )
        self.assertEqual(
            (code, result),
            (
                0,
                {"ok": True, "proactive": True, "sent": 1, "chat_type": "c2c", "target": "owner"},
            ),
        )
        self.bot.post_c2c_messages.assert_awaited_with(
            openid="owner", msg_type=0, content="多行\n消息"
        )
        for message in self.bot.post_c2c_messages.await_args_list:
            self.assertNotIn("msg_id", message.kwargs)
            self.assertNotIn("msg_seq", message.kwargs)
        self.bot.post_group_messages.assert_not_called()
        self.assertEqual(self.store.path.read_bytes(), before)

    async def test_group_default_binding_survives_event_expiry(self):
        self.bind_group()
        self.store.group_message(
            Route("group", "other-room", "other"), "other", "/申请", addressed=True, mentions_others=False
        )
        with self.store._state(write=True) as state:
            state["events"].clear()
        self.assertEqual(Store(self.path, "test").default_target("group"), "room")
        code, result = await self.cli(
            "--proactive", "--chat-type", "group", "--text-stdin", stdin="群" * 501
        )
        self.assertEqual(
            (code, result),
            (0, {"ok": True, "proactive": True, "sent": 2, "chat_type": "group", "target": "room"}),
        )
        self.assertEqual(
            [call.kwargs for call in self.bot.post_group_messages.await_args_list],
            [
                {"group_openid": "room", "msg_type": 0, "content": "群" * 500},
                {"group_openid": "room", "msg_type": 0, "content": "群"},
            ],
        )
        code, result = await self.cli(
            "--proactive", "--chat-type", "group", "--target", "another", "--text", "explicit"
        )
        self.assertEqual((code, result["target"]), (0, "another"))
        self.bot.post_group_messages.assert_awaited_with(
            group_openid="another", msg_type=0, content="explicit"
        )

    async def test_conflicting_arguments_are_rejected(self):
        self.pair_owner()
        for flag, field in (("--event-id", "event_id"), ("--msg-id", "msg_id")):
            code, result = await self.cli(
                "--proactive", "--chat-type", "c2c", flag, "previous", "--text", "hello"
            )
            self.assertEqual(code, 2)
            self.assertFalse(result["ok"])
            self.assertEqual(result["error"], "proactive_conflict")
            self.assertIn("--proactive", result["message"])
            response = await self.post(
                proactive=True, chat_type="c2c", text="hello", **{field: "previous"}
            )
            self.assertEqual(response.status_code, 422)
            self.assertEqual(response.json()["error"], "proactive_conflict")
            self.assertEqual(response.json()["sent"], 0)
        code, result = await self.cli("--proactive", "--text", "hello")
        self.assertEqual((code, result["error"]), (2, "missing_chat_type"))
        response = await self.post(proactive=True, target="owner", text="hello")
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json(), {"ok": False, "error": "invalid_reply", "sent": 0})
        response = await self.post(
            proactive=True, chat_type="c2c", text="hello", msg_seq=1
        )
        self.assertEqual(response.status_code, 422)
        self.bot.post_c2c_messages.assert_not_called()
        self.bot.post_group_messages.assert_not_called()

    async def test_proactive_requires_token_and_rejects_origin(self):
        request = {"proactive": True, "chat_type": "group", "target": "room", "text": "hello"}
        del self.client.headers["Authorization"]
        for headers, status, error in (
            ({}, 401, "unauthorized"),
            ({"Authorization": "Bearer wrong"}, 401, "unauthorized"),
            ({"Authorization": "Bearer local-test", "Origin": "null"}, 403, "browser_request"),
        ):
            with self.subTest(error=error):
                response = await self.client.post("/reply", headers=headers, json=request)
                self.assertEqual(response.status_code, status)
                self.assertEqual(response.json(), {"ok": False, "error": error, "sent": 0})
        self.assert_no_sends()

    async def test_disabled_groups_ignore_inbound_but_keep_proactive_binding(self):
        self.pair_owner()
        code = self.bind_group()
        cfg = settings(
            self.path, QQ_APP_ID="test", GROK_OWNER_OPENIDS="PAIR", QQ_GROK_GROUPS="false"
        )
        backend = AsyncMock()
        bridge = Bridge(cfg, backend=backend)
        self.bot.bot_info = SimpleNamespace(id=cfg.app_id)
        before = self.store.path.read_bytes()
        await bridge.handle(self.bot, group("/任务列表", "ignored", at=True))
        self.assertEqual(self.store.path.read_bytes(), before)
        backend.forward.assert_not_awaited()
        self.assert_no_sends()
        await bridge.handle(self.bot, private("/撤销 " + code, "revoke", "owner"))
        self.assertIn("关闭", self.bot.post_c2c_messages.await_args.kwargs["content"])
        result = await bridge.sender.send_proactive(lambda: self.bot, "group", None, "notice")
        self.assertEqual(result["sent"], 1)
        self.bot.post_group_messages.assert_awaited_once_with(
            group_openid="room", msg_type=0, content="notice"
        )

    async def test_unbound_and_revoked_targets(self):
        for chat_type, expected in (("c2c", "owner_not_bound"), ("group", "group_not_bound")):
            code, result = await self.cli(
                "--proactive", "--chat-type", chat_type, "--text", "hello"
            )
            self.assertEqual((code, result["ok"], result["error"]), (1, False, expected))
            self.assertEqual((result["status"], result["sent"]), (404, 0))
        approval = self.bind_group()
        self.store.manage_group(Route("c2c", "owner", "revoke"), "/撤销 " + approval)
        response = await self.post(proactive=True, chat_type="group", text="hello")
        self.assertEqual((response.status_code, response.json()["error"]), (404, "group_not_bound"))
        self.assertEqual(response.json()["sent"], 0)
        self.assertEqual(json.loads(self.store.path.read_text())["groups"]["openids"], {})
        self.assert_no_sends()

    def assert_no_sends(self):
        self.bot.post_c2c_messages.assert_not_called()
        self.bot.post_group_messages.assert_not_called()

    async def test_configured_owners_and_scope(self):
        self.pair_owner()
        self.bind_group()
        single = Store(self.path, "test", frozenset({"configured"}))
        self.assertEqual(single.default_target("c2c"), "configured")
        multiple = Store(self.path, "test", frozenset({"one", "two"}))
        for store, chat_type, expected in (
            (single, "group", "group_not_bound"),
            (multiple, "c2c", "ambiguous_owner"),
        ):
            with self.assertRaises(TargetUnavailable) as caught:
                store.default_target(chat_type)
            self.assertEqual(caught.exception.code, expected)

    async def test_multiple_owners_require_explicit_cli_target(self):
        with patch.object(self.store, "owners", frozenset({"one", "two"})):
            args = ("--proactive", "--chat-type", "c2c", "--text", "hello")
            code, result = await self.cli(*args)
            self.assertEqual((code, result["status"], result["error"]), (1, 409, "ambiguous_owner"))
            self.assertEqual(result["sent"], 0)
            self.assert_no_sends()
            code, result = await self.cli(*args, "--target", "two")
            self.assertEqual((code, result["sent"]), (0, 1))
            self.bot.post_c2c_messages.assert_awaited_once_with(
                openid="two", msg_type=0, content="hello"
            )

    async def test_legacy_group_migration(self):
        self.bind_group()
        # Simulate an on-disk legacy state.
        state = json.loads(self.store.path.read_text())
        state["groups"].pop("openids", None)
        self.store.path.write_text(json.dumps(state))
        self.assertEqual(self.store.default_target("group"), "room")
        self.store.migrate_group_openids()
        with self.store._state(write=True) as state:
            state["events"].clear()
        self.assertEqual(Store(self.path, "test").default_target("group"), "room")

        with self.store._state(write=True) as state:
            state["groups"]["openids"].clear()
        response = await self.post(proactive=True, chat_type="group", text="hello")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"], "group_openid_unavailable")
        self.assertEqual(response.json()["sent"], 0)
        self.assert_no_sends()
        self.store.group_message(
            Route("group", "room", "context"),
            "member",
            "context",
            addressed=False,
            mentions_others=False,
            context_only=True,
        )
        self.assertEqual(self.store.default_target("group"), "room")

    async def test_qq_rejection_and_rate_limit(self):
        from nonebot.adapters.qq.exception import ActionFailed, RateLimitException

        self.pair_owner()

        def failure(cls, status, code):
            return cls(
                SimpleNamespace(
                    status_code=status,
                    content=json.dumps({"code": code, "message": "private details"}).encode(),
                )
            )

        self.bot.post_c2c_messages.side_effect = [
            None,
            failure(RateLimitException, 429, 40034100),
            failure(ActionFailed, 400, 40034105),
            TimeoutError(),
        ]
        code, result = await self.cli(
            "--proactive", "--chat-type", "c2c", "--text", "x" * 3001
        )
        self.assertEqual(code, 1)
        self.assertEqual(
            result,
            {
                "ok": False,
                "error": "qq_rate_limited",
                "sent": 1,
                "proactive": True,
                "qq_code": 40034100,
                "status": 429,
            },
        )
        self.assertEqual(self.bot.post_c2c_messages.await_count, 2)
        response = await self.post(proactive=True, chat_type="c2c", text="hello")
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()["error"], "qq_send_failed")
        self.assertEqual(response.json()["qq_code"], 40034105)
        self.assertEqual(response.json()["sent"], 0)
        self.assertNotIn("private details", response.text)
        response = await self.post(proactive=True, chat_type="c2c", text="hello")
        self.assertEqual((response.status_code, response.json()["error"]), (504, "qq_send_timeout"))
        self.assertEqual(response.json()["sent"], 0)
        self.bot = None
        response = await self.post(proactive=True, chat_type="c2c", text="hello")
        self.assertEqual((response.status_code, response.json()["error"]), (503, "qq_disconnected"))
        self.assertEqual(response.json()["sent"], 0)

    async def test_group_timeout_stops_chunks_and_releases_sender(self):
        pending = asyncio.get_running_loop().create_future()

        async def send(**kwargs):
            if kwargs["content"].startswith("b"):
                await pending

        post = self.bot.post_group_messages
        post.side_effect = send
        request = {"proactive": True, "chat_type": "group", "target": "room"}
        with patch(
            "qq_grok.reply.asyncio.timeout", side_effect=[asyncio.timeout(15), asyncio.timeout(0)]
        ) as deadline:
            response = await asyncio.wait_for(self.post(**request, text="a" * 1500 + "b" * 1501), 2)
        self.assertTrue(pending.cancelled())
        self.assertEqual(deadline.call_args_list, [call(15), call(15)])
        self.assertEqual(response.status_code, 504)
        self.assertEqual(
            response.json(), {"ok": False, "error": "qq_send_timeout", "sent": 1, "proactive": True}
        )
        self.assertEqual(post.await_count, 2)
        self.assertTrue((await asyncio.wait_for(self.post(**request, text="next"), 2)).is_success)
        post.assert_awaited_with(group_openid="room", msg_type=0, content="next")
