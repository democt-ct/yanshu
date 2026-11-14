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
    # 可见性：shared=方向共享池（需过方向审核），personal=仅本人可见可用
    visibility = Column(
        String(20),
        nullable=False,
        default="shared",
        index=True,
    )
    # 方向审核状态：auto_approved/pending/rejected/confirmed（本人强制确认）；
    # NULL 表示无需审核（个人文档）。共享检索只放行 auto_approved/confirmed。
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
        """记忆分层（PLAN 阶段 3.3）：由 visibility + review_status 派生。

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
