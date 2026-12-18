"""Runtime v2 持久化三表模型：agent_runs / agent_run_messages / agent_checkpoints。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import relationship

from app.database import Base
from app.models.base import BaseModel


class AgentRun(BaseModel):
    """一次 Agent 运行任务主表（支持断点恢复与 Time-Travel Fork）。"""

    __tablename__ = "agent_runs"

    user_id = Column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    conversation_id = Column(
        UUID(as_uuid=True),
        ForeignKey("conversations.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    mode_key = Column(String(40), nullable=False, default="agent")
    scenario_id = Column(String(64), nullable=True)
    manifest_hash = Column(String(32), nullable=True)
    status = Column(String(20), nullable=False, default="RUNNING", index=True)
    latest_seq = Column(Integer, nullable=False, default=0)
    parent_run_id = Column(
        UUID(as_uuid=True),
        ForeignKey("agent_runs.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    forked_from_seq = Column(Integer, nullable=True)

    __table_args__ = (
        CheckConstraint(
            "status IN ('RUNNING', 'PAUSED', 'COMPLETED', 'FAILED', 'CANCELED')",
            name="ck_agent_runs_status",
        ),
    )

    messages = relationship(
        "AgentRunMessage",
        back_populates="run",
        cascade="all, delete-orphan",
        order_by="AgentRunMessage.seq",
    )
    checkpoints = relationship(
        "AgentCheckpoint",
        back_populates="run",
        cascade="all, delete-orphan",
        order_by="AgentCheckpoint.step_seq",
    )


class AgentRunMessage(Base):
    """Append-Only 增量消息表（按运行内单调 seq 递增，绝不污染旧业务 messages 表）。"""

    __tablename__ = "agent_run_messages"

    id = Column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    run_id = Column(
        UUID(as_uuid=True),
        ForeignKey("agent_runs.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    seq = Column(Integer, nullable=False)
    role = Column(String(20), nullable=False)
    payload = Column(JSONB, nullable=False)
    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )

    __table_args__ = (
        UniqueConstraint("run_id", "seq", name="uq_agent_run_messages_run_seq"),
        CheckConstraint(
            "role IN ('system', 'user', 'assistant', 'tool')",
            name="ck_agent_run_messages_role",
        ),
    )

    run = relationship("AgentRun", back_populates="messages")


class AgentCheckpoint(Base):
    """Append-Only 书签快照表（仅存 last_msg_seq 书签与 Hook 状态，不重复拷贝消息）。"""

    __tablename__ = "agent_checkpoints"

    id = Column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    run_id = Column(
        UUID(as_uuid=True),
        ForeignKey("agent_runs.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    step_seq = Column(Integer, nullable=False)
    status = Column(String(20), nullable=False)
    round_index = Column(Integer, nullable=False, default=0)
    last_msg_seq = Column(Integer, nullable=False, default=0)
    pending_tool_calls = Column(JSONB, nullable=False, default=list)
    hook_state = Column(JSONB, nullable=False, default=dict)
    usage_totals = Column(JSONB, nullable=False, default=dict)
    elapsed_s = Column(Float, nullable=False, default=0.0)
    pause_payload = Column(JSONB, nullable=True)
    final_answer = Column(Text, nullable=False, default="")
    stopped_reason = Column(String(80), nullable=False, default="")
    force_answer = Column(Boolean, nullable=False, default=False)
    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )

    __table_args__ = (
        UniqueConstraint("run_id", "step_seq", name="uq_agent_checkpoints_run_step"),
    )

    run = relationship("AgentRun", back_populates="checkpoints")
