"""Wiki 页面模型。"""

from sqlalchemy import Column, ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import relationship

from app.config import get_settings
from app.models.base import BaseModel
from app.models.document_chunk import AsyncVector

settings = get_settings()


class WikiPage(BaseModel):
    """Wiki 页面表。"""

    __tablename__ = "wiki_pages"

    document_id = Column(
        ForeignKey("documents.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    title = Column(String(255), nullable=False)
    slug = Column(String(255), nullable=False)
    page_type = Column(String(20), nullable=False)
    content = Column(Text, nullable=False, default="")
    frontmatter = Column(JSONB, nullable=False, default=dict)
    embedding = Column(AsyncVector(settings.embedding_dimension), nullable=True)
    status = Column(
        String(20),
        nullable=False,
        default="pending",
    )
    research_direction = Column(
        String(50),
        nullable=False,
        default="object_detection",
    )
    error_message = Column(Text, nullable=True)

    document = relationship("Document", backref="wiki_pages")

    __table_args__ = (UniqueConstraint("page_type", "slug", name="uix_wiki_page_type_slug"),)
