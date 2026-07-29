"""add qa_runs table

Revision ID: b5c7d9e1f3a5
Revises: a7d3f1c9e2b4
Create Date: 2026-07-27 10:00:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'b5c7d9e1f3a5'
down_revision: str | None = 'a7d3f1c9e2b4'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 问答运行记录：RAG 问答每次请求的检索命中、耗时、校验与结果指标
    op.create_table(
        'qa_runs',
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
        sa.Column('request_id', sa.String(64), nullable=False),
        sa.Column(
            'user_id',
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey('users.id', ondelete='CASCADE'),
            nullable=False,
        ),
        sa.Column('conversation_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('research_direction', sa.String(50), nullable=True),
        sa.Column('query', sa.Text(), nullable=False),
        sa.Column('intent_category', sa.String(50), nullable=True),
        sa.Column('answer_mode', sa.String(50), nullable=True),
        sa.Column('include_web', sa.Boolean(), nullable=False),
        sa.Column('chunks_count', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('wiki_count', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('web_papers_count', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('general_web_count', sa.Integer(), nullable=False, server_default='0'),
        sa.Column(
            'context_titles',
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column('cache_hit', sa.Boolean(), nullable=False, server_default='false'),
        sa.Column('no_context', sa.Boolean(), nullable=False, server_default='false'),
        sa.Column('retrieve_ms', sa.Integer(), nullable=True),
        sa.Column('first_token_ms', sa.Integer(), nullable=True),
        sa.Column('total_ms', sa.Integer(), nullable=True),
        sa.Column('prompt_tokens', sa.Integer(), nullable=True),
        sa.Column('completion_tokens', sa.Integer(), nullable=True),
        sa.Column('validation_passed', sa.Boolean(), nullable=True),
        sa.Column(
            'validation_issues',
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
        sa.Column('status', sa.String(20), nullable=False),
        sa.Column('error', sa.Text(), nullable=True),
    )
    op.create_index('ix_qa_runs_request_id', 'qa_runs', ['request_id'])
    op.create_index('ix_qa_runs_status', 'qa_runs', ['status'])
    op.create_index('ix_qa_runs_user_created', 'qa_runs', ['user_id', 'created_at'])
    op.create_index(
        'ix_qa_runs_direction_created', 'qa_runs', ['research_direction', 'created_at']
    )
    op.create_index('ix_qa_runs_created_at', 'qa_runs', ['created_at'])


def downgrade() -> None:
    op.drop_index('ix_qa_runs_created_at', table_name='qa_runs')
    op.drop_index('ix_qa_runs_direction_created', table_name='qa_runs')
    op.drop_index('ix_qa_runs_user_created', table_name='qa_runs')
    op.drop_index('ix_qa_runs_status', table_name='qa_runs')
    op.drop_index('ix_qa_runs_request_id', table_name='qa_runs')
    op.drop_table('qa_runs')
