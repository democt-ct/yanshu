"""Wiki 双向链接模型。"""

from sqlalchemy import Column, ForeignKey, String
from sqlalchemy.orm import relationship

from app.models.base import BaseModel


class WikiLink(BaseModel):
    """Wiki 页面间双向链接表。"""

    __tablename__ = "wiki_links"

    from_page_id = Column(
        ForeignKey("wiki_pages.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    to_page_id = Column(
        ForeignKey("wiki_pages.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    link_text = Column(String(255), nullable=False)

    from_page = relationship(
        "WikiPage",
        foreign_keys=[from_page_id],
        backref="outgoing_links",
    )
    to_page = relationship(
        "WikiPage",
        foreign_keys=[to_page_id],
        backref="incoming_links",
    )
