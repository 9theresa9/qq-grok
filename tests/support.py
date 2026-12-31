import tempfile
from pathlib import Path

from nonebot.adapters.qq import (
    C2CMessageCreateEvent,
    GroupAtMessageCreateEvent,
    GroupMessageCreateEvent,
)

from qq_grok.config import Settings


def directory(test):
    root = Path(__file__).resolve().parents[1] / ".local" / "tests"
    root.mkdir(parents=True, exist_ok=True)
    folder = tempfile.TemporaryDirectory(dir=root)
    test.addCleanup(folder.cleanup)
    return Path(folder.name)


def settings(path, **extra):
    return Settings.load(
        {
            "QQ_APP_ID": "test-app",
            "QQ_APP_SECRET": "synthetic",
            "GROK_WEBHOOK_URL": "https://example.invalid/receiver",
            "GROK_WEBHOOK_SECRET": "test-only",
            "GROK_OWNER_OPENIDS": "private-owner",
            "QQ_GROK_DATA_DIR": str(path),
            **extra,
        }
    )


def private(text, mid="m", user="private-owner"):
    return C2CMessageCreateEvent(
        id=mid,
        content=text,
        timestamp="0",
        author={"id": user, "user_openid": user},
    )


def group(text, mid="m", user="member", gid="room", *, at=False, bot=False):
    cls = GroupAtMessageCreateEvent if at else GroupMessageCreateEvent
    return cls(
        id=mid,
        group_id=gid,
        group_openid=gid,
        content=text,
        timestamp="0",
        author={"id": user, "member_openid": user, "member_role": "owner", "bot": bot},
    )
