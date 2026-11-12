"""drop conversation agent session id

Revision ID: e9f0a1b2c3d4
Revises: c7d9e1f3a5b8
Create Date: 2026-11-12 16:30:00.000000

移除 DSH 侧车后的清理：会话不再保存外部运行时会话 ID。
"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = 'e9f0a1b2c3d4'
down_revision: str | None = 'c7d9e1f3a5b8'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_column('conversations', 'agent_session_id')


def downgrade() -> None:
    op.add_column(
        'conversations',
        sa.Column('agent_session_id', sa.String(length=128), nullable=True),
    )
