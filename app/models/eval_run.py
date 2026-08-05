"""评测运行记录模型。"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import Boolean, ForeignKey, Index, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import BaseModel


class EvalRun(BaseModel):
    """评测运行记录：触发评测的配置、状态、进度与结果指标。

    metrics 保存 eval.runner.run_evaluation 返回的完整报告（JSONB），
    评测界面据此渲染 Wiki 使用对比指标。
    """

    __tablename__ = "eval_runs"

    name: Mapped[str] = mapped_column(String(200))
    dataset: Mapped[str] = mapped_column(String(100), index=True)
    include_qa: Mapped[bool] = mapped_column(Boolean, default=False)
    top_k: Mapped[int] = mapped_column(Integer, default=5)
    max_chunks_per_doc: Mapped[int] = mapped_column(Integer, default=3)
    # 状态：pending / running / completed / failed
    status: Mapped[str] = mapped_column(String(20), index=True)
    progress: Mapped[int] = mapped_column(Integer, default=0)
    total_queries: Mapped[int] = mapped_column(Integer, default=0)
    metrics: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
    )

    __table_args__ = (
        Index("ix_eval_runs_created_at", "created_at"),
        Index("ix_eval_runs_status", "status"),
    )

    def __repr__(self) -> str:
        return f"<EvalRun {self.name} {self.status}>"
