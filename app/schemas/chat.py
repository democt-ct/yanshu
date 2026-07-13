"""聊天与会话相关 Pydantic schema。"""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class ConversationCreate(BaseModel):
    """创建对话请求。"""

    title: str | None = Field(default="新对话", max_length=500)
    document_ids: list[UUID] | None = Field(default_factory=list)


class ConversationResponse(BaseModel):
    """对话信息响应。"""

    id: UUID
    user_id: UUID
    title: str
    document_ids: list[UUID]
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class Citation(BaseModel):
    """引用来源。"""

    number: int
    type: str
    title: str
    url: str | None = None
    page: int | None = None


class MessageResponse(BaseModel):
    """消息响应。"""

    id: UUID
    conversation_id: UUID
    role: str
    content: str
    citations: list[Citation]
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class ChatStreamRequest(BaseModel):
    """流式问答请求参数。"""

    query: str = Field(..., min_length=1, max_length=2000)
    document_ids: list[UUID] | None = Field(default=None)
