"""认证相关 Pydantic schema。"""

from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, Field


class UserBase(BaseModel):
    """用户基础信息。"""

    email: EmailStr
    username: str = Field(..., min_length=2, max_length=100)


class UserRegister(UserBase):
    """用户注册请求。"""

    password: str = Field(..., min_length=6, max_length=128)
    role: str = Field(default="user", pattern="^(user|student|teacher|admin)$")


class UserLogin(BaseModel):
    """用户登录请求。"""

    email: EmailStr
    password: str


class UserResponse(UserBase):
    """用户信息响应。"""

    id: UUID
    role: str
    is_active: bool

    model_config = ConfigDict(from_attributes=True)
