import asyncio
import json
import os
import socket
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import uvicorn
from fastapi import FastAPI
from support import directory

from qq_grok.reply import MAX_BODY, chunks, install_routes
from qq_grok.store import Route, Store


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

        envfile = self.path / "reply.env"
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
