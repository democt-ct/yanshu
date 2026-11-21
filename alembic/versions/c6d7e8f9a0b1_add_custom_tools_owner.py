"""add custom_tools owner_user_id (账号绑定：个人工具 vs 全局工具)

Revision ID: c6d7e8f9a0b1
Revises: b5c6d7e8f9a0
"""
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

from alembic import op

revision: str = 'c6d7e8f9a0b1'
down_revision: str | None = 'b5c6d7e8f9a0'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        'custom_tools',
        sa.Column('owner_user_id', UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        'fk_custom_tools_owner', 'custom_tools', 'users',
        ['owner_user_id'], ['id'], ondelete='CASCADE',
    )
    op.create_index(
        'ix_custom_tools_owner_user_id', 'custom_tools', ['owner_user_id']
    )


def downgrade() -> None:
    op.drop_index('ix_custom_tools_owner_user_id', table_name='custom_tools')
    op.drop_constraint('fk_custom_tools_owner', 'custom_tools', type_='foreignkey')
    op.drop_column('custom_tools', 'owner_user_id')
