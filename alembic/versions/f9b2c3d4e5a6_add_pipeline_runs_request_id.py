"""add pipeline_runs.request_id（观测时间线与问答记录关联）

Revision ID: f9b2c3d4e5a6
Revises: e7a1c2b3d4f5
Create Date: 2026-11-04 05:45:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'f9b2c3d4e5a6'
down_revision: str | None = 'e7a1c2b3d4f5'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 请求 ID（SSE request_id）：把一次任务的执行时间线挂到 qa_runs 详情页。
    # 可空：观测层早于此列上线，历史记录没有该值（详情页按"无时间线"兜底）。
    op.add_column(
        'pipeline_runs',
        sa.Column('request_id', sa.String(length=64), nullable=True),
    )
    op.create_index(
        'ix_pipeline_runs_request_id', 'pipeline_runs', ['request_id']
    )


def downgrade() -> None:
    op.drop_index('ix_pipeline_runs_request_id', table_name='pipeline_runs')
    op.drop_column('pipeline_runs', 'request_id')
