"""会话模型。"""

from sqlalchemy import Column, ForeignKey, String
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import relationship

from app.models.base import BaseModel


class Conversation(BaseModel):
    """对话表，保存用户与 AI 的会话元数据。"""

    __tablename__ = "conversations"

    user_id = Column(
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    title = Column(String(500), nullable=False, default="新对话")
    # chat（快速问答）/ deep_research（深度研究）；研究型会话在历史列表显示专属图标
    mode = Column(String(20), nullable=False, default="chat", server_default="chat")
    document_ids = Column(
        ARRAY(UUID(as_uuid=True)),
        nullable=False,
        default=list,
    )
    # DSH 运行时的持久会话 ID：同一会话后续轮次带它恢复上下文（本地 loop 为空）
    agent_session_id = Column(String(128), nullable=True)
    # 增量记忆卡：较早对话的结构化压缩结果（{topic/methods/.../covered_message_id}），
    # 由 chat_memory_service 落库复用，避免每轮重新压缩
    memory_card = Column(JSONB, nullable=True)

    user = relationship("User", backref="conversations")
    messages = relationship(
        "Message",
        back_populates="conversation",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="Message.created_at",
    )
