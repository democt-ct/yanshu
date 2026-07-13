"""笔记模型。"""

from sqlalchemy import Column, ForeignKey, String, Text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import relationship

from app.models.base import BaseModel


class Note(BaseModel):
    """个人笔记表。"""

    __tablename__ = "notes"

    user_id = Column(
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    title = Column(String(500), nullable=False)
    content = Column(Text, nullable=True, default="")
    tags = Column(ARRAY(String(50)), nullable=False, default=list)

    user = relationship("User", backref="notes")
