"""add eval_runs table

Revision ID: d1e2f3a4b5c6
Revises: c6d8e0f2a4b6
Create Date: 2026-08-05 12:00:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'd1e2f3a4b5c6'
down_revision: str | None = 'c6d8e0f2a4b6'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 评测运行记录：评测集触发、状态、进度与完整指标报告（含 Wiki 对比）
    op.create_table(
        'eval_runs',
        sa.Column('id', postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            'created_at',
            sa.DateTime(timezone=True),
            nullable=True,
        ),
        sa.Column(
            'updated_at',
            sa.DateTime(timezone=True),
            nullable=True,
        ),
        sa.Column('name', sa.String(200), nullable=False),
        sa.Column('dataset', sa.String(100), nullable=False),
        sa.Column('include_qa', sa.Boolean(), nullable=False, server_default='false'),
        sa.Column('status', sa.String(20), nullable=False),
        sa.Column('progress', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('total_queries', sa.Integer(), nullable=False, server_default='0'),
        sa.Column(
            'metrics',
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
        sa.Column('error', sa.Text(), nullable=True),
        sa.Column(
            'created_by',
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey('users.id', ondelete='CASCADE'),
            nullable=False,
        ),
    )
    op.create_index('ix_eval_runs_dataset', 'eval_runs', ['dataset'])
    op.create_index('ix_eval_runs_status', 'eval_runs', ['status'])
    op.create_index('ix_eval_runs_created_at', 'eval_runs', ['created_at'])


def downgrade() -> None:
    op.drop_index('ix_eval_runs_created_at', table_name='eval_runs')
    op.drop_index('ix_eval_runs_status', table_name='eval_runs')
    op.drop_index('ix_eval_runs_dataset', table_name='eval_runs')
    op.drop_table('eval_runs')
