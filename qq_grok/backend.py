"""桥接器交给智能体后端的消息格式和投递接口。"""

from typing import Literal, Protocol, TypedDict

ChatType = Literal["c2c", "group"]
Role = Literal["owner", "authorized", "unauthorized"]
MessageKind = Literal["c2c", "at", "full"]


class ContextMessage(TypedDict):
    timestamp: int
    member_label: str
    sender_role: Role
    text: str


class Payload(TypedDict):
    event_id: str
    chat_type: ChatType
    user_openid: str
    group_openid: str | None
    msg_id: str
    text: str
    timestamp: int
    bot_name: str
    sender_role: Role
    message_kind: MessageKind
    member_label: str
    group_context: list[ContextMessage]
    actionable: bool
    permission_notes: str


class BackendAdapter(Protocol):
    """接收桥接器已完成权限检查的请求。"""

    async def forward(self, payload: Payload) -> None:
        """后端接收成功时返回，投递失败时抛出异常。"""
        ...
