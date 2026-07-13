"""文献收藏模型。"""

from sqlalchemy import Boolean, Column, ForeignKey, String, Text
from sqlalchemy.orm import relationship

from app.models.base import BaseModel


class PaperBookmark(BaseModel):
    """文献收藏表。"""

    __tablename__ = "paper_bookmarks"

    user_id = Column(
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    paper_id = Column(String(200), nullable=False)
    source = Column(String(50), nullable=False)
    title = Column(String(1000), nullable=False)
    authors = Column(Text, nullable=True)
    abstract = Column(Text, nullable=True)
    url = Column(String(2000), nullable=True)
    published_date = Column(String(20), nullable=True)
    user_notes = Column(Text, nullable=True)
    is_read = Column(Boolean, default=False, nullable=False)

    user = relationship("User", backref="paper_bookmarks")
