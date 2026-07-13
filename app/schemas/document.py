"""文献相关 Pydantic schema。"""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class DocumentBase(BaseModel):
    """文献基础信息。"""

    title: str = Field(..., max_length=255)
    description: str | None = Field(default=None, max_length=2000)


class DocumentCreate(DocumentBase):
    """创建文献请求（Web 表单）。"""

    pass


class DocumentResponse(DocumentBase):
    """文献信息响应。"""

    id: UUID
    user_id: UUID
    file_name: str
    file_size: int
    file_type: str
    status: str
    chunk_count: int
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class DocumentChunkResponse(BaseModel):
    """文献分块响应。"""

    id: UUID
    document_id: UUID
    chunk_index: int
    content: str

    model_config = ConfigDict(from_attributes=True)


class ChatRequest(BaseModel):
    """聊天请求。"""

    query: str = Field(..., min_length=1, max_length=2000)
