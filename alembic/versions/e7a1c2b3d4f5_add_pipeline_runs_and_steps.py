"""add pipeline runs and steps

Revision ID: e7a1c2b3d4f5
Revises: c8e9f0a1b2c3
Create Date: 2026-11-02 10:00:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'e7a1c2b3d4f5'
down_revision: str | None = 'c8e9f0a1b2c3'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 一次任务（问答 / 深度检索 / 文档生成）的顶层记录
    op.create_table(
        'pipeline_runs',
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('user_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('kind', sa.String(length=20), nullable=False),
        sa.Column('status', sa.String(length=20), nullable=False),
        sa.Column('total_ms', sa.Integer(), nullable=True),
        sa.Column('input_summary', sa.String(length=200), nullable=True),
        sa.Column('error_stage', sa.String(length=40), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(
        'ix_pipeline_runs_user_created', 'pipeline_runs', ['user_id', 'created_at']
    )
    op.create_index(
        'ix_pipeline_runs_kind_created', 'pipeline_runs', ['kind', 'created_at']
    )

    # 每个节点一行；删除 run 时级联删除
    op.create_table(
        'pipeline_steps',
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('run_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('seq', sa.Integer(), nullable=False),
        sa.Column('stage', sa.String(length=40), nullable=False),
        sa.Column('status', sa.String(length=20), nullable=False),
        sa.Column('ms', sa.Integer(), nullable=False),
        sa.Column('error', sa.Text(), nullable=True),
        sa.Column(
            'meta',
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(['run_id'], ['pipeline_runs.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_pipeline_steps_run_seq', 'pipeline_steps', ['run_id', 'seq'])


def downgrade() -> None:
    op.drop_index('ix_pipeline_steps_run_seq', table_name='pipeline_steps')
    op.drop_table('pipeline_steps')
    op.drop_index('ix_pipeline_runs_kind_created', table_name='pipeline_runs')
    op.drop_index('ix_pipeline_runs_user_created', table_name='pipeline_runs')
    op.drop_table('pipeline_runs')
