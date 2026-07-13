"""教师资料模型。"""

from sqlalchemy import Column, ForeignKey, String, Text
from sqlalchemy.dialects.postgresql import ARRAY, UUID
from sqlalchemy.orm import relationship

from app.models.base import BaseModel


class Resource(BaseModel):
    """教师资料表。"""

    __tablename__ = "resources"

    teacher_id = Column(
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    title = Column(String(500), nullable=False)
    description = Column(Text, nullable=True)
    file_path = Column(String(1000), nullable=False)
    file_type = Column(String(50), nullable=True)
    # 空数组 = 全部学生可见
    target_students = Column(ARRAY(UUID(as_uuid=True)), nullable=False, default=list)

    teacher = relationship("User", backref="resources")
