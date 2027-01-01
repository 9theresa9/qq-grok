import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, create_autospec, patch

import nonebot
from nonebot.adapters.qq import Adapter, Bot
from nonebot.adapters.qq.config import Intents
from support import directory, group, private, settings

import bot
from qq_grok.backend import BackendAdapter


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_offline_adapter_and_real_matcher(self):
        cfg = settings(directory(self))
        old_mask = os.umask(0o077)
        self.addCleanup(os.umask, old_mask)
        backend = create_autospec(BackendAdapter, instance=True)
        # NoneBot loads Env separately before applying the driver's _env_file.
        with patch("nonebot.Env", return_value=nonebot.Env(_env_file=None)):
            bot.setup(cfg, backend=backend)
        app = nonebot.get_app()
        self.assertEqual({r.path for r in app.routes}, {"/reply", "/health"})
        adapter = nonebot.get_adapter(Adapter)
        (info,) = adapter.qq_config.qq_bots
        self.assertEqual(set(info.intent.model_dump()), set(Intents.model_fields))
        self.assertEqual(info.intent.to_int(), 1 << 25)
        self.assertTrue(info.use_websocket and adapter.qq_config.qq_verify_webhook)
        self.assertEqual(str(nonebot.get_driver().config.host), "127.0.0.1")
        self.assertEqual(nonebot.get_driver().config.port, 18188)
        qq = Bot(adapter, info.id, info)
        qq.self_info = SimpleNamespace(id="test-self")
        with patch.object(adapter, "_call_api", new=AsyncMock()) as api:
            await qq.handle_event(private("question"))
            backend.forward.assert_awaited_once()
            self.assertEqual(backend.forward.await_args.args[0]["text"], "question")
            await qq.handle_event(group("/申请", at=True))
            await qq.handle_event(group("/申请"))
            api.assert_awaited_once()
            self.assertEqual(api.await_args.args[1], "post_group_messages")
            self.assertIn("申请编号", api.await_args.kwargs["content"])
            await qq.handle_event(group("/申请", mid="full", user="other"))
            api.assert_awaited_once()
            await qq.handle_event(group("/申请", mid="full-at", user="other", at=True))
            self.assertEqual(api.await_count, 2)
