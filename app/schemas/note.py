"""笔记相关 Pydantic schema。"""

from pydantic import BaseModel, ConfigDict, Field


class NoteBase(BaseModel):
    """笔记基础信息。"""

    title: str = Field(..., min_length=1, max_length=500)
    content: str = ""
    tags: list[str] = Field(default_factory=list)


class NoteCreate(NoteBase):
    """创建笔记请求。"""

    pass


class NoteUpdate(NoteBase):
    """更新笔记请求。"""

    pass


class NoteResponse(NoteBase):
    """笔记响应。"""

    id: str
    user_id: str
    created_at: str
    updated_at: str

    model_config = ConfigDict(from_attributes=True)
