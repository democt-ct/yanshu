"""add eval retrieval params

Revision ID: d2e3f4a5b6c7
Revises: d1e2f3a4b5c6
Create Date: 2026-08-05 15:10:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'd2e3f4a5b6c7'
down_revision: str | None = 'd1e2f3a4b5c6'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 评测检索参数：允许同一评测集以不同 top_k / 每篇分块上限对比
    op.add_column('eval_runs', sa.Column('top_k', sa.Integer(), nullable=False, server_default='5'))
    op.add_column(
        'eval_runs',
        sa.Column('max_chunks_per_doc', sa.Integer(), nullable=False, server_default='3'),
    )


def downgrade() -> None:
    op.drop_column('eval_runs', 'max_chunks_per_doc')
    op.drop_column('eval_runs', 'top_k')
