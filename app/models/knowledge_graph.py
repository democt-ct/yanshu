"""领域知识图谱与研究画像模型（F3）。

从用户文献自动抽取 方法/数据集/指标/任务/结论 与它们之间的关系，构成个人图谱；
再由图谱聚合出研究画像，驱动检索加权与推荐。节点用 `doc_ids` 记录来源文献，
保证重复抽取同一篇不会重复计数。
"""

import uuid

from sqlalchemy import Float, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import BaseModel


class KgNode(BaseModel):
    """图谱节点：一种方法/数据集/指标/任务/结论。"""

    __tablename__ = "kg_nodes"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
    )
    # method | dataset | metric | task | conclusion
    type: Mapped[str] = mapped_column(String(20))
    name: Mapped[str] = mapped_column(String(200))
    # 归一化名（小写/去空格/去版本号），同一用户内唯一
    normalized: Mapped[str] = mapped_column(String(200))
    aliases: Mapped[list] = mapped_column(JSONB, default=list)
    # 来源文献 id 列表（去重），doc_count = len(doc_ids)
    doc_ids: Mapped[list] = mapped_column(JSONB, default=list)
    doc_count: Mapped[int] = mapped_column(Integer, default=0)

    __table_args__ = (
        UniqueConstraint("user_id", "type", "normalized", name="uq_kg_nodes_user_type_norm"),
        Index("ix_kg_nodes_user_type", "user_id", "type"),
    )

    def __repr__(self) -> str:
        return f"<KgNode {self.type}/{self.name}>"


class KgEdge(BaseModel):
    """图谱边：两个节点之间的关系，带来源文献与置信度。"""

    __tablename__ = "kg_edges"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
    )
    src_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("kg_nodes.id", ondelete="CASCADE")
    )
    dst_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("kg_nodes.id", ondelete="CASCADE")
    )
    # uses | evaluated_on | improves | compared_with | supports
    relation: Mapped[str] = mapped_column(String(30))
    evidence_doc_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("documents.id", ondelete="CASCADE"),
        nullable=True,
    )
    evidence_chunk_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    confidence: Mapped[float] = mapped_column(Float, default=0.7)

    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "src_id",
            "dst_id",
            "relation",
            "evidence_doc_id",
            name="uq_kg_edges_user_rel_doc",
        ),
        Index("ix_kg_edges_user_src", "user_id", "src_id"),
    )

    def __repr__(self) -> str:
        return f"<KgEdge {self.relation}>"


class UserProfile(BaseModel):
    """研究画像：图谱聚合出的高频实体与一句话摘要。"""

    __tablename__ = "user_profiles"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        unique=True,
    )
    topics: Mapped[list] = mapped_column(JSONB, default=list)
    methods: Mapped[list] = mapped_column(JSONB, default=list)
    datasets: Mapped[list] = mapped_column(JSONB, default=list)
    metrics: Mapped[list] = mapped_column(JSONB, default=list)
    summary: Mapped[str] = mapped_column(Text, default="")
    doc_count: Mapped[int] = mapped_column(Integer, default=0)

    def __repr__(self) -> str:
        return f"<UserProfile docs={self.doc_count}>"
