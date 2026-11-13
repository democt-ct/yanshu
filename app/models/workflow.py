"""DAG 工作流的运行与节点状态模型（执行状态层）。

与 `pipeline_runs/pipeline_steps`（观测层）的区别：
- `pipeline_*` 记录"这次任务经过了哪些阶段"，一次写入即终态，只读；
- `workflow_*` 是"可恢复的执行状态"：节点有 attempts、输出与失败原因，
  resume 时跳过已 ok 的节点，从断点继续。

一个 run 的节点集合由 YAML 定义决定；创建 run 时按定义预建全部 step（pending），
执行器逐节点推进状态。
"""

import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import BaseModel


class WorkflowRun(BaseModel):
    """一次工作流运行：定义键、状态、入参与节点上下文。"""

    __tablename__ = "workflow_runs"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
    )
    # 对应 app/workflows/*.yaml 的 key
    workflow_key: Mapped[str] = mapped_column(String(64))
    # pending | running | succeeded | failed | canceled
    status: Mapped[str] = mapped_column(String(20), default="pending")
    # 运行入参（页面表单 / API body），节点模板里用 {{ input.xxx }} 读取
    input_data: Mapped[dict] = mapped_column("input", JSONB, default=dict)
    # 节点输出快照 {"nodes": {node_id: output}}，断点续跑时由已 ok 的 step 重建
    context: Mapped[dict] = mapped_column(JSONB, default=dict)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 多智能体：有角色被预算收工具后仍完成（结果可用但降级）
    degraded: Mapped[bool] = mapped_column(Boolean, default=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_workflow_runs_user_created", "user_id", "created_at"),
        Index("ix_workflow_runs_status", "status"),
    )

    def __repr__(self) -> str:
        return f"<WorkflowRun {self.workflow_key} {self.status}>"


class WorkflowStep(BaseModel):
    """运行中的一个节点：状态、尝试次数、输出与错误。"""

    __tablename__ = "workflow_steps"

    run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workflow_runs.id", ondelete="CASCADE"),
    )
    node_id: Mapped[str] = mapped_column(String(64))
    # pending | running | ok | failed | skipped
    status: Mapped[str] = mapped_column(String(20), default="pending")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    output: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("run_id", "node_id", name="uq_workflow_steps_run_node"),
        Index("ix_workflow_steps_run_status", "run_id", "status"),
    )

    def __repr__(self) -> str:
        return f"<WorkflowStep {self.node_id} {self.status}>"
