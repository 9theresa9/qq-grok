"""Read only the bridge's settings. Process variables override the external file."""

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import dotenv_values

DEFAULT_ENV = "~/.config/qq-grok/qq.env"


def environment() -> dict[str, str]:
    path = Path(os.environ.get("QQ_GROK_ENV", DEFAULT_ENV)).expanduser()
    values = {}
    if path.exists() or "QQ_GROK_ENV" in os.environ:
        with path.open(encoding="utf-8") as stream:
            values = dotenv_values(stream=stream, interpolate=False)
    return {**{k: v for k, v in values.items() if v is not None}, **os.environ}


def required(env: Mapping[str, str], name: str) -> str:
    value = env.get(name, "").strip()
    if not value or "\n" in value or "\r" in value:
        raise ValueError(f"Missing or invalid {name}")
    return value


def boolean(env: Mapping[str, str], name: str, default: bool = False) -> bool:
    value = env.get(name, str(default)).lower()
    if value not in {"true", "false", "1", "0"}:
        raise ValueError(f"Invalid boolean for {name}")
    return value in {"true", "1"}


def data_dir(env: Mapping[str, str]) -> Path:
    return Path(env.get("QQ_GROK_DATA_DIR") or "./data").expanduser()


def valid_bearer(value: str) -> bool:
    return value.isascii() and value.isprintable() and " " not in value


@dataclass(frozen=True)
class ReplyConfig:
    host: str = "127.0.0.1"
    port: int = 18188
    token: str = field(default="", repr=False)

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "ReplyConfig":
        host = env.get("QQ_GROK_REPLY_HOST", cls.host)
        if host == "localhost":
            host = cls.host
        try:
            address = ip_address(host)
            port = int(env.get("QQ_GROK_REPLY_PORT", str(cls.port)))
            if not 1 <= port <= 65535 or "%" in host:
                raise ValueError
        except ValueError:
            raise ValueError("Invalid QQ_GROK_REPLY_HOST or QQ_GROK_REPLY_PORT") from None
        token = env.get("QQ_GROK_REPLY_TOKEN", "")
        if token and not valid_bearer(token):
            raise ValueError("Invalid QQ_GROK_REPLY_TOKEN")
        if not address.is_loopback:
            raise ValueError("QQ_GROK_REPLY_HOST must be loopback")
        return cls(str(address), port, token)

    @property
    def url(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"http://{host}:{self.port}/reply"


@dataclass(frozen=True, repr=False)
class Settings:
    app_id: str
    app_secret: str
    sandbox: bool
    use_websocket: bool
    webhook_url: str
    webhook_secret: str
    auth_mode: str
    signature_header: str
    owners: frozenset[str] | None
    reply: ReplyConfig
    data_dir: Path
    bot_name: str
    groups: bool = True
    group_require_at: bool = True

    @classmethod
    def load(cls, env: Mapping[str, str] | None = None) -> "Settings":
        if env is None:
            env = environment()
        mode = env.get("GROK_WEBHOOK_AUTH_MODE", "github").lower()
        if mode not in {"github", "bearer", "stripe"}:
            raise ValueError("Invalid GROK_WEBHOOK_AUTH_MODE")
        header = env.get("GROK_WEBHOOK_SIGNATURE_HEADER") or (
            "X-Grok-Signature" if mode == "stripe" else "X-Hub-Signature-256"
        )
        if not re.fullmatch(r"[A-Za-z0-9_-]+", header) or header.lower() in {
            "host",
            "content-type",
            "content-length",
            "transfer-encoding",
            "connection",
        }:
            raise ValueError("Invalid GROK_WEBHOOK_SIGNATURE_HEADER")
        secret = required(env, "GROK_WEBHOOK_SECRET")
        if mode == "bearer" and not valid_bearer(secret):
            raise ValueError("Invalid bearer secret")
        url = required(env, "GROK_WEBHOOK_URL")
        try:
            parsed = urlsplit(url)
            if (
                parsed.scheme not in {"https", "http"}
                or not parsed.hostname
                or parsed.username is not None
                or parsed.fragment
                or parsed.port == 0
                or any(char.isspace() for char in url)
            ):
                raise ValueError
            if (
                parsed.scheme == "http"
                and parsed.hostname != "localhost"
                and not ip_address(parsed.hostname).is_loopback
            ):
                raise ValueError
        except ValueError:
            raise ValueError("GROK_WEBHOOK_URL requires HTTPS or loopback HTTP") from None
        raw = required(env, "GROK_OWNER_OPENIDS")
        owners = None if raw == "PAIR" else frozenset(x.strip() for x in raw.split(","))
        if owners is not None and (
            "PAIR" in owners or any(not re.fullmatch(r"[A-Za-z0-9_-]+", item) for item in owners)
        ):
            raise ValueError("Invalid GROK_OWNER_OPENIDS")
        return cls(
            app_id=required(env, "QQ_APP_ID"),
            app_secret=required(env, "QQ_APP_SECRET"),
            sandbox=boolean(env, "QQ_SANDBOX"),
            use_websocket=boolean(env, "QQ_USE_WEBSOCKET", True),
            webhook_url=url,
            webhook_secret=secret,
            auth_mode=mode,
            signature_header=header,
            owners=owners,
            reply=ReplyConfig.from_env(env),
            data_dir=data_dir(env),
            groups=boolean(env, "QQ_GROK_GROUPS", True),
            group_require_at=boolean(env, "QQ_GROK_GROUP_REQUIRE_AT", True),
            bot_name=env.get("QQ_GROK_BOT_NAME", "").strip() or "Theresa",
        )
