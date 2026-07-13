"""教师资料相关 Pydantic schema。"""

from pydantic import BaseModel, ConfigDict, Field


class ResourceBase(BaseModel):
    """资料基础信息。"""

    title: str = Field(..., min_length=1, max_length=500)
    description: str = ""
    file_type: str = ""


class ResourceCreate(ResourceBase):
    """创建资料请求。"""

    target_students: list[str] = Field(default_factory=list)


class ResourceResponse(ResourceBase):
    """资料响应。"""

    id: str
    teacher_id: str
    file_path: str
    target_students: list[str]
    created_at: str

    model_config = ConfigDict(from_attributes=True)
