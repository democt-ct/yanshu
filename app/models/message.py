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

    __table_args__ = (
        CheckConstraint(
            "role IN ('user', 'assistant')",
            name="ck_messages_role",
        ),
    )

    conversation = relationship("Conversation", back_populates="messages")
