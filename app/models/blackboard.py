"""多智能体共享黑板（F2）。

每个角色（planner/retriever/reader/writer/critic）把输出写一条黑板记录，
下游角色从黑板读上下文；记录只追加、不改写，便于回看协作过程。
"""

import uuid

from sqlalchemy import ForeignKey, Index, Integer, String
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import BaseModel


class BlackboardEntry(BaseModel):
    """一次运行里某个角色写下的一条产物。"""

    __tablename__ = "blackboard_entries"

    run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workflow_runs.id", ondelete="CASCADE"),
    )
    # plan | evidence_list | evidence | draft | critique | final
    kind: Mapped[str] = mapped_column(String(30))
    # planner | retriever | reader | writer | critic
    agent: Mapped[str] = mapped_column(String(30))
    # 修订轮次（0 = 初稿，1 = 修订后）
    round: Mapped[int] = mapped_column(Integer, default=0)
    content: Mapped[dict] = mapped_column(JSONB, default=dict)

    __table_args__ = (Index("ix_blackboard_entries_run_created", "run_id", "created_at"),)

    def __repr__(self) -> str:
        return f"<BlackboardEntry {self.agent}/{self.kind}>"
