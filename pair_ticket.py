"""Generate a short-lived C2C pairing command for the operator."""

from qq_grok.config import data_dir, environment, required
from qq_grok.store import Store


def main() -> int:
    try:
        env = environment()
        if required(env, "GROK_OWNER_OPENIDS") != "PAIR":
            raise ValueError("Set GROK_OWNER_OPENIDS=PAIR before pairing")
        store = Store(data_dir(env), required(env, "QQ_APP_ID"))
        ticket = store.issue_ticket()
    except (OSError, ValueError, KeyError):
        print("无法签发。请检查配置、数据目录和绑定状态。")
        return 1
    print(f"/配对 {ticket}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
