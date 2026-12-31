"""NoneBot matcher and local HTTP callbacks for one configured QQ application."""

import logging

from nonebot import get_app, get_bots, on_message
from nonebot.adapters.qq import Bot, C2CMessageCreateEvent, GroupMessageCreateEvent

from .bridge import Bridge
from .reply import install_routes

app = get_app()
bridge = Bridge(app.state.qq_grok, backend=app.state.qq_grok_backend)


def connected_bot() -> Bot | None:
    bot = get_bots().get(bridge.settings.app_id)
    return bot if isinstance(bot, Bot) else None


install_routes(
    app,
    bridge.store,
    connected_bot,
    bridge.settings.reply.token,
    sender=bridge.sender,
)

# GroupAtMessageCreateEvent subclasses GroupMessageCreateEvent. A single
# matcher handles both, including ordinary messages that are not addressed to us.
matcher = on_message(priority=5, block=True)


@matcher.handle()
async def receive(bot: Bot, event: C2CMessageCreateEvent | GroupMessageCreateEvent):
    try:
        await bridge.handle(bot, event)
    except Exception as exc:
        logging.getLogger(__name__).error("QQ event failed (%s)", type(exc).__name__)
