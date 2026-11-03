"""流水线运行与步骤记录模型（可观测层）。

对应 `docs/PLAN-检索提速与Agent划线.md` 阶段 1.4：
- `pipeline_runs` 表示"一次任务"（问答 / 深度检索 / 文档生成）；
- `pipeline_steps` 表示这次任务经过的每个节点（意图、检索、生成、校验、落库）。

为什么不并进 `qa_runs`：`qa_runs` 绑定"一次问答"，而深度检索、文档生成是
另起生命周期的任务；两者写同一套 steps 表，观测页才能用同一个视图回看。
"""

import uuid

from sqlalchemy import ForeignKey, Index, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import BaseModel


class PipelineRun(BaseModel):
    """一次任务的顶层记录：入口、状态、总耗时、失败环节。"""

    __tablename__ = "pipeline_runs"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
    )
    # qa | deep_search | doc_gen
    kind: Mapped[str] = mapped_column(String(20))
    # running | completed | stopped | failed
    status: Mapped[str] = mapped_column(String(20))
    total_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # 输入摘要（问题前 200 字），列表页不展示全文
    input_summary: Mapped[str | None] = mapped_column(String(200), nullable=True)
    # 第一个失败/超时的阶段名，与步骤明细里的高亮口径一致
    error_stage: Mapped[str | None] = mapped_column(String(40), nullable=True)
    # SSE 请求 ID：把时间线挂到 qa_runs 详情页（f9b2c3d4e5a6；历史记录为空）
    request_id: Mapped[str | None] = mapped_column(String(64), nullable=True)

    __table_args__ = (
        Index("ix_pipeline_runs_user_created", "user_id", "created_at"),
        Index("ix_pipeline_runs_kind_created", "kind", "created_at"),
        Index("ix_pipeline_runs_request_id", "request_id"),
    )

    def __repr__(self) -> str:
        return f"<PipelineRun {self.kind} {self.status}>"


class PipelineStep(BaseModel):
    """一次任务里的单个节点：阶段名、状态、耗时、错误与附加信息。"""

    __tablename__ = "pipeline_steps"

    run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("pipeline_runs.id", ondelete="CASCADE"),
    )
    # 同一 run 内的写入顺序（0 起），前端按它渲染瀑布
    seq: Mapped[int] = mapped_column(Integer)
    stage: Mapped[str] = mapped_column(String(40))
    # ok | failed | degraded | timeout（与 app.services.stage_timer 一致）
    status: Mapped[str] = mapped_column(String(20))
    ms: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    meta: Mapped[dict] = mapped_column(JSONB, default=dict)

    __table_args__ = (Index("ix_pipeline_steps_run_seq", "run_id", "seq"),)

    def __repr__(self) -> str:
        return f"<PipelineStep {self.stage} {self.status} {self.ms}ms>"
