"""qa_runs 增加用户反馈字段（反馈闭环数据基座）

Revision ID: d5e6f7a8b9c0
Revises: c9e2f3a4b5d6
Create Date: 2026-09-09

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "d5e6f7a8b9c0"
down_revision: Union[str, None] = "c9e2f3a4b5d6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("qa_runs", sa.Column("feedback", sa.String(length=20), nullable=True))
    op.add_column("qa_runs", sa.Column("feedback_reason", sa.String(length=50), nullable=True))
    op.add_column("qa_runs", sa.Column("feedback_note", sa.Text(), nullable=True))
    op.add_column(
        "qa_runs",
        sa.Column("feedback_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_qa_runs_feedback",
        "qa_runs",
        ["feedback"],
        postgresql_where=sa.text("feedback IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_qa_runs_feedback", table_name="qa_runs")
    op.drop_column("qa_runs", "feedback_at")
    op.drop_column("qa_runs", "feedback_note")
    op.drop_column("qa_runs", "feedback_reason")
    op.drop_column("qa_runs", "feedback")
