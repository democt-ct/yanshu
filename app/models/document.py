"""文献模型。"""

from sqlalchemy import Column, ForeignKey, Integer, String, Text
from sqlalchemy.orm import relationship

from app.models.base import BaseModel


class Document(BaseModel):
    """文献表。"""

    __tablename__ = "documents"

    user_id = Column(
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    title = Column(String(255), nullable=True)
    journal = Column(String(255), nullable=True)
    description = Column(Text, nullable=True)
    file_path = Column(String(500), nullable=False)
    file_name = Column(String(255), nullable=False)
    file_size = Column(Integer, nullable=False, default=0)
    file_type = Column(String(20), nullable=False)
    status = Column(
        String(20),
        nullable=False,
        default="pending",
    )
    error_message = Column(Text, nullable=True)
    chunk_count = Column(Integer, nullable=False, default=0)
    research_direction = Column(
        String(50),
        nullable=False,
        default="object_detection",
    )
    processing_step = Column(
        String(50),
        nullable=True,
    )
    processing_progress = Column(
        Integer,
        nullable=False,
        default=0,
    )

    user = relationship("User", backref="documents")
