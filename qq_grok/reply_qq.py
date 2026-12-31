"""Post one reply to the running local QQ bridge."""

import argparse
import json
import sys

import httpx

from .config import ReplyConfig, environment
from .reply import Reply


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise ValueError("invalid arguments")


def parse(argv: list[str] | None) -> tuple[ReplyConfig, Reply]:
    parser = Parser(description=__doc__)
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
    )
    return config, reply


def main(argv: list[str] | None = None) -> int:
    try:
        config, reply = parse(argv)
    except (ValueError, OSError):
        print(json.dumps({"ok": False, "error": "invalid_arguments_or_config"}))
        return 2
    headers = {"Authorization": f"Bearer {config.token}"} if config.token else {}
    try:
        with httpx.Client(timeout=60, trust_env=False) as client:
            response = client.post(
                config.url, headers=headers, json=reply.model_dump(exclude_none=True)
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
