"""add blackboard entries and workflow degraded flag

Revision ID: d3e4f5a6b7c9
Revises: c1d2e3f4a5b7
Create Date: 2026-11-13 22:00:00.000000

F2（多智能体）：角色共享黑板 + 运行降级标记。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "d3e4f5a6b7c9"
down_revision: str | None = "c1d2e3f4a5b7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "workflow_runs",
        sa.Column("degraded", sa.Boolean(), nullable=False, server_default=sa.false()),
    )

    op.create_table(
        "blackboard_entries",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("run_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("kind", sa.String(length=30), nullable=False),
        sa.Column("agent", sa.String(length=30), nullable=False),
        sa.Column("round", sa.Integer(), nullable=False),
        sa.Column("content", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["run_id"], ["workflow_runs.id"], ondelete="CASCADE"),
    )
    op.create_index(
        "ix_blackboard_entries_run_created",
        "blackboard_entries",
        ["run_id", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_blackboard_entries_run_created", table_name="blackboard_entries")
    op.drop_table("blackboard_entries")
    op.drop_column("workflow_runs", "degraded")
