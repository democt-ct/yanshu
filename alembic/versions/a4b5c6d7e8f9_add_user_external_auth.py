"""add user external auth

Revision ID: a4b5c6d7e8f9
Revises: f9b2c3d4e5a6
Create Date: 2026-11-05 10:00:00.000000

批次 6a-2：保存用户级外部来源（X-MOL）登录态密文，供服务端检索复用。
"""
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'a4b5c6d7e8f9'
down_revision: str | None = 'f9b2c3d4e5a6'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'user_external_auth',
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('user_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('source', sa.String(length=32), nullable=False),
        sa.Column('storage_state_enc', sa.Text(), nullable=False),
        sa.Column(
            'status', sa.String(length=20), nullable=False, server_default='active'
        ),
        sa.Column('bound_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint(
            'user_id', 'source', name='uq_user_external_auth_user_source'
        ),
    )


def downgrade() -> None:
    op.drop_table('user_external_auth')
