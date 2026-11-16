"""跨会话对话画像模型。

从会话"记忆卡"（chat_memory_service 的压缩产物）中凝练主题/方法/数据集/
未解决问题，跨会话累积，注入 Agent 系统提示实现"越用越懂你"。
"""

from sqlalchemy import ForeignKey
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import BaseModel


class ChatProfile(BaseModel):
    """用户跨会话对话画像（每用户一行）。"""

    __tablename__ = "chat_profiles"

    user_id: Mapped[UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        unique=True,
        index=True,
        nullable=False,
    )
    # {topics[], methods[], datasets[], open_questions[], conversations_count,
    #  merged_cards: {conversation_id: card_updated_at}}
    profile: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)

    def __repr__(self) -> str:
        return f"<ChatProfile user={self.user_id}>"
