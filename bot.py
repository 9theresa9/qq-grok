"""Configure the QQ adapter, NoneBot plugin and loopback FastAPI server."""

import asyncio
import logging
import os
import signal
import sys
import time

import nonebot
from nonebot.adapters.qq import Adapter
from nonebot.adapters.qq.config import Intents

from qq_grok.backend import BackendAdapter
from qq_grok.config import Settings


def intents() -> dict[str, bool]:
    flags = dict.fromkeys(Intents.model_fields, False)
    flags["c2c_group_at_messages"] = True
    return flags


def watch_connection(driver, app_id: str) -> None:
    # Gateway discovery can fail before the adapter creates a reconnect loop.
    # Exit cleanly on prolonged disconnect so systemd can retry.
    task = None

    async def monitor():
        last_online = time.monotonic()
        while True:
            await asyncio.sleep(15)
            if app_id in nonebot.get_bots():
                last_online = time.monotonic()
            elif time.monotonic() - last_online >= 120:
                logging.warning("QQ offline for two minutes, exiting")
                os.kill(os.getpid(), signal.SIGTERM)
                return

    @driver.on_startup
    async def start():
        nonlocal task
        task = asyncio.create_task(monitor())

    @driver.on_shutdown
    async def stop():
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


def setup(settings: Settings | None = None, *, backend: BackendAdapter | None = None) -> None:
    """配置 QQ 网关和回复服务，未指定后端时由桥接器使用 Grok Bot Webhook。"""
    os.umask(0o077)
    cfg = settings or Settings.load()
    # NoneBot/adapter exceptions and event descriptions can contain raw payloads.
    nonebot.logger.remove()
    nonebot.logger.add(
        sys.stderr,
        level="WARNING",
        diagnose=False,
        backtrace=False,
        format=lambda _: "{level} {file.name}:{line} {function}\n",
    )
    nonebot.init(
        _env_file=(os.devnull,),
        driver="~fastapi+~httpx+~websockets",
        host=cfg.reply.host,
        port=cfg.reply.port,
        log_level="WARNING",
        fastapi_reload=False,
        qq_bots=[
            {
                "id": cfg.app_id,
                "secret": cfg.app_secret,
                "intent": intents(),
                "use_websocket": cfg.use_websocket,
            }
        ],
        qq_api_base="https://sandbox.api.sgroup.qq.com/"
        if cfg.sandbox
        else "https://api.bot.qq.com/",
        qq_verify_webhook=True,
    )
    driver = nonebot.get_driver()
    state = nonebot.get_app().state
    state.qq_grok = cfg
    state.qq_grok_backend = backend
    driver.register_adapter(Adapter)
    if not nonebot.load_plugin("qq_grok.plugin"):
        raise RuntimeError("Plugin initialization failed")
    if cfg.use_websocket:
        watch_connection(driver, cfg.app_id)


def main() -> None:
    try:
        setup()
        nonebot.run(access_log=False, proxy_headers=False)
    except Exception as exc:
        raise SystemExit(f"QQ Grok 启动失败，请检查配置与依赖 ({type(exc).__name__})。") from None


if __name__ == "__main__":
    main()
