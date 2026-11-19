"""问答运行记录模型。"""

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import BaseModel


class QaRun(BaseModel):
    """问答运行记录表：每次 RAG 问答的检索、耗时、校验与结果指标。

    用于问答可观测链路：列表/详情页展示单次问答的检索命中与上下文，
    指标页聚合缓存命中率、无资料率、校验不通过率、停止率与延迟分位数。
    """

    __tablename__ = "qa_runs"

    request_id: Mapped[str] = mapped_column(String(64), index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
    )
    conversation_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    research_direction: Mapped[str | None] = mapped_column(String(50), nullable=True)

    query: Mapped[str] = mapped_column(Text)
    intent_category: Mapped[str | None] = mapped_column(String(50), nullable=True)
    answer_mode: Mapped[str | None] = mapped_column(String(50), nullable=True)
    include_web: Mapped[bool] = mapped_column(Boolean, default=True)

    # 检索命中
    chunks_count: Mapped[int] = mapped_column(Integer, default=0)
    wiki_count: Mapped[int] = mapped_column(Integer, default=0)
    web_papers_count: Mapped[int] = mapped_column(Integer, default=0)
    general_web_count: Mapped[int] = mapped_column(Integer, default=0)
    context_titles: Mapped[list[str]] = mapped_column(JSONB, default=list)
    cache_hit: Mapped[bool] = mapped_column(Boolean, default=False)
    no_context: Mapped[bool] = mapped_column(Boolean, default=False)
    # 检索降级：embedding 故障时自动切换关键词检索（回答附降级说明，对用户可见）
    retrieval_degraded: Mapped[bool] = mapped_column(Boolean, default=False)

    # 耗时（毫秒）
    retrieve_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    first_token_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    total_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # token 用量（LLM 响应有 usage 才记，本期不改流式协议，恒为空）
    prompt_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    completion_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # 上下文估算（消息体折算 token）与工具轮数：历史回看时显示用量徽章
    context_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rounds: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # 生成后校验结果；validation_passed 为 None 表示未校验
    validation_passed: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    validation_issues: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)

    # 结果：completed / stopped / failed / retrieval_failed / cached
    status: Mapped[str] = mapped_column(String(20), index=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 出错环节：analysis / retrieval / generation / validation / persist（可追溯来源）
    error_stage: Mapped[str | None] = mapped_column(String(30), nullable=True)

    # 用户反馈（反馈闭环数据基座）：helpful / unhelpful，未反馈为 NULL
    feedback: Mapped[str | None] = mapped_column(String(20), nullable=True)
    feedback_reason: Mapped[str | None] = mapped_column(String(50), nullable=True)
    feedback_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    feedback_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    __table_args__ = (
        Index("ix_qa_runs_user_created", "user_id", "created_at"),
        Index("ix_qa_runs_direction_created", "research_direction", "created_at"),
        Index("ix_qa_runs_created_at", "created_at"),
    )

    def __repr__(self) -> str:
        return f"<QaRun {self.request_id} {self.status}>"
