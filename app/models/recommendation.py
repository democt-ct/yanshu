"""推荐论文模型。"""

from sqlalchemy import (
    JSON,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)

from app.models.base import BaseModel


class RecommendedPaper(BaseModel):
    """推荐论文缓存表。

    用于缓存每次推荐的结果，便于后续质量分析和收藏联动。
    """

    __tablename__ = "recommended_papers"

    user_id = Column(
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    query = Column(String(500), nullable=True)
    source = Column(String(50), nullable=False)
    paper_id = Column(String(200), nullable=False)
    title = Column(String(1000), nullable=False)
    authors = Column(Text, nullable=True)
    abstract = Column(Text, nullable=True)
    url = Column(String(2000), nullable=False)
    pdf_url = Column(String(2000), nullable=True)
    published_date = Column(String(20), nullable=True)
    venue = Column(String(500), nullable=True)
    cited_by_count = Column(Integer, nullable=False, default=0)
    relevance_score = Column(Float, nullable=False, default=0.0)
    venue_score = Column(Float, nullable=True)
    impact_score = Column(Float, nullable=True)
    novelty_score = Column(Float, nullable=True)
    overall_score = Column(Float, nullable=False, default=0.0)
    journal_tier = Column(String(50), nullable=True)

    __table_args__ = ({"comment": "缓存推荐论文结果"},)


class DirectionProfile(BaseModel):
    """研究方向配置表。

    由离线 LLM 富化任务生成，存储每个研究方向的核心术语和查询模板。
    在线推荐服务优先读取此表，表为空时回退到代码中的内置常量。
    """

    __tablename__ = "direction_profiles"
    __table_args__ = (
        UniqueConstraint("research_direction", name="uq_direction_profile_direction"),
        {"comment": "研究方向核心术语与查询模板"},
    )

    research_direction = Column(String(50), nullable=False, index=True)
    core_terms = Column(JSON, nullable=False, default=list)
    query_templates = Column(JSON, nullable=False, default=list)
    version = Column(Integer, nullable=False, default=1)
    generated_at = Column(DateTime(timezone=True), nullable=True)


class VenueAlias(BaseModel):
    """Venue 别名映射表。

    由离线 LLM 富化任务生成，存储 OpenAlex/Semantic Scholar 可能出现的 venue 名称变体。
    在线 venue 匹配时优先读取此表，与常量 VENUE_ALIASES 合并使用。
    """

    __tablename__ = "venue_aliases"
    __table_args__ = (
        UniqueConstraint("alias", name="uq_venue_alias_alias"),
        {"comment": "Venue 名称别名映射"},
    )

    alias = Column(String(255), nullable=False, index=True)
    canonical = Column(String(255), nullable=False)
    source = Column(String(50), nullable=False, default="llm")
    version = Column(Integer, nullable=False, default=1)
    generated_at = Column(DateTime(timezone=True), nullable=True)
