"""文献模型。"""

from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.dialects.postgresql import UUID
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
    # 企业文档核查元数据：版本用于跨版本冲突检测，类型用于来源分群与展示。
    doc_version = Column(String(40), nullable=True)
    doc_category = Column(String(40), nullable=True)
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
        nullable=True,
        default=None,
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
    # 临时文档：由 AI 问答区上传，仅绑定单次对话分析，不进入文献库、不参与全局检索
    is_temporary = Column(
        Boolean,
        nullable=False,
        default=False,
        index=True,
    )
    conversation_id = Column(
        UUID(as_uuid=True),
        ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    # 所属知识库分组（按领域分库）：NULL = 未分类；删库时置空，不删文献
    library_id = Column(
        UUID(as_uuid=True),
        ForeignKey("knowledge_libraries.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    library = relationship("KnowledgeLibrary")
    # 可见性：纯个人知识库默认 personal；shared 仅保留历史字段兼容。
    visibility = Column(
        String(20),
        nullable=False,
        default="personal",
        index=True,
    )
    # 方向审核状态：历史字段。个人文档不再审核，保持 NULL。
    review_status = Column(String(20), nullable=True)
    review_reason = Column(Text, nullable=True)
    reviewed_at = Column(DateTime(timezone=True), nullable=True)
    # 内容安全检测结论：safe/unsafe_image/sensitive_text；NULL 表示未检测。
    # 非 safe 的文档不进入方向共享池（即使方向审核通过）。
    content_safety = Column(String(20), nullable=True, index=True)
    # Crossref 元数据回填：发表年份与 DOI（DOI 也用于去重/溯源/引用链接）
    year = Column(Integer, nullable=True)
    doi = Column(String(255), nullable=True)
    # 自动分域（用户确认制）：research_direction 复用为自动学习出的领域名，
    # domain_confirmed=True 表示用户已确认；未确认的域不参与检索加权
    domain_confirmed = Column(
        Boolean,
        nullable=False,
        default=False,
    )

    user = relationship("User", backref="documents")

    @property
    def memory_kind(self) -> str:
        """记忆分层（阶段 3.3）：由 visibility + review_status 派生。

        - personal：本人私有文献（检索加权）
        - shared_reviewed：已过方向审核的共享知识
        - shared_pending：已提交共享池、待审/被拒（中性）
        - retrieved_public：系统从公开渠道抓取入库的文献（检索降权，当前暂无写入方）

        不另设数据库列：visibility 与 review_status 已编码同样的事实，
        派生可避免两处状态漂移。
        """
        return derive_memory_kind(self.visibility, self.review_status)


def derive_memory_kind(visibility: str | None, review_status: str | None) -> str:
    """从可见性与审核状态推导记忆类型（含 Document.memory_kind 属性与检索端复用）。"""
    if visibility == "personal":
        return "personal"
    if review_status in {"auto_approved", "confirmed"}:
        return "shared_reviewed"
    if visibility == "shared":
        return "shared_pending"
    return "retrieved_public"
