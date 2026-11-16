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

    # 个人知识库归属：Wiki 页按 owner 隔离；历史页可为 NULL（迁移回填后可清理）
    user_id = Column(
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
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
        nullable=True,
        default=None,
    )
    error_message = Column(Text, nullable=True)

    document = relationship("Document", backref="wiki_pages")

    __table_args__ = (
        UniqueConstraint(
            "user_id", "page_type", "slug", name="uix_wiki_page_user_type_slug"
        ),
    )
