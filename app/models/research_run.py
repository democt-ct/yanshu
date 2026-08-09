"""Persisted traces for bounded literature-research agent executions."""

import uuid

from sqlalchemy import Boolean, ForeignKey, Index, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import BaseModel


class ResearchRun(BaseModel):
    """One user-owned, read-only literature research execution."""

    __tablename__ = "research_runs"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    topic: Mapped[str] = mapped_column(Text)
    research_direction: Mapped[str | None] = mapped_column(String(50), nullable=True)
    include_web: Mapped[bool] = mapped_column(Boolean, default=True)
    max_steps: Mapped[int] = mapped_column(Integer, default=3)
    status: Mapped[str] = mapped_column(String(20), index=True, default="planned")
    plan: Mapped[list[dict]] = mapped_column(JSONB, default=list)
    steps: Mapped[list[dict]] = mapped_column(JSONB, default=list)
    evidence_assessment: Mapped[dict] = mapped_column(JSONB, default=dict)
    citations: Mapped[list[dict]] = mapped_column(JSONB, default=list)
    report: Mapped[str | None] = mapped_column(Text, nullable=True)
    total_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        Index("ix_research_runs_user_created", "user_id", "created_at"),
        Index("ix_research_runs_status_created", "status", "created_at"),
    )
