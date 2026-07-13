"""用户模型。"""

from sqlalchemy import Boolean, Column, String

from app.models.base import BaseModel


class User(BaseModel):
    """用户表。"""

    __tablename__ = "users"

    email = Column(String(255), unique=True, nullable=False, index=True)
    username = Column(String(100), unique=True, nullable=False, index=True)
    hashed_password = Column(String(255), nullable=False)
    role = Column(
        String(20),
        nullable=False,
        default="student",
    )
    research_direction = Column(
        String(50),
        nullable=True,
        default=None,
    )
    avatar_url = Column(String(500), nullable=True)
    is_active = Column(Boolean, default=True, nullable=False)
