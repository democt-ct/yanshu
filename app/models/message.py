"""消息模型。"""

from sqlalchemy import CheckConstraint, Column, ForeignKey, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import relationship

from app.models.base import BaseModel


class Message(BaseModel):
    """消息表，保存对话中的用户提问与助手回答。"""

    __tablename__ = "messages"

    conversation_id = Column(
        ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    role = Column(
        String(20),
        nullable=False,
    )
    content = Column(Text, nullable=False)
    citations = Column(JSONB, nullable=False, default=list)
    # 用户消息随附的文献信息（问答区上传的临时文献），每项含 document_id/file_name/file_type
    attachments = Column(JSONB, nullable=False, default=list)
    # 生成本条助手回答的问答请求 ID，用于关联问答观测记录（QaRun）
    request_id = Column(String(64), nullable=True)
    # 附加数据：深度研究的规划查询、阶段耗时、检索统计（列名用 meta，
    # 避开 SQLAlchemy 声明基类保留属性 metadata）
    meta = Column(JSONB, nullable=False, default=dict)

    __table_args__ = (
        CheckConstraint(
            "role IN ('user', 'assistant')",
            name="ck_messages_role",
        ),
    )

    conversation = relationship("Conversation", back_populates="messages")
