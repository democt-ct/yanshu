"""add conversation memory card

Revision ID: c7d9e1f3a5b8
Revises: b6c7d8e9f0a1
Create Date: 2026-11-07 18:00:00.000000

会话记忆重构：记忆卡落库（增量压缩、跨轮复用）。
"""
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = 'c7d9e1f3a5b8'
down_revision: str | None = 'b6c7d8e9f0a1'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        'conversations',
        sa.Column('memory_card', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )


def downgrade() -> None:
    op.drop_column('conversations', 'memory_card')
