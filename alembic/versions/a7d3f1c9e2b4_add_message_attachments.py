"""add message attachments

Revision ID: a7d3f1c9e2b4
Revises: f9c3d2e1a4b5
Create Date: 2026-07-15 22:10:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'a7d3f1c9e2b4'
down_revision: str | None = 'f9c3d2e1a4b5'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 用户消息随附的文献信息（问答区上传的临时文献），供历史消息持久化展示附件 chip
    op.add_column(
        'messages',
        sa.Column(
            'attachments',
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )


def downgrade() -> None:
    op.drop_column('messages', 'attachments')
