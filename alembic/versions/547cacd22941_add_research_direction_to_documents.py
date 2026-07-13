"""add research_direction to documents

Revision ID: 547cacd22941
Revises: b8ae1e4fbf6a
Create Date: 2026-07-02 02:20:37.051553

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '547cacd22941'
down_revision = 'b8ae1e4fbf6a'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 1. 先添加 nullable 列
    op.add_column('documents', sa.Column('research_direction', sa.String(length=50), nullable=True))
    # 2. 给现有数据设置默认值
    op.execute("UPDATE documents SET research_direction = 'object_detection'")
    # 3. 再改为 NOT NULL
    op.alter_column('documents', 'research_direction', nullable=False)


def downgrade() -> None:
    op.drop_column('documents', 'research_direction')
