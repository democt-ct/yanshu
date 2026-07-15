"""add temporary document support

Revision ID: e2f4a8b6c0d1
Revises: 3c4d5e6f7a8b
Create Date: 2026-07-15 04:00:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'e2f4a8b6c0d1'
down_revision: str | None = '3c4d5e6f7a8b'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 临时文档：由 AI 问答区上传，仅绑定单次对话分析，不进入文献库、不参与全局检索
    op.add_column(
        'documents',
        sa.Column('is_temporary', sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column(
        'documents',
        sa.Column('conversation_id', sa.UUID(), nullable=True),
    )
    op.create_index(
        op.f('ix_documents_is_temporary'), 'documents', ['is_temporary'], unique=False
    )
    op.create_index(
        op.f('ix_documents_conversation_id'), 'documents', ['conversation_id'], unique=False
    )
    op.create_foreign_key(
        'fk_documents_conversation_id',
        'documents',
        'conversations',
        ['conversation_id'],
        ['id'],
        ondelete='CASCADE',
    )


def downgrade() -> None:
    op.drop_constraint('fk_documents_conversation_id', 'documents', type_='foreignkey')
    op.drop_index(op.f('ix_documents_conversation_id'), table_name='documents')
    op.drop_index(op.f('ix_documents_is_temporary'), table_name='documents')
    op.drop_column('documents', 'conversation_id')
    op.drop_column('documents', 'is_temporary')
