"""期刊档案模型。"""

from sqlalchemy import Boolean, Column, Float, String
from sqlalchemy.dialects.postgresql import JSONB

from app.models.base import BaseModel


class JournalProfile(BaseModel):
    """结构化期刊/会议档案表。

    用于存储顶刊顶会的元数据，支持期刊推荐、venue 等级判断和质量分析。
    """

    __tablename__ = "journal_profiles"

    name = Column(
        String(255),
        nullable=False,
        unique=True,
        index=True,
    )
    aliases = Column(
        JSONB,
        nullable=False,
        default=list,
    )
    issn = Column(String(50), nullable=True)
    publisher = Column(String(255), nullable=True)
    category = Column(String(100), nullable=True)
    impact_factor = Column(Float, nullable=True)
    h_index = Column(Float, nullable=True)
    tier = Column(
        String(20),
        nullable=True,
        comment="CCF-A / CCF-B / CCF-C / SCI-Q1 / SCI-Q2 / etc.",
    )
    directions = Column(
        JSONB,
        nullable=False,
        default=list,
        comment="适用的研究方向标识列表",
    )
    official_url = Column(String(500), nullable=True)
    openalex_id = Column(String(255), nullable=True)
    is_top_venue = Column(
        Boolean,
        default=False,
        nullable=False,
    )
    extra_metadata = Column(
        JSONB,
        nullable=False,
        default=dict,
    )

    def __repr__(self) -> str:
        return f"<JournalProfile {self.name}>"
