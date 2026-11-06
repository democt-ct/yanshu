"""add conversation agent session id

Revision ID: b6c7d8e9f0a1
Revises: a4b5c6d7e8f9
Create Date: 2026-11-06 14:00:00.000000

DSH 运行时持久会话 ID：同一会话后续轮次用它恢复上下文。
"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = 'b6c7d8e9f0a1'
down_revision: str | None = 'a4b5c6d7e8f9'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        'conversations',
        sa.Column('agent_session_id', sa.String(length=128), nullable=True),
    )


def downgrade() -> None:
    op.drop_column('conversations', 'agent_session_id')
