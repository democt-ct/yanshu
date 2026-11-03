"""add conversation mode and message meta

Revision ID: c8e9f0a1b2c3
Revises: b7d8e9f0a1c2
Create Date: 2026-10-22 15:00:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'c8e9f0a1b2c3'
down_revision: str | None = 'b7d8e9f0a1c2'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 会话类型：chat（快速问答）/ deep_research（深度研究），用于历史列表图标区分
    op.add_column(
        'conversations',
        sa.Column(
            'mode',
            sa.String(length=20),
            nullable=False,
            server_default=sa.text("'chat'"),
        ),
    )
    # 消息附加数据：深度研究的规划查询、阶段耗时、检索统计（刷新后可展开回看）
    op.add_column(
        'messages',
        sa.Column(
            'meta',
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
    )


def downgrade() -> None:
    op.drop_column('messages', 'meta')
    op.drop_column('conversations', 'mode')
