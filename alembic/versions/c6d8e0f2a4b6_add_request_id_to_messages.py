"""add request_id to messages

Revision ID: c6d8e0f2a4b6
Revises: b5c7d9e1f3a5
Create Date: 2026-07-27 14:00:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'c6d8e0f2a4b6'
down_revision: str | None = 'b5c7d9e1f3a5'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 助手消息关联问答观测记录（QaRun.request_id）
    op.add_column('messages', sa.Column('request_id', sa.String(64), nullable=True))


def downgrade() -> None:
    op.drop_column('messages', 'request_id')
