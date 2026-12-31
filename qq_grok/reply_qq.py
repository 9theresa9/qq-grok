"""Post one reply or proactive message to the running local QQ bridge."""

import argparse
import json
import sys

import httpx

from .config import ReplyConfig, environment
from .reply import Reply


class InvalidArguments(ValueError):
    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message
        super().__init__(message)


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise ValueError("invalid arguments")


def parse(argv: list[str] | None) -> tuple[ReplyConfig, Reply]:
    parser = Parser(description=__doc__)
    parser.add_argument(
        "--proactive",
        action="store_true",
        help="Send without a previous message; defaults to the bound owner or group",
    )
    parser.add_argument("--event-id")
    parser.add_argument("--chat-type", choices=["c2c", "group"])
    parser.add_argument("--target")
    parser.add_argument("--msg-id")
    text = parser.add_mutually_exclusive_group(required=True)
    text.add_argument("--text")
    text.add_argument("--text-stdin", action="store_true")
    parser.add_argument("--host")
    parser.add_argument("--port", type=int)
    parser.add_argument("--token")
    args = parser.parse_args(argv)
    if args.proactive:
        if args.event_id is not None or args.msg_id is not None:
            raise InvalidArguments(
                "proactive_conflict", "--proactive cannot be combined with --event-id or --msg-id"
            )
        if args.chat_type is None:
            raise InvalidArguments(
                "missing_chat_type", "--proactive requires --chat-type c2c or --chat-type group"
            )
    env = environment()
    for name in ("host", "port", "token"):
        value = getattr(args, name)
        if value is not None:
            env[f"QQ_GROK_REPLY_{name.upper()}"] = str(value)
    config = ReplyConfig.from_env(env)
    reply = Reply(
        event_id=args.event_id,
        chat_type=args.chat_type,
        target=args.target,
        msg_id=args.msg_id,
        text=sys.stdin.read(16001) if args.text_stdin else args.text,
        proactive=args.proactive,
    )
    return config, reply


def main(argv: list[str] | None = None) -> int:
    try:
        config, reply = parse(argv)
    except InvalidArguments as exc:
        print(json.dumps({"ok": False, "error": exc.code, "message": exc.message}))
        return 2
    except (ValueError, OSError):
        print(json.dumps({"ok": False, "error": "invalid_arguments_or_config"}))
        return 2
    headers = {"Authorization": f"Bearer {config.token}"} if config.token else {}
    try:
        with httpx.Client(timeout=60, trust_env=False) as client:
            response = client.post(
                config.url,
                headers=headers,
                json=reply.model_dump(
                    exclude_none=True, exclude=None if reply.proactive else {"proactive"}
                ),
            )
        result = response.json()
        if not isinstance(result, dict) or type(result.get("ok")) is not bool:
            raise ValueError
        if not response.is_success:
            result.update(ok=False, status=response.status_code)
    except (ValueError, httpx.HTTPError):
        result = {"ok": False, "error": "reply_request_failed"}
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
