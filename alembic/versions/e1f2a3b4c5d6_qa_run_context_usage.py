"""add context_tokens and rounds to qa_runs

历史回看时也能显示上下文用量徽章：把 Agent 路径的上下文估算与工具轮数
落库（此前只随 [RUN] 帧下发，刷新页面就没了）。

Revision ID: e1f2a3b4c5d6
Revises: c0d1e2f3a4b5
Create Date: 2026-11-18
"""

import sqlalchemy as sa

from alembic import op

# revision identifiers
revision = "e1f2a3b4c5d6"
down_revision = "c0d1e2f3a4b5"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("qa_runs", sa.Column("context_tokens", sa.Integer(), nullable=True))
    op.add_column("qa_runs", sa.Column("rounds", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("qa_runs", "rounds")
    op.drop_column("qa_runs", "context_tokens")
