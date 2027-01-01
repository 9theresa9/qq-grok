import hashlib
import hmac
import json
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import httpx
from support import directory, settings

from qq_grok.config import ReplyConfig, Settings
from qq_grok.store import MAX_AGE, Route, Store
from qq_grok.webhook import WebhookBackend, signed_headers


class ConfigTests(unittest.TestCase):
    def test_external_env_process_priority_and_no_interpolation(self):
        path = directory(self) / "test.conf"
        path.write_text(
            "QQ_APP_ID=test\nQQ_APP_SECRET=synthetic\nGROK_WEBHOOK_URL=https://example.invalid\n"
            "GROK_WEBHOOK_SECRET=${LITERAL}\nGROK_OWNER_OPENIDS=a,b\nQQ_GROK_GROUPS=false\n"
        )
        with patch.dict(
            os.environ, {"QQ_GROK_ENV": str(path), "QQ_GROK_GROUPS": "true"}, clear=True
        ):
            cfg = Settings.load()
        self.assertEqual(cfg.owners, {"a", "b"})
        self.assertEqual(cfg.webhook_secret, "${LITERAL}")
        self.assertNotIn("synthetic", repr(cfg))
        self.assertTrue(cfg.groups and cfg.use_websocket)
        self.assertEqual(cfg.reply.url, "http://127.0.0.1:18188/reply")

    def test_invalid_config(self):
        for key, value in [
            ("GROK_OWNER_OPENIDS", ""),
            ("GROK_OWNER_OPENIDS", "PAIR,a"),
            ("GROK_WEBHOOK_URL", "http://example.invalid"),
            ("GROK_WEBHOOK_URL", "https://user@example.invalid"),
            ("GROK_WEBHOOK_AUTH_MODE", "unknown"),
            ("GROK_WEBHOOK_SIGNATURE_HEADER", "Host"),
            ("QQ_GROK_GROUPS", "maybe"),
            ("QQ_GROK_GROUP_REQUIRE_AT", "maybe"),
            ("QQ_GROK_REPLY_PORT", "70000"),
            ("QQ_GROK_REPLY_TOKEN", "invalid token"),
        ]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                settings(directory(self), **{key: value})

    def test_only_loopback_even_with_token(self):
        for host in ("0.0.0.0", "::", "192.0.2.1", "example.invalid"):
            with self.assertRaises(ValueError):
                ReplyConfig.from_env(
                    {
                        "QQ_GROK_REPLY_HOST": host,
                        "QQ_GROK_ALLOW_NON_LOOPBACK": "true",
                        "QQ_GROK_REPLY_TOKEN": "test",
                    }
                )
        self.assertEqual(
            ReplyConfig.from_env({"QQ_GROK_REPLY_HOST": "::1"}).url, "http://[::1]:18188/reply"
        )


class WebhookTests(unittest.IsolatedAsyncioTestCase):
    async def test_raw_post_bytes_all_modes(self):
        path = directory(self)
        body = '{"text":"你好！","timestamp":1}'.encode()
        stamp = 123456789
        for mode, header, signed, prefix in (
            ("github", "X-Hub-Signature-256", body, "sha256="),
            ("stripe", "X-Grok-Signature", b"123456789." + body, f"t={stamp},v1="),
            ("bearer", "Authorization", None, "Bearer "),
        ):
            with self.subTest(mode=mode):
                cfg = settings(path, GROK_WEBHOOK_AUTH_MODE=mode)
                requests = []

                def capture(request, captured=requests):
                    captured.append(request)
                    return httpx.Response(202)

                client = httpx.AsyncClient(transport=httpx.MockTransport(capture))
                with (
                    patch("qq_grok.webhook.httpx.AsyncClient", return_value=client) as factory,
                    patch("qq_grok.webhook.time.time", return_value=stamp),
                ):
                    await WebhookBackend(cfg).forward(json.loads(body))
                factory.assert_called_once_with(timeout=15, trust_env=False)
                self.assertTrue(client.is_closed)
                (request,) = requests
                self.assertEqual(request.method, "POST")
                self.assertEqual(str(request.url), cfg.webhook_url)
                self.assertEqual(request.content, body)
                self.assertEqual(request.headers["Content-Type"], "application/json")
                signature = (
                    hmac.new(b"test-only", signed, hashlib.sha256).hexdigest()
                    if signed
                    else "test-only"
                )
                self.assertEqual(request.headers[header], prefix + signature)

    async def test_header_override_and_non_success(self):
        for mode in ("github", "stripe"):
            cfg = settings(
                directory(self), GROK_WEBHOOK_AUTH_MODE=mode, GROK_WEBHOOK_SIGNATURE_HEADER="X-Test"
            )
            self.assertIn("X-Test", signed_headers(cfg, b"{}"))
            client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(302)))
            with (
                patch("qq_grok.webhook.httpx.AsyncClient", return_value=client),
                self.assertRaises(httpx.HTTPStatusError),
            ):
                await WebhookBackend(cfg).forward({})
            self.assertTrue(client.is_closed)


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.path = directory(self)
        self.store = Store(self.path, "test")
        self.route = Route("group", "room", "message")

    def test_pair_expiry_replacement_and_binding(self):
        with patch("qq_grok.store.time.time", return_value=100) as clock:
            first = self.store.issue_ticket()
            second = self.store.issue_ticket()
            self.assertNotIn(second, self.store.path.read_text())
            self.assertFalse(self.store.consume_ticket("any", first))
            clock.return_value += 600
            self.assertFalse(self.store.consume_ticket("any", second))
            code = self.store.issue_ticket()
            self.assertTrue(self.store.consume_ticket("friend", code))
            self.assertFalse(self.store.consume_ticket("other", code))
            with self.assertRaises(ValueError):
                self.store.issue_ticket()
            self.assertTrue(Store(self.path, "test").is_owner("friend", None))
            self.assertFalse(Store(self.path, "another").is_owner("friend", None))
            self.assertFalse(self.store.is_owner("friend", frozenset({"only"})))
            self.assertTrue(self.store.is_owner("only", frozenset({"only"})))

    def test_reserve_persistence_duplicate_and_expiry(self):
        with patch("qq_grok.store.time.time", return_value=100) as clock:
            key = self.store.record(self.route, "person")
            self.assertIsNone(self.store.record(self.route, "person"))
            self.assertEqual(self.store.reserve(key, 3), (self.route, 1))
            self.assertEqual(Store(self.path, "test").reserve(self.route, 1), (self.route, 4))
            self.assertEqual(self.store.path.stat().st_mode & 0o777, 0o600)
            item = json.loads(self.store.path.read_text())["events"][key]
            self.assertEqual(
                (item["user_openid"], item["group_openid"], item["msg_seq"]), ("person", "room", 4)
            )
            with self.assertRaises(KeyError):
                Store(self.path, "another").reserve(key, 1)
            clock.return_value += MAX_AGE
            with self.assertRaises(KeyError):
                self.store.reserve(key, 1)

    def test_cross_instance_concurrency(self):
        key = self.store.record(self.route, "person")

        def reserve(i):
            return Store(self.path, "test").reserve(key if i % 2 else self.route, 2)[1]

        with ThreadPoolExecutor(max_workers=5) as pool:
            self.assertEqual(sorted(pool.map(reserve, range(20))), list(range(1, 41, 2)))

    def test_explicit_first_and_eviction(self):
        with patch("qq_grok.store.MAX_EVENTS", 2):
            self.store.reserve(self.route, 2)
            key = self.store.record(self.route, "person")
            self.assertEqual(self.store.reserve(key, 1)[1], 3)
            for mid in ("x", "y"):
                self.store.record(Route("c2c", "person", mid), "person")
            with self.assertRaises(KeyError):
                self.store.reserve(key, 1)
