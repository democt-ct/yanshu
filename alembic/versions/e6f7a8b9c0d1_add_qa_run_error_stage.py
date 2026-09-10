"""qa_runs 增加 error_stage 出错环节字段

Revision ID: e6f7a8b9c0d1
Revises: d5e6f7a8b9c0
Create Date: 2026-09-11

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "e6f7a8b9c0d1"
down_revision: Union[str, None] = "d5e6f7a8b9c0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("qa_runs", sa.Column("error_stage", sa.String(length=30), nullable=True))


def downgrade() -> None:
    op.drop_column("qa_runs", "error_stage")
